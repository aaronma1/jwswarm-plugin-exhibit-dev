"""Serve a standalone Exhibits Gallery with a made-up store, for the gallery speed repro.

The gallery's slowness is a matter of count: every exhibit gets two live preview iframes, each
one loading the whole page with its kit and libraries. This script makes that count easy to
reach with the repo's current plugin: it builds three template exhibits (plain page, chart,
diagram), copies them until the store holds --count of them, then serves the gallery on a free
port and keeps serving until Ctrl-C.

It runs on JiuwenSwarm's venv, which `just gallery` handles (the plugin imports the real
openjiuwen). Nothing outside --home is written and ~/.exhibit is left alone: the store is
throwaway, and the plugin's library copy is reused from ~/.exhibit/lib when it is there, so
nothing is downloaded.

Usage:
    just gallery                  # 200 exhibits, store in .cache/gallery
    just gallery 25 /tmp/store    # or pick both
    .cache/jiuwenswarm/.venv/bin/python scripts/serve-gallery.py [--count N] [--home DIR] [--fresh]

The URL is printed and also written to <home>/url.txt. It carries the server's secret token, so
treat it as private.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_HOME = REPO / ".cache" / "gallery"

# The three pages the store is made of: a text page, a chart page and a diagram page, so the
# previews differ in what they cost the way a real gallery does.
TEMPLATES = (("Notes", "plain"), ("Sales", "chart"), ("Refund flow", "diagram"))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=200, help="exhibits in the store (default 200)")
    parser.add_argument("--home", default=str(DEFAULT_HOME), help=f"store to serve (default {DEFAULT_HOME})")
    parser.add_argument("--fresh", action="store_true", help="delete the store first, then build it again")
    return parser.parse_args()


def exhibit_count(exhibits: Path) -> int:
    return sum(1 for p in exhibits.iterdir() if p.is_dir()) if exhibits.is_dir() else 0


def page_for(sc, kind: str) -> str:  # the measurement script's own pages, so the repro matches it
    return {"chart": sc.CHART_PAGE, "diagram": sc.DIAGRAM_PAGE}.get(
        kind, sc.PLAIN_PAGE.format(filler=sc.filler()))


async def build(sc, home: Path, count: int) -> str:
    exhibits, templates = home / "exhibits", home / "_templates"
    if not templates.is_dir() or not any(templates.iterdir()):
        print(f"building {len(TEMPLATES)} template exhibits ...", file=sys.stderr, flush=True)
        for title, kind in TEMPLATES:
            await sc.show(title, page_for(sc, kind), view="freeform")
        templates.mkdir(parents=True, exist_ok=True)
        for saved in sorted(p for p in exhibits.iterdir() if p.is_dir()):
            shutil.move(str(saved), str(templates / saved.name))
    if exhibit_count(exhibits) != count:
        print(f"filling the store with {count} exhibits ...", file=sys.stderr, flush=True)
        sc.use_count(count)  # wipes and refills the store from the templates
    return sc.MOD._ensure_server()


def main() -> int:
    args = parse_args()
    if args.count < 1:
        print("error: --count must be at least 1", file=sys.stderr)
        return 2
    home = Path(args.home).expanduser().resolve()
    if args.fresh:
        shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True, exist_ok=True)

    # Before the tool is imported: its store path and the render check are read from the environment.
    os.environ["EXHIBIT_HOME"] = str(home)
    os.environ["EXHIBIT_NO_BROWSER"] = "1"  # the render check is agent-side, not part of the gallery

    # Reuse the library copy already downloaded for the app instead of fetching from jsDelivr per page.
    lib_src, lib_dst = Path.home() / ".exhibit" / "lib", home / "lib"
    if lib_src.is_dir() and not lib_dst.exists():
        shutil.copytree(lib_src, lib_dst)

    # The pages it fills the store with come from eval/speed_check.py, which loads the repo's
    # current plugin (plugin/exhibit/tools/exhibit_tool.py).
    sys.path.insert(0, str(REPO / "eval"))
    import speed_check as sc  # noqa: PLC0415  (after EXHIBIT_HOME is set, which loads it)

    url = asyncio.run(build(sc, home, args.count))
    (home / "url.txt").write_text(url + "\n", encoding="utf-8")
    print(f"store:   {home} ({args.count} exhibits)")
    print(f"gallery: {url}", flush=True)
    print("Ctrl-C stops it.", file=sys.stderr, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
