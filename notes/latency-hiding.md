# Hiding latency in the exhibit pages (2026-11-30)

What the reader waits for, in the order they meet it: the gallery, a card's preview, the
viewer, the page's first paint, the first chart, the first slider move. This note lists where
each wait can be hidden, how much time that saves, and the change in the code.

**Scope.** Only the path the user's own browser runs. The headless browser the plugin starts
for the render check and the slides/pages outline is agent-side latency (`show`, `read`) and
is not counted here; nor is the eval harness's browser.

**Evidence.**

- `eval/speed_profile.py` → `eval/out/profile-report.md`, `.json`, and the raw `.cpuprofile`
  and trace files (50 exhibits, throwaway store, headless Chrome, 2026-11-30).
- `eval/speed_check.py` → `eval/out/speed-report.json` (gallery sizes 1–50, slider probes).
- Line references are `plugin/exhibit/tools/exhibit_tool.py` unless noted.

**Percentages** are stated against an explicit denominator. `measured` means the number comes
from the artifacts above; `est.` means arithmetic on code paths that were never timed.

## Status (2026-11-30)

Fixes 1–3 have landed in `plugin/exhibit/tools/exhibit_tool.py` (`rollPreviews` in the gallery
script). Fixes 4–8 are untouched.

- **A rolling window.** The window is 1.5 times the gallery's height, centred on what is shown,
  and comes first: its pictures are asked for four at a time (as many as the plugin makes at
  once), nearest the middle first, so the rows on screen never wait behind rows scrolled past.
  A live page exists only inside the window and is removed when its row leaves it.
- **Pictures ahead of the scroll.** Once the window is served, the other rows' pictures are asked
  for two at a time, those the scroll is heading for first. An idle 200-exhibit gallery had all
  200 pictures after 56 s, and a jump to the bottom was then instant (2.2 s without).
- **Kept pictures after an update.** The build id is a hash of the tool file, so every plugin
  update (and every edit in development) made all pictures out of date and the gallery blank
  again. An out-of-date picture is now served at once and made again in the background (two
  workers). After a build change: visible previews ready in 0.34 s instead of 1.8 s, and no blank
  rows while scrolling at 600 px/s (6 of the ~11 in view before).
- **Still slow: a first visit.** With no picture kept, each one costs a headless browser: 0.2–0.3 s
  for a text page, 0.3 s for a chart, 0.6 s for a diagram, of which ~0.17 s is the browser
  starting. The first screen takes ~2 s, and scrolling at once at 600 px/s shows ~7 of ~11 rows
  blank (unchanged). Next levers: one browser kept running, or picturing at `show`.
- **Which path the numbers belong to.** The ~4.2 s in the summary was measured on live preview
  pages, which 0.4.4 only shows when no picture can be made (on the measuring box no browser could
  start). Where pictures work, 0.4.4 was already at ~0.2 s of main-thread time on open; there the
  change saves browser launches, not time. Measured 2026-11-30, headless Chromium, single runs:

  | | 0.4.4 | now |
  |---|---|---|
  | 200 exhibits, pictures: requests on open | 46 | 11 |
  | visible previews ready, cold / warm | 2.1 s / 0.65 s | ~2.3 s / 0.6 s |
  | requests after a fast scroll to the bottom, cold | 200 | 55 |
  | 60 exhibits, no picture: live pages on open | 46 | 11 |
  | main-thread time on open | 3.06 s | 1.17 s |
  | live pages after scrolling to the bottom | 60 | 13 |

- **Scrolling does ask for pictures.** An earlier version of this note said "none while
  scrolling"; that came from `eval/speed_check.py`, whose scroll step uses `window.scrollTo` while
  the list scrolls inside `<main>`, so it never moved. Before the rolling window, a fast scroll to
  the bottom of a cold 200-exhibit gallery asked for all 200 pictures, and the rows at the bottom
  waited 20 s behind them; now they are ready 1.7 s after arriving.
- **The picture browser.** `_pdf_browser` finds the Chromium Playwright downloaded; when its
  `libnspr4`/`libnss3` are missing, `_ensure_browser_libs` fetches the two packages with
  `apt-get download` and unpacks them under `~/.cache/exhibit/browser-libs` (no root). The live
  page remains the fallback when no picture can be made. `#files` is rendered `hidden`.
- **References below are stale.** The line numbers in sections 1–8 are those of the 0.4.3 file,
  whose gallery still put the iframes in the HTML. Section 8's two references are not a theme
  broadcast, and none was found in the gallery script. "How to verify" predates pictures:
  `speed_check.py` counts only live-page requests.

## Summary

| # | Where | Timesave | % saved | Of what | Confidence |
|---|---|---|---|---|---|
| 1 | Gallery previews | ~4.2 s off open | **~90 %** / ≥56 % | main-thread busy 4.68 s / wall 7.46 s | measured |
| 2 | Gallery first paint | ~50–120 ms | ~1–3 % / 0.7–1.6 % | busy / wall | partly measured |
| 3 | Preview placeholders | ~0.1–2 s perceived | ~50–90 % | blank window, open → first preview | est. |
| **1–3** | **Gallery open** | **~4.2–4.4 s** | **~92 %** / ≥58 % | busy / wall | measured + est. |
| 4 | Viewer cover | ~200–600 ms | ~40–70 % | current cover duration | est. |
| 5 | Page panel | ~100–300 ms | ~10–30 % | viewer open | est. |
| 6 | Chart data | ~2–30 ms; 1.5 s worst | ~5–40 %; ~100 % worst | chart first paint | partly measured |
| 7 | Slider | ~0 ms; 30/30 → 0/30 flashes | 100 % of re-animations | slider input | measured |
| 8 | Theme toggle | ~0.1–0.2 s | ~50–70 % | theme toggle | est. |

Items 1–3 are one change and carry nearly all of the measured win. 4 and 6 are contained
edits with no product trade-off. 7 is a flicker fix, not a speed fix — see "Corrections".

## What the profile confirms (the base for the numbers)

- Gallery open: **4.68 s** of renderer main-thread work, **7.46 s** wall, 2.24 s of it idle,
  5.25 s of JS samples. Reproduced independently: the union of all main-thread trace spans is
  4684.5 ms, and 82 of 100 preview iframes load **without scrolling**.
- Almost all of it is inside the preview iframes, and it is concentrated: Mermaid **2.37 s**
  (45 % of JS, ~16 diagram frames), browser/native 2.07 s (39 %), ECharts 0.50 s (10 %), the
  exhibit page + kit 0.29 s (6 %), the gallery's own script 18 ms.
- One preview alone is cheap (86 ms busy, 103 ms JS for the chart page), so the cost is the
  count — and the count is not proportional to what is on screen.
- `v8.produceCache` is 478 ms of the 4.68 s, all of it Mermaid: 16 events of 4.2 MB each, none
  flagged "code-cache available", while ECharts' 820 KB bytecode is reused across frames. That
  is a per-diagram-frame cache rebuild, not a compile-per-frame (the 120 ms of `v8.compile` is
  90 % inline page + kit script). Relevant to fix 1 only if previews stay live; a static or
  deferred preview removes it entirely.
- Slider: 10 inputs gave 10 ECharts builds and **10 brand-new SVG trees**, 14–17 ms per step,
  no long tasks. Drawing cost is 192 ms rebuilding vs 204 ms in place per 30 inputs; the kit's
  own share is 52 ms vs 7 ms.

## 1. Gallery creates 100 preview iframes for ~3 visible previews

**Finding.** `_gallery` emits both a card frame and a row frame for every exhibit
(`:2363-2388`), so 50 exhibits put 100 `<iframe>`s in the HTML at parse time. `layout()`
(`:2410-2427`) only hides the duplicate rows *after* the browser has started loading them, and
47 more rows are simply below the fold. Result: 82 of 100 frames load with no scrolling, while
about 3 cards are on screen. The card's scale is 300 %, the row's 1200 % (`:491-504`).

**Timesave.** ~4.2 s of the 4.68 s main-thread time moved off open (82 → ~9 frames: visible
cards plus one screen of rows) — ~90 % of the busy time, at least 56 % of the 7.46 s wall. The
work is deferred, not deleted: deferred previews still cost when scrolled to. Only a static
image removes it.

**Code change.** Render `data-src` plus a skeleton instead of `<iframe src>`; create the
iframe in `layout()` for wraps that are not `hidden`, and in an `IntersectionObserver`
(`rootMargin: 200px`) for rows; render the rest on `requestIdleCallback`. One preview per
exhibit falls out for free (only the visible wrap ever gets an iframe) — the card and row for
the same exhibit currently duplicate the same URL, and only one of them is ever shown. On
search or a breakpoint change, destroy and recreate (rare).

## 2. `#files` is painted, then collapsed

**Finding.** The list is server-rendered without `hidden`, and `layout()` sets
`files.hidden = rows.length <= columns` after parse (`:2423-2426`). The first paint therefore
lays out 50 rows and 50 mini frames that are collapsed a moment later.

**Timesave.** ~50–120 ms to first paint, against 79 ms layout + 82 ms paint for the whole
gallery (1–3 % of busy, under 2 % of wall). Worth doing because it is a visible flash, not
because of the milliseconds.

**Code change.** Emit `<div class="files" id="files" hidden>`; `layout()` already unhides it.

## 3. The preview area is blank until a whole page loads

**Finding.** `.thumb` is only a background colour (`:491`) until the iframe paints; the card's
title, summary and dates are server-rendered and appear at once, so the hole is the preview.

**Timesave.** ~0.1–2 s of perceived blank, depending on the preview's kind (a diagram preview
is the slow end); the card reads as complete in under a frame.

**Code change.** Put a skeleton inside `.thumb` (the exhibit's icon, or an accent stripe from
its metadata); keep `data-src` and swap the live iframe in on `pointerenter`/`focus` after
~120 ms, or immediately when it is the visible card. Works with fix 1; a hover-only upgrade is
the cheapest version and hides the cost behind user intent.

## 4. The viewer cover waits for more than first paint

**Finding.** `coverUntilReady` → `maybeReady` (`:2085-2131`) needs the iframe's `load` **and**
a `framePaged` message, then `restorePlace()` adds 250 ms (document) or a rAF, with a 600 ms
fallback (`:2109-2110`). The cover is honest about layout but outlives first paint.

**Timesave.** ~200–600 ms perceived per open, ~40–70 % of the current cover duration. No
artifact times viewer open; treat this as structural, not measured.

**Code change.** Uncover on the page's first `hello` (the bridge already posts it at `:6109`)
or first paint, with a short opacity fade. Keep the cover only for the re-mold in Slides and
Document views, where layout shift would otherwise be visible.

## 5. Page-panel thumbnails render on open

**Finding.** `exhibit-shown` calls `askThumbs(0)` (`:6069`) for the Slides and Document
views, which runs `html-to-image.toPng` **per slide** — or one whole page strip — on the same
thread as the exhibit's first paint (`:7408-7432`).

**Timesave.** ~100–300 ms for an 8-slide deck (~10–30 % of an estimated 0.6–1.2 s open), and
it is directly in front of first paint rather than after it.

**Code change.** Trigger on first panel open (or `requestIdleCallback`), not on
`exhibit-shown`. Write the sprite next to the version (`thumb-v<n>.json`) and reuse it, so
the second open is free.

## 6. Each chart re-fetches the whole data JSON

**Finding.** The viewer bridge answers every `get` with a fresh `fetch(data_url)`
(`:2294-2300`), so an N-chart page makes N round trips for the same file; the kit then blocks
on it with a 1.5 s timeout before drawing (`:3303`).

**Timesave.** ~2–30 ms of chart first paint in the common case (one localhost round trip plus
JSON parse, times extra charts) — ~5–40 %; up to 1.5 s of blank chart in the worst case, where
the fix is ~100 % of the wait.

**Code change.** Fetch the data once at viewer boot, answer the bridge from memory. In the kit,
draw the base spec immediately and `setOption` the saved edits onto the same instance when
they arrive (no rebuild).

## 7. Every slider input disposes and rebuilds the chart

**Finding.** `exhibit.chart` again on the same element runs
`getInstanceByDom(el).dispose()` then `echarts.init()` (`:3312-3320`), with animation on.
Measured: 10/10 inputs produced a new SVG tree, 14–17 ms per step; the draw-in animation
restarts each time. That restart is the "flash repeatedly" the user reported.

**Timesave.** **~0 ms of latency.** The profile does not support a per-step saving: ECharts
drawing is 192 ms rebuilding vs 204 ms updating in place per 30 inputs, and the kit's own share
(52 ms → 7 ms) is under 2 ms per step. What it saves is 100 % of the re-animations (30/30 →
0/30 new SVG trees), and it guarantees the previous frame stays on screen instead of going
blank.

**Code change.** Reuse the instance when the new spec's type and shape match:
`setOption(partial, {notMerge: false})` with `animation: false` /
`animationDurationUpdate: 0` for the update. Keep the existing edit fingerprint and saved-key
logic. Coalesce inputs to one update per `requestAnimationFrame` (a drag can fire faster than
frames).

## 8. Theme switch redraws every preview

**Finding.** The gallery broadcasts the theme to every preview iframe and each redraws
(`:2436`, `:2504`), including previews that will load fresh the next time they are shown.

**Timesave.** ~1–2 ms per frame by arithmetic, so ~0.1–0.2 s of freeze on a 100-frame gallery
(~50–70 % of the toggle, est.). Falls to ~0 if fix 1 lands, because most frames no longer
exist.

**Code change.** Message only frames that have been visible since the switch; deferred and
`data-src` previews pick the theme up when they load.

## Corrections to earlier drafts of this analysis

- **Slider timesave retracted.** An earlier estimate of 12–15 ms per input is not supported;
  see fix 7. Quote it as smoothness, not speed.
- **"0.9 s of parsing, compiling and caching the library sources" is mislabelled.** The 478 ms
  of `produceCache` is Mermaid's code cache; the 120 ms of `v8.compile` is 90 % inline page and
  kit script (107 ms), and the 299 ms of `ParseHTML` is 82 HTML documents. Only the
  `produceCache` line belongs to the libraries.
- **"Paid again in every thumbnail iframe" is too broad.** Mermaid is only in diagram pages
  (~16 frames), and only its 4.2 MB bytecode fails to be reused; ECharts' cache is shared.
- **`speed_profile.py`'s "one thumbnail" scenario is the chart page**, the cheapest kind. A
  diagram preview alone is several times that (the gallery averages ~85 ms of Mermaid JS per
  diagram frame plus ~30 ms of cache production), so the 86 ms figure is a floor, not a
  representative preview.
- **`js_total` (5.25 s) exceeds trace busy (4.68 s).** The V8 profiler keeps a JS frame on the
  stack while that JS is blocked in native work, so JS-sampled time is a share, not a
  wall-clock budget.

## How to verify

Add `performance.mark`/`measure` around these, since the profile only reports total busy time,
not how much of it happened after the reader could see what they asked for:

- gallery: first paint; first visible preview painted; last visible preview loaded; input
  latency during the first scroll;
- viewer: `uncover`; first chart paint; page-panel sprites posted;
- slider: time from `input` to the next painted frame, and count of new SVG trees.

Then run `eval/speed_check.py` with the gallery unchanged and with fix 1 in place, and compare
`load.task_ms`, `script_ms`, long tasks and `thumb_loaded` at 50 exhibits. The expected shape:
`thumb_loaded` ~9 instead of 82, `task_ms` ~0.5 s instead of ~3.7 s, long tasks ~0.
