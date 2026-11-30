"""Speed checks for the two claims in TODO.md's "Speed (2026-11-12)" section:

1. "The Exhibits Gallery is laggy (many live thumbnails?)" - the gallery puts two `?thumb=1` iframes on
   every exhibit (a card and a list row), each loading the whole page with its kit. Measured here at
   1, 5, 10, 25 and 50 exhibits: bytes and requests the gallery pulls from the plugin server, how many
   thumbnails the browser actually loads (they're `loading="lazy"`), long tasks and main-thread time.
2. "Some interactive elements flash repeatedly while a value changes" - the skill tells the agent to call
   `exhibit.chart` again on the same element whenever a slider moves (SKILL.md, "Filters and views"), and
   the kit answers each call by disposing the ECharts instance and building a new one. Measured here for
   30 slider steps, against a page that updates the drawn chart in place.

Also times `show` itself, with and without the headless-browser render check, since that is the latency the
agent waits for.

Everything runs against the plugin's own server and store, in a temporary EXHIBIT_HOME (nothing in
~/.exhibit is read or changed). The browser is driven over the DevTools protocol, so no extra Python
packages are needed beyond `websockets`.

Usage:
    python3 eval/speed_check.py [--out DIR] [--exhibits 1,5,10,25,50] [--inputs 30]
        [--browser PATH] [--keep]

The browser defaults to $EXHIBIT_PDF_BROWSER, then a headless Chrome/Chromium on PATH. A Playwright
headless shell works: set EXHIBIT_PDF_BROWSER to chrome-headless-shell and LD_LIBRARY_PATH to its libs.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import websockets

REPO = Path(__file__).resolve().parents[1]
TOOL_FILE = REPO / "plugin" / "exhibit" / "tools" / "exhibit_tool.py"
BROWSER_CANDIDATES = ("msedge", "chrome", "chromium", "chromium-browser", "google-chrome")


# ------------------------------------------------------------------ the tool

def load_tool():
    spec = importlib.util.spec_from_file_location("exhibit_tool_speed", TOOL_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = load_tool()


async def show(title: str, html: str, **extra) -> dict:
    inputs = {"action": "show", "title": title, "html": html, "open": False}
    inputs.update(extra)
    result = await MOD.ExhibitTool().invoke(inputs)
    if not result.get("success"):
        raise SystemExit(f"show failed: {result}")
    return result


def raw_url(url: str, version: int) -> str:
    head, _, exhibit_id = url.rpartition("/e/")
    return f"{head}/raw/{exhibit_id}/{version}"


# ------------------------------------------------------------------ pages

CHART_PAGE = """<!doctype html><meta charset="utf-8"><title>Sales</title>
<h1>Sales</h1><div id="c"></div>
<script>
exhibit.chart("#c", {type: "bar", title: "Sales by month", yLabel: "Sales ($k)",
  x: ["Jan", "Feb", "Mar", "Apr", "May", "Jun"],
  series: {North: [42, 45, 48, 51, 49, 54], South: [38, 37, 41, 44, 46, 47]}});
</script>"""

DIAGRAM_PAGE = """<!doctype html><meta charset="utf-8"><title>Flow</title>
<h1>Refund process</h1>
<pre class="exhibit-diagram" data-name="Refund">
flowchart TD
  A[Request] --> B{Under 30 days?}
  B -->|yes| C[Refund]
  B -->|no| D[Escalate]
%% step A
%% step B
%% step C
</pre>"""

PLAIN_PAGE = """<!doctype html><meta charset="utf-8"><title>Notes</title>
<h1>Findings</h1><h2>What we saw</h2><p>{filler}</p><h2>What it means</h2><p>{filler}</p>"""

SLIDER_HEAD = """<!doctype html><meta charset="utf-8"><title>Tracker</title>
<h1>Completed per week</h1>
<p>Points shown: <b id="n">6</b></p>
<input id="s" type="range" min="2" max="12" value="6">
<div id="c"></div>
<script>
const labels = __LABELS__;
const values = __SERIES__;
const slider = document.querySelector("#s");
const shown = () => Number(slider.value);
"""

# The documented pattern (SKILL.md, "Filters and views"): call exhibit.chart again on the same element.
SLIDER_REDRAW = SLIDER_HEAD + """
function draw() {
  const n = shown();
  document.querySelector("#n").textContent = String(n);
  const series = {};
  for (const [name, points] of Object.entries(values)) series[name] = points.slice(0, n * __STEP__);
  exhibit.chart("#c", {type: "__TYPE__", title: "Tasks", yLabel: "Tasks",
    x: labels.slice(0, n * __STEP__), series});
}
slider.addEventListener("input", draw);
draw();
</script>"""

# In place: the same ECharts instance takes the new data, nothing is torn down.
SLIDER_INPLACE = SLIDER_HEAD + """
let chart = null;
function draw() {
  const n = shown();
  document.querySelector("#n").textContent = String(n);
  const series = {};
  for (const [name, points] of Object.entries(values)) series[name] = points.slice(0, n * __STEP__);
  if (!chart) {
    exhibit.chart("#c", {type: "__TYPE__", title: "Tasks", yLabel: "Tasks",
      x: labels.slice(0, n * __STEP__), series}).then(() => {
        chart = echarts.getInstanceByDom(document.querySelector("#c"));
      });
    return;
  }
  chart.setOption({xAxis: {data: labels.slice(0, n * __STEP__)},
    series: Object.entries(series).map(([name, data]) => ({name, data}))});
}
slider.addEventListener("input", draw);
draw();
</script>"""


def slider_page(kind: str, points: int, series_count: int, chart_type: str) -> str:
    """A slider page whose chart shows `n * step` of `points` points, drawn the documented way or in place."""
    step = max(1, points // 12)
    labels = json.dumps([f"W{i + 1}" for i in range(points)])
    values = json.dumps({
        f"Series {k + 1}": [(i * (k + 2) * 7) % 41 for i in range(points)]
        for k in range(series_count)
    })
    template = SLIDER_REDRAW if kind == "redraw" else SLIDER_INPLACE
    return (template.replace("__LABELS__", labels).replace("__SERIES__", values)
            .replace("__STEP__", str(step)).replace("__TYPE__", chart_type))


def filler(sentences: int = 12) -> str:
    return " ".join(
        "The run finished with a smaller spread than the one before it, and the slowest call was the first."
        for _ in range(sentences)
    )


# ------------------------------------------------------------------ browser

def find_browser(explicit: str | None) -> str:
    for candidate in (explicit, os.environ.get("EXHIBIT_PDF_BROWSER")):
        if candidate and os.path.isfile(candidate):
            return candidate
    for name in BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit(
        "no browser found: pass --browser PATH (or set EXHIBIT_PDF_BROWSER). "
        "A Playwright chrome-headless-shell works if its libs are on LD_LIBRARY_PATH."
    )


class Page:
    """One DevTools target, with the network and long-task numbers the checks need."""

    LONG_TASK_SCRIPT = """
window.__lt = [];
try {
  new PerformanceObserver((list) => {
    for (const entry of list.getEntries()) window.__lt.push(entry.duration);
  }).observe({type: "longtask", buffered: true});
} catch (err) {}
"""

    def __init__(self, ws, session_id: str, target_id: str) -> None:
        self.ws, self.session_id, self.target_id = ws, session_id, target_id
        self._next_id = 1
        self.requests: dict[str, dict] = {}
        self.notifications: dict[str, list] = {}
        self.server_origin = ""

    def _feed(self, frame: dict) -> None:
        """Keep every notification (traces, profile chunks) and update the network table."""
        method = frame.get("method", "")
        params = frame.get("params", {})
        self.notifications.setdefault(method, []).append(params)
        self.on_event(method, params)

    async def send(self, method: str, params: dict | None = None) -> dict:
        message = {"id": self._next_id, "method": method, "params": params or {},
                   "sessionId": self.session_id}
        self._next_id += 1
        await self.ws.send(json.dumps(message))
        while True:
            frame = json.loads(await self.ws.recv())
            if "method" in frame:
                self._feed(frame)
            if frame.get("id") == message["id"]:
                if "error" in frame:
                    raise RuntimeError(f"{method}: {frame['error']}")
                return frame.get("result", {})

    async def evaluate(self, expression: str):
        result = await self.send("Runtime.evaluate", {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
        })
        if "exceptionDetails" in result:
            raise RuntimeError(f"page error: {result['exceptionDetails'].get('text')}")
        return result["result"].get("value")

    def on_event(self, method: str, params: dict) -> None:
        if method == "Network.requestWillBeSent":
            url = params["request"]["url"]
            if self.server_origin and url.startswith(self.server_origin):
                self.requests[params["requestId"]] = {"url": url, "start": params["timestamp"], "bytes": 0}
        elif method == "Network.loadingFinished":
            entry = self.requests.get(params["requestId"])
            if entry is not None:
                entry["bytes"] = params.get("encodedDataLength") or 0
                entry["end"] = params["timestamp"]

    async def drain(self, until: float, quiet: float = 0.4) -> None:
        """Read events until nothing new arrives for `quiet` seconds or `until` passes."""
        deadline = time.monotonic() + until
        last = time.monotonic()
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=0.1)
            except asyncio.TimeoutError:
                if time.monotonic() - last >= quiet:
                    return
                continue
            frame = json.loads(raw)
            if "method" in frame:
                last = time.monotonic()
                self._feed(frame)

    def thumb_stats(self) -> dict:
        thumbs = [r for r in self.requests.values() if "?thumb=1" in r["url"]]
        finished = [r for r in thumbs if "end" in r]
        main = [r for r in self.requests.values() if "?thumb=1" not in r["url"]]
        t0 = min((r["start"] for r in main), default=0.0)
        return {
            "thumb_requests": len(thumbs),
            "thumb_loaded": len(finished),
            "thumb_bytes_kb": round(sum(r["bytes"] for r in finished) / 1024, 1),
            "all_bytes_kb": round(sum(r["bytes"] for r in self.requests.values()) / 1024, 1),
            "last_thumb_seconds": round(max((r["end"] for r in finished), default=t0) - t0, 2) if finished else None,
        }


class Browser:
    def __init__(self, path: str, workdir: Path) -> None:
        self.path, self.workdir, self.port = path, workdir, 0
        self.proc: subprocess.Popen | None = None
        self.ws = None

    async def __aenter__(self) -> "Browser":
        profile = self.workdir / "profile"
        profile.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            [self.path, "--remote-debugging-port=0", f"--user-data-dir={profile}", "--no-first-run",
             "--disable-gpu", "--hide-scrollbars", "--window-size=1280,900", "--no-sandbox",
             "--disable-dev-shm-usage", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        line = b""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = self.proc.stderr.readline()
            if b"DevTools listening on" in line:
                break
            if self.proc.poll() is not None:
                raise SystemExit(f"browser exited: {line.decode('utf-8', 'replace')}")
        else:
            raise SystemExit("browser did not start")
        url = re.search(rb"ws://\S+", line).group(0).decode()
        self.ws = await websockets.connect(url, max_size=64 * 1024 * 1024)
        return self

    async def __aexit__(self, *exc) -> None:
        if self.ws is not None:
            await self.ws.close()
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    async def _browser_call(self, method: str, params: dict | None = None) -> dict:
        await self.ws.send(json.dumps({"id": 9000, "method": method, "params": params or {}}))
        while True:
            frame = json.loads(await self.ws.recv())
            if frame.get("id") == 9000:
                return frame.get("result", {})

    async def page(self, origin: str) -> Page:
        target = (await self._browser_call("Target.createTarget", {"url": "about:blank"}))["targetId"]
        attached = await self._browser_call("Target.attachToTarget", {"targetId": target, "flatten": True})
        page = Page(self.ws, attached["sessionId"], target)
        page.server_origin = origin
        for domain in ("Page", "Network", "Runtime", "Performance"):
            await page.send(f"{domain}.enable")
        await page.send("Page.addScriptToEvaluateOnNewDocument", {"source": Page.LONG_TASK_SCRIPT})
        return page

    async def close_page(self, page: Page) -> None:
        await self._browser_call("Target.closeTarget", {"targetId": page.target_id})


async def navigate(page: Page, url: str, settle: float = 20.0) -> dict:
    started = time.monotonic()
    await page.send("Page.navigate", {"url": url})
    await page.drain(until=settle)
    wall = time.monotonic() - started
    timing = await page.evaluate("""(() => {
      const nav = performance.getEntriesByType("navigation")[0] || {};
      const fcp = performance.getEntriesByName("first-contentful-paint")[0] || {};
      const lt = window.__lt || [];
      const blocked = lt.reduce((sum, d) => sum + Math.max(0, d - 50), 0);
      return {dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd, fcp: fcp.startTime,
              longtasks: lt.length, blocked_ms: Math.round(blocked)};
    })()""")
    timing["wall_seconds"] = round(wall, 2)
    return timing


async def perf_delta(page: Page, before: dict) -> dict:
    """Main-thread time spent between two Performance.getMetrics snapshots."""
    now = {m["name"]: m["value"] for m in (await page.send("Performance.getMetrics"))["metrics"]}
    out = {}
    for key, label in (("TaskDuration", "task_ms"), ("ScriptDuration", "script_ms"),
                       ("LayoutDuration", "layout_ms"), ("RecalcStyleDuration", "style_ms")):
        out[label] = round((now.get(key, 0.0) - before.get(key, 0.0)) * 1000, 1)
    return out


# ------------------------------------------------------------------ checks

async def build_store() -> None:
    """Three exhibit kinds, saved once and set aside; each gallery size is cloned from them."""
    await show("Notes", PLAIN_PAGE.format(filler=filler()), view="freeform")
    await show("Sales", CHART_PAGE, view="freeform")
    await show("Refund flow", DIAGRAM_PAGE, view="freeform")
    exhibits = Path(os.environ["EXHIBIT_HOME"]) / "exhibits"
    templates = Path(os.environ["EXHIBIT_HOME"]) / "_templates"
    templates.mkdir(exist_ok=True)
    for saved in sorted(p for p in exhibits.iterdir() if p.is_dir()):
        shutil.move(str(saved), str(templates / saved.name))


def use_count(count: int) -> None:
    """Make the store hold exactly `count` exhibits, copied from the three templates."""
    home = Path(os.environ["EXHIBIT_HOME"])
    exhibits, templates = home / "exhibits", home / "_templates"
    shutil.rmtree(exhibits, ignore_errors=True)
    exhibits.mkdir()
    kinds = sorted(templates.iterdir())
    for n in range(count):
        target = exhibits / f"speed-{n:03d}"
        shutil.copytree(kinds[n % len(kinds)], target)
        meta_path = target / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["id"], meta["title"] = target.name, f"{meta.get('title', 'Exhibit')} {n}"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")


async def gallery_check(browser: Browser, base: str, counts: list[int]) -> list[dict]:
    results = []
    for count in counts:
        use_count(count)
        page = await browser.page(base)
        try:
            before = {m["name"]: m["value"] for m in (await page.send("Performance.getMetrics"))["metrics"]}
            timing = await navigate(page, base)
            on_load = {**page.thumb_stats()}
            load_spent = await perf_delta(page, before)
            frames = await page.evaluate("document.querySelectorAll('iframe').length")
            rows = await page.evaluate("document.querySelectorAll('.file-wrap').length")
            cards = await page.evaluate("document.querySelectorAll('.card-wrap').length")
            # Scroll the whole gallery, as a reader does: every lazy thumbnail below the fold loads then.
            await page.evaluate("""(async () => {
              const step = Math.round(window.innerHeight * 0.8);
              for (let y = 0; y < document.body.scrollHeight; y += step) {
                window.scrollTo(0, y);
                await new Promise((done) => setTimeout(done, 250));
              }
            })()""")
            await page.drain(until=30.0, quiet=0.8)
            after_scroll = page.thumb_stats()
            scroll_timing = await page.evaluate("""(() => {
              const lt = window.__lt || [];
              return {longtasks: lt.length, blocked_ms: Math.round(lt.reduce((s, d) => s + Math.max(0, d - 50), 0))};
            })()""")
            scroll_spent = await perf_delta(page, before)
        finally:
            await browser.close_page(page)
        results.append({
            "exhibits": count, "iframes": frames, "cards": cards, "rows": rows,
            "load": {**timing, **on_load, **load_spent},
            "scroll": {**after_scroll, **scroll_timing, **scroll_spent},
        })
        print(f"  gallery {count:>3}: {frames:>3} iframes, load {timing['load']:>6.0f} ms, "
              f"{on_load['thumb_loaded']}/{on_load['thumb_requests']} thumbnails, "
              f"{on_load['thumb_bytes_kb']:>7} kB, {timing['longtasks']} long tasks "
              f"({timing['blocked_ms']} ms), main thread {load_spent['task_ms']:>6} ms "
              f"(script {load_spent['script_ms']}, style {load_spent['style_ms']}); "
              f"after scrolling {after_scroll['thumb_loaded']} thumbnails, "
              f"main thread {scroll_spent['task_ms']} ms")
    return results


SLIDER_PROBE = """(async () => {
  const slider = document.querySelector("#s");
  const out = {inits: 0, disposed: 0, steps: 0};
  const init = echarts.init;
  echarts.init = function (...args) { out.inits += 1; return init.apply(this, args); };
  const getByDom = echarts.getInstanceByDom;
  echarts.getInstanceByDom = function (el) {
    const found = getByDom.call(this, el);
    return found;
  };
  const el = document.querySelector("#c");
  const before = el.querySelectorAll("*").length;
  const t0 = performance.now();
  window.__lt.length = 0;
  out.empty_frames = 0;
  out.svg_replaced = 0;
  let lastSvg = document.querySelector("#c svg");
  for (let i = 0; i < __STEPS__; i += 1) {
    slider.value = String(2 + (i % 10));
    slider.dispatchEvent(new Event("input", {bubbles: true}));
    out.steps += 1;
    await new Promise((done) => requestAnimationFrame(done));
    const svg = document.querySelector("#c svg");
    if (!svg || svg.childElementCount === 0) out.empty_frames += 1;
    if (svg !== lastSvg) { out.svg_replaced += 1; lastSvg = svg; }
  }
  out.total_ms = Math.round(performance.now() - t0);
  out.per_step_ms = Math.round(out.total_ms / out.steps);
  out.nodes_before = before;
  out.nodes_after = document.querySelector("#c").querySelectorAll("*").length;
  out.longtasks = window.__lt.length;
  out.blocked_ms = Math.round(window.__lt.reduce((sum, d) => sum + Math.max(0, d - 50), 0));
  return out;
})()"""


async def slider_check(browser: Browser, base: str, steps: int) -> list[dict]:
    results = []
    variants = [
        ("chart per input, 12 bars", "redraw", 12, 3, "bar"),
        ("in place, 12 bars", "inplace", 12, 3, "bar"),
        ("chart per input, 400 points", "redraw", 400, 4, "line"),
        ("in place, 400 points", "inplace", 400, 4, "line"),
    ]
    for name, kind, points, series_count, chart_type in variants:
        html = slider_page(kind, points, series_count, chart_type)
        result = await show(f"Tracker {name}", html, view="freeform")
        page = await browser.page(base)
        try:
            await navigate(page, raw_url(result["url"], result["version"]))
            ready = await page.evaluate("""(async () => {
              for (let i = 0; i < 120; i += 1) {
                if (window.exhibit && window.echarts && document.querySelector("#c svg")) return true;
                await new Promise((done) => setTimeout(done, 100));
              }
              return false;
            })()""")
            if not ready:
                body = await page.evaluate("document.body.innerText.slice(0, 300)")
                raise SystemExit(f"the chart never drew in the slider page ({body!r})")
            before = {m["name"]: m["value"] for m in (await page.send("Performance.getMetrics"))["metrics"]}
            probe = await page.evaluate(SLIDER_PROBE.replace("__STEPS__", str(steps)))
            spent = await perf_delta(page, before)
        finally:
            await browser.close_page(page)
        row = {"variant": name, "kind": kind, "points": points, "series": series_count, **probe, **spent}
        results.append(row)
        print(f"  {name:<24} {probe['per_step_ms']:>3} ms/step, {probe['inits']:>2} ECharts builds, "
              f"{probe['svg_replaced']:>2} new SVGs, {probe['empty_frames']:>2} frames with no chart, "
              f"{probe['longtasks']:>2} long tasks "
              f"({probe['blocked_ms']} ms), script {spent['script_ms']:>6} ms, style {spent['style_ms']:>5} ms, "
              f"nodes {probe['nodes_before']}->{probe['nodes_after']}")
    return results


async def show_latency(rounds: int) -> list[dict]:
    """show without a browser (save only), then with it (render check plus the slide/page layout)."""
    browser = os.environ.get("EXHIBIT_PDF_BROWSER", "")
    # Both the render check and the slide/page layout need the browser; without one, show saves only.
    configs = (
        ("no browser", ""),
        ("browser", browser),
    )
    rows = []
    for name, html in (("plain", PLAIN_PAGE.format(filler=filler())), ("chart", CHART_PAGE),
                       ("diagram", DIAGRAM_PAGE)):
        for label, browser_path in configs:
            os.environ["EXHIBIT_PDF_BROWSER"] = browser_path
            if label == "browser":
                os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
            else:
                os.environ["EXHIBIT_NO_RENDER_CHECK"] = "1"
            times = []
            for n in range(rounds):
                started = time.perf_counter()
                await show(f"{name} {label} {n}", html, view="freeform")
                times.append((time.perf_counter() - started) * 1000)
            rows.append({"page": name, "mode": label, "mean_ms": round(statistics.mean(times)),
                         "median_ms": round(statistics.median(times)), "min_ms": round(min(times))})
            print(f"  show {name:<8} {label:<10}: mean {rows[-1]['mean_ms']:>6} ms "
                  f"(min {rows[-1]['min_ms']} ms)")
    os.environ["EXHIBIT_PDF_BROWSER"] = browser
    os.environ["EXHIBIT_NO_RENDER_CHECK"] = "1"
    return rows


# ------------------------------------------------------------------ main

async def run(args) -> dict:
    store = Path(os.environ["EXHIBIT_HOME"])
    base = ""
    report: dict = {"browser": args.browser, "steps": {}, "started": time.strftime("%Y-%m-%d %H:%M:%S")}

    print("building exhibits ...")
    started = time.perf_counter()
    await build_store()
    report["build_seconds"] = round(time.perf_counter() - started, 1)
    base = MOD._ensure_server()
    print(f"server: {base}  (store {store})")

    async with Browser(args.browser, Path(tempfile.mkdtemp(prefix="speed-prof-"))) as browser:
        print("gallery:")
        report["steps"]["gallery"] = await gallery_check(browser, base, args.exhibits)
        print("slider:")
        report["steps"]["slider"] = await slider_check(browser, base, args.inputs)

    print("show latency:")
    report["steps"]["show"] = await show_latency(args.rounds)
    report["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the exhibit gallery and slider redraw cost.")
    parser.add_argument("--out", default=str(REPO / "eval" / "out"), help="where report.json goes")
    parser.add_argument("--exhibits", default="1,5,10,25,50", help="gallery sizes to measure")
    parser.add_argument("--inputs", type=int, default=30, help="slider steps per variant")
    parser.add_argument("--rounds", type=int, default=3, help="show repeats per page kind")
    parser.add_argument("--browser", default=None, help="headless Chrome/Chromium to drive")
    parser.add_argument("--keep", action="store_true", help="keep the temporary exhibit store")
    args = parser.parse_args()
    args.exhibits = [int(n) for n in args.exhibits.split(",") if n.strip()]
    args.browser = find_browser(args.browser)

    store_dir = tempfile.mkdtemp(prefix="exhibit-speed-")
    os.environ["EXHIBIT_HOME"] = store_dir
    os.environ["EXHIBIT_NO_BROWSER"] = "1"
    os.environ["EXHIBIT_PDF_BROWSER"] = args.browser
    os.environ.pop("EXHIBIT_NO_LIB_DOWNLOAD", None)
    MOD._lib_cache.clear()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    try:
        report = asyncio.run(run(args))
    finally:
        MOD._stop_server()
        if not args.keep:
            shutil.rmtree(store_dir, ignore_errors=True)
    path = out / "speed-report.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nreport: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
