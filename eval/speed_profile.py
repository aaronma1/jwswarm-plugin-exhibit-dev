"""Where the time actually goes: a CPU profile of the exhibits gallery and of a slider drag.

`eval/speed_check.py` says how much time the gallery and `exhibit.chart` cost. This one answers what the
main thread was doing while it cost that: a DevTools CPU profile (sampled JS stacks, per file and per
function) plus a Chrome trace (self time per main-thread task: script, style, layout, paint, GC), for

  A. the gallery with 50 exhibits (100 thumbnail iframes),
  B. one thumbnail page on its own, for comparison,
  C. a slider drag on a chart that is rebuilt per input, and on one that is updated in place.

Writes eval/out/profile-report.md and eval/out/profile-report.json.

Usage:
    python3 eval/speed_profile.py [--exhibits 50] [--browser PATH] [--keep]

Needs `websockets` (the same as speed_check.py) and a headless Chrome/Chromium (see speed_check.py).
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import speed_check as sc  # noqa: E402  (same directory, shares the browser and store helpers)

REPO = HERE.parent

# Chrome trace event names, bucketed for the summary table. Anything unlisted keeps its own row.
BUCKETS = {
    "EvaluateScript": "script", "v8.run": "script", "v8.callFunction": "script",
    "FunctionCall": "script", "RunMicrotasks": "script", "CompileScript": "script",
    "TimerFire": "timers/frames", "FireAnimationFrame": "timers/frames", "FireIdleCallback": "timers/frames",
    "EventDispatch": "events", "UpdateLayoutTree": "style", "RecalculateStyles": "style",
    "Layout": "layout", "PrePaint": "paint", "Paint": "paint", "Layerize": "paint",
    "ParseHTML": "parse", "MinorGC": "gc", "MajorGC": "gc", "BlinkGC.AtomicPhase": "gc",
    "DecodeImage": "image decode", "ImageDecodeTask": "image decode", "IntersectionObserverController": "lazy load",
}


# ------------------------------------------------------------------ trace + profile

def renderer_main_threads(events: list[dict]) -> set[tuple[int, int]]:
    names = {}
    for event in events:
        if event.get("ph") == "M" and event.get("name") == "thread_name":
            names[(event["pid"], event["tid"])] = (event.get("args") or {}).get("name", "")
    return {key for key, name in names.items() if name == "CrRendererMain"}


def trace_self_time(events: list[dict]) -> tuple[Counter, int]:
    """Self time per trace event name on the renderer main threads, plus how many threads they were."""
    threads = renderer_main_threads(events)
    per_thread: dict[tuple[int, int], list[tuple[float, float, str]]] = defaultdict(list)
    for event in events:
        if event.get("ph") != "X" or not event.get("dur"):
            continue
        key = (event.get("pid"), event.get("tid"))
        if key in threads:
            per_thread[key].append((event["ts"], event["dur"], event.get("name", "")))
    self_time: Counter = Counter()
    for key, spans in per_thread.items():
        spans.sort(key=lambda span: (span[0], -span[1]))
        stack: list[list] = []  # [start, end, name, children total]
        for start, duration, name in spans:
            end = start + duration
            while stack and stack[-1][1] <= start:
                frame = stack.pop()
                self_time[frame[2]] += (frame[1] - frame[0]) - frame[3]
                if stack:
                    stack[-1][3] += frame[1] - frame[0]
            stack.append([start, end, name, 0.0])
        while stack:
            frame = stack.pop()
            self_time[frame[2]] += (frame[1] - frame[0]) - frame[3]
            if stack:
                stack[-1][3] += frame[1] - frame[0]
    return self_time, len(threads)


def js_self_time(profile: dict) -> tuple[Counter, Counter, float]:
    """Self time per file and per function, in milliseconds, and the idle time kept out of them."""
    frames = {node["id"]: node.get("callFrame", {}) for node in profile.get("nodes", [])}
    per_node: Counter = Counter()
    for node_id, delta in zip(profile.get("samples", []), profile.get("timeDeltas", [])):
        per_node[node_id] += max(delta, 0)
    per_file: Counter = Counter()
    per_function: Counter = Counter()
    idle = 0.0
    for node_id, micros in per_node.items():
        frame = frames.get(node_id, {})
        name = frame.get("functionName") or "(anonymous)"
        if name in ("(idle)", "(root)"):
            idle += micros / 1000
            continue
        url = frame.get("url") or "(program)"
        per_file[url] += micros / 1000
        per_function[f"{name} @ {short_url(url)}:{frame.get('lineNumber', 0) + 1}"] += micros / 1000
    return per_file, per_function, idle


_HOST_AND_TOKEN = re.compile(r"^https?://[^/]+/[^/]+/")


def short_url(url: str) -> str:
    """Drop the scheme, the host and the server's secret token: `…/lib/echarts-5.5.1.min.js`."""
    return _HOST_AND_TOKEN.sub("…/", url) if url else url


def file_label(url: str) -> str:
    """One row per library file, and one row for every exhibit page (there are 82 of them)."""
    if not url or url == "(program)":
        return "(program / native)"
    short = short_url(url)
    if "/lib/" in short:
        return "lib/" + short.rsplit("/", 1)[1].split("?")[0]
    if "/raw/" in short:
        return "exhibit page + kit (all thumbnails)"
    if short.endswith("/"):
        return "gallery shell"
    return "other (" + short.rsplit("/", 1)[-1].split("?")[0] + ")"  # e.g. a CDN copy of a library


def _by_label(per_file: Counter) -> Counter:
    """Merge per-URL JS time into one row per library file, and one row for all exhibit pages."""
    merged: Counter = Counter()
    for url, ms in per_file.items():
        merged[file_label(url)] += ms
    return merged


def kind_of(url: str) -> str:
    """Which side of the plugin a profile entry belongs to."""
    low = url.lower()
    if "echarts" in low:
        return "ECharts"
    if "mermaid" in low:
        return "Mermaid"
    if "html-to-image" in low:
        return "html-to-image"
    if "/lib/" in low:
        return "library (other)"
    if "/raw/" in low:
        return "exhibit page + kit"
    if url in ("", "(program)"):
        return "browser / native"
    if "/e/" in low or url.endswith("/"):
        return "gallery shell"
    return "other"


class Recorder:
    """Profiler + tracing around one stretch of page activity: `await start()`, act, `await stop()`."""

    def __init__(self, page: sc.Page) -> None:
        self.page = page

    async def start(self) -> "Recorder":
        await self.page.send("Profiler.enable")
        await self.page.send("Profiler.setSamplingInterval", {"interval": 200})
        await self.page.send("Tracing.start", {
            "categories": "devtools.timeline,v8.execute,blink.user_timing",
            "transferMode": "ReportEvents",
        })
        await self.page.send("Profiler.start")
        return self

    async def stop(self, settle: float = 60.0) -> dict:
        """Stop both recorders and hand back the profile, the trace and the main-thread numbers."""
        self.profile = (await self.page.send("Profiler.stop")).get("profile", {})
        await self.page.send("Tracing.end")
        deadline = time.monotonic() + settle
        while time.monotonic() < deadline:
            await self.page.drain(until=0.5, quiet=0.2)
            if "Tracing.tracingComplete" in self.page.notifications:
                break
        events: list[dict] = []
        for chunk in self.page.notifications.get("Tracing.dataCollected", []):
            events.extend(chunk.get("value") or [])
        self_time, threads = trace_self_time(events)
        per_file, per_function, idle = js_self_time(self.profile)
        total_script = sum(per_file.values())
        buckets: Counter = Counter()
        for name, micros in self_time.items():
            buckets[BUCKETS.get(name, name)] += micros / 1000
        self.events = events
        return {
            "trace_events": len(events),
            "main_threads": threads,
            "trace_ms": {name: round(micros / 1000, 1) for name, micros in self_time.most_common()},
            "buckets_ms": {name: round(ms, 1) for name, ms in buckets.most_common(12)},
            "trace_total_ms": round(sum(self_time.values()) / 1000, 1),
            "js_total_ms": round(total_script, 1),
            "js_idle_ms": round(idle, 1),
            "js_by_owner": {kind: round(ms, 1) for kind, ms in
                            sorted(((kind, sum(ms for url, ms in per_file.items() if kind_of(url) == kind))
                                    for kind in {kind_of(url) for url in per_file}), key=lambda kv: -kv[1])},
            "js_by_file": {label: round(ms, 1) for label, ms in
                           sorted(_by_label(per_file).items(), key=lambda kv: -kv[1])},
            "js_by_function": {name: round(ms, 1) for name, ms in per_function.most_common(15)},
        }


def summarise(label: str, stats: dict, wall: float) -> str:
    extras = []
    if stats.get("per_thumbnail_js_ms"):
        extras.append(f"{stats['per_thumbnail_js_ms']:.0f} ms of JS per live thumbnail")
    header = (f"wall {wall:.2f} s · main-thread busy {stats['trace_total_ms'] / 1000:.2f} s "
              f"· JS sampled {stats['js_total_ms']:.0f} ms (idle {stats['js_idle_ms']:.0f} ms) "
              f"· {stats['main_threads']} renderer main thread(s) "
              f"· {stats['trace_events']} trace events")
    if extras:
        header += " · " + " · ".join(extras)
    lines = [f"### {label}", "", header, ""]
    lines += ["| where the main thread went | ms |", "|---|---:|"]
    lines += [f"| {name} | {ms:.0f} |" for name, ms in list(stats["buckets_ms"].items())[:12]]
    lines += ["", "| JS owner | ms |", "|---|---:|"]
    lines += [f"| {name} | {ms:.0f} |" for name, ms in stats["js_by_owner"].items()]
    lines += ["", "| JS file | ms |", "|---|---:|"]
    lines += [f"| `{label}` | {ms:.0f} |" for label, ms in stats["js_by_file"].items()]
    lines += ["", "| function | ms |", "|---|---:|"]
    lines += [f"| `{name}` | {ms:.0f} |" for name, ms in stats["js_by_function"].items()]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ scenarios

OUT = HERE / "out"


def save_artifacts(name: str, recording: "Recorder") -> None:
    """Keep the raw CPU profile (open it in DevTools: Performance > Load profile) and a gzipped trace."""
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"profile-{name}.cpuprofile").write_text(json.dumps(recording.profile), encoding="utf-8")
    with gzip.open(OUT / f"trace-{name}.json.gz", "wt", encoding="utf-8") as handle:
        json.dump({"traceEvents": recording.events}, handle)


async def profile_gallery(browser: sc.Browser, base: str) -> tuple[dict, str, "Recorder"]:
    page = await browser.page(base)
    try:
        recording = await Recorder(page).start()
        started = time.monotonic()
        await page.send("Page.navigate", {"url": base})
        await page.drain(until=60.0, quiet=3.0)
        wall = time.monotonic() - started
        stats = await recording.stop()
        thumbs = page.thumb_stats()
        stats["thumbnails"] = thumbs
        if thumbs["thumb_loaded"]:
            stats["per_thumbnail_js_ms"] = round(stats["js_total_ms"] / thumbs["thumb_loaded"], 1)
        return stats, summarise(f"Gallery, {thumbs['thumb_loaded']} live thumbnails", stats, wall), recording
    finally:
        await browser.close_page(page)


async def profile_thumbnail(browser: sc.Browser, thumb_url: str) -> tuple[dict, str, "Recorder"]:
    page = await browser.page(thumb_url)
    try:
        recording = await Recorder(page).start()
        started = time.monotonic()
        await page.send("Page.navigate", {"url": thumb_url})
        await page.drain(until=30.0, quiet=2.0)
        wall = time.monotonic() - started
        stats = await recording.stop()
        return stats, summarise("One thumbnail page, on its own", stats, wall), recording
    finally:
        await browser.close_page(page)


async def profile_drag(browser: sc.Browser, raw: str, steps: int, label: str) -> tuple[dict, str, "Recorder"]:
    page = await browser.page(raw)
    try:
        await page.send("Page.navigate", {"url": raw})
        await page.drain(until=30.0, quiet=1.5)
        ready = await page.evaluate("""(async () => {
          for (let i = 0; i < 120; i += 1) {
            if (window.exhibit && window.echarts && document.querySelector("#c svg")) return true;
            await new Promise((done) => setTimeout(done, 100));
          }
          return false;
        })()""")
        if not ready:
            raise SystemExit("the chart never drew in the slider page")
        drag = SLIDER_DRAG.replace("__STEPS__", str(steps))
        recording = await Recorder(page).start()
        started = time.monotonic()
        await page.evaluate(drag)
        wall = time.monotonic() - started
        stats = await recording.stop()
        return stats, summarise(f"Slider drag, {steps} inputs — {label}", stats, wall), recording
    finally:
        await browser.close_page(page)


SLIDER_DRAG = """(async () => {
  const slider = document.querySelector("#s");
  for (let i = 0; i < __STEPS__; i += 1) {
    slider.value = String(2 + (i % 10));
    slider.dispatchEvent(new Event("input", {bubbles: true}));
    await new Promise((done) => requestAnimationFrame(done));
  }
  await new Promise((done) => setTimeout(done, 1200));  // let the last transition settle
})()"""


def headline(report: dict) -> str:
    """The four numbers that explain the two complaints, pulled out of the scenarios."""
    gallery = report["scenarios"].get("gallery", {})
    thumb = report["scenarios"].get("thumbnail", {})
    redraw = report["scenarios"].get("drag_redraw", {})
    inplace = report["scenarios"].get("drag_inplace", {})
    lines = ["## What stands out", ""]
    if gallery:
        owners = list(gallery.get("js_by_owner", {}).items())
        compile_ms = (gallery["buckets_ms"].get("parse", 0)
                      + gallery["trace_ms"].get("v8.compile", 0)
                      + gallery["trace_ms"].get("v8.produceCache", 0))
        lines.append(
            f"- The gallery's {gallery['trace_total_ms'] / 1000:.1f} s of main-thread time is "
            f"{gallery.get('per_thumbnail_js_ms', 0):.0f} ms per live thumbnail, and "
            f"{owners[0][1] / gallery['js_total_ms'] * 100:.0f}% of its JS is `{owners[0][0]}` "
            f"({owners[1][0]}: {owners[1][1] / gallery['js_total_ms'] * 100:.0f}%)."
        )
        lines.append(
            f"- {compile_ms / 1000:.2f} s of that is parsing, compiling and caching the library sources "
            f"(HTML parse {gallery['buckets_ms'].get('parse', 0):.0f} ms, produceCache "
            f"{gallery['trace_ms'].get('v8.produceCache', 0):.0f} ms, compile "
            f"{gallery['trace_ms'].get('v8.compile', 0):.0f} ms) — paid again in every thumbnail iframe."
        )
    def owners_text(stats: dict) -> str:
        return ", ".join(f"{name} {ms:.0f} ms" for name, ms in list(stats.get("js_by_owner", {}).items())[:3])

    if thumb:
        lines.append(
            f"- One thumbnail on its own is cheap: {thumb['trace_total_ms']:.0f} ms of main-thread time "
            f"({owners_text(thumb)}), so the gallery's cost is the count, not any single page."
        )
    if redraw and inplace:
        lines.append(
            f"- The slider's cost is ECharts drawing, not the kit: per drag, {owners_text(redraw)} when the "
            f"chart is rebuilt on every input, {owners_text(inplace)} when it is updated in place. The kit's "
            f"own share is {redraw['js_by_owner'].get('exhibit page + kit', 0):.0f} ms versus "
            f"{inplace['js_by_owner'].get('exhibit page + kit', 0):.0f} ms."
        )
    lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ main

async def run(args) -> dict:
    print("building exhibits ...")
    await sc.build_store()
    sc.use_count(args.exhibits)
    base = sc.MOD._ensure_server()
    listings = await sc.MOD.ExhibitTool().invoke({"action": "list"})
    exhibit = next(item for item in listings["exhibits"] if item["title"].startswith("Sales"))
    raw_page = sc.raw_url(f"{base}e/{exhibit['exhibit_id']}", 1)
    thumb_url = f"{raw_page}?thumb=1&b=1"

    report: dict = {"browser": args.browser, "exhibits": args.exhibits,
                    "started": time.strftime("%Y-%m-%d %H:%M:%S"), "scenarios": {}}
    sections: list[str] = [
        "# Where the gallery and slider time goes",
        "",
        f"`eval/speed_profile.py`, {report['started']}, {Path(args.browser).name}, "
        f"{args.exhibits} exhibits in a throwaway store.",
        "",
    ]

    async with sc.Browser(args.browser, Path(tempfile.mkdtemp(prefix="profile-prof-"))) as browser:
        print("A. gallery ...")
        stats, md, raw = await profile_gallery(browser, base)
        save_artifacts("gallery", raw)
        report["scenarios"]["gallery"] = stats
        sections.append(md)
        print(f"   busy {stats['trace_total_ms'] / 1000:.2f} s, JS {stats['js_total_ms']:.0f} ms, "
              f"top: {list(stats['buckets_ms'].items())[:4]}")

        print("B. one thumbnail ...")
        stats, md, raw = await profile_thumbnail(browser, thumb_url)
        save_artifacts("thumbnail", raw)
        report["scenarios"]["thumbnail"] = stats
        sections.append(md)
        print(f"   busy {stats['trace_total_ms'] / 1000:.2f} s, JS {stats['js_total_ms']:.0f} ms, "
              f"top: {list(stats['buckets_ms'].items())[:4]}")

        for label, kind in (("redraw", "chart per input"), ("inplace", "in place")):
            print(f"C. slider drag ({kind}) ...")
            html = sc.slider_page(label, 24, 3, "bar")
            saved = await sc.show(f"Profile {kind}", html, view="freeform")
            raw = sc.raw_url(saved["url"], saved["version"])
            stats, md, artifacts = await profile_drag(browser, raw, args.inputs, kind)
            save_artifacts(f"drag-{label.replace('_', '-')}", artifacts)
            report["scenarios"][f"drag_{label}"] = stats
            sections.append(md)
            print(f"   busy {stats['trace_total_ms'] / 1000:.2f} s, JS {stats['js_total_ms']:.0f} ms, "
                  f"top: {list(stats['js_by_owner'].items())[:3]}")

    sections.insert(4, headline(report))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "profile-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out / "profile-report.md").write_text("\n".join(sections), encoding="utf-8")
    print(f"\nwrote {out / 'profile-report.md'}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Profile the exhibits gallery and a slider drag.")
    parser.add_argument("--out", default=str(HERE / "out"))
    parser.add_argument("--exhibits", type=int, default=50)
    parser.add_argument("--inputs", type=int, default=30)
    parser.add_argument("--browser", default=None)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    args.browser = sc.find_browser(args.browser)

    store_dir = tempfile.mkdtemp(prefix="profile-store-")
    os.environ["EXHIBIT_HOME"] = store_dir
    os.environ["EXHIBIT_NO_BROWSER"] = "1"
    os.environ["EXHIBIT_PDF_BROWSER"] = args.browser
    os.environ.pop("EXHIBIT_NO_LIB_DOWNLOAD", None)
    os.environ["EXHIBIT_NO_RENDER_CHECK"] = "1"
    sc.MOD._lib_cache.clear()
    try:
        asyncio.run(run(args))
    finally:
        sc.MOD._stop_server()
        if not args.keep:
            import shutil
            shutil.rmtree(store_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
