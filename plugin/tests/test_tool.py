"""Tests for the exhibit tool.

Run with plugin\\run_tests.ps1: they need Python 3.11 with the real openjiuwen framework, like WorkSwarm.
"""

import asyncio
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
import urllib.error
import urllib.request
from pathlib import Path

TOOL_FILE = Path(__file__).parents[1] / "exhibit" / "tools" / "exhibit_tool.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("exhibit_tool", TOOL_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()
# Pages made with the presets before 0.4.1: exhibits made from them must keep working.
LEGACY_PRESETS = Path(__file__).resolve().parent / "fixtures" / "legacy-presets"
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(url, method="GET", body=None, headers=None):
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with _NO_PROXY.open(request, timeout=5) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8")


class ExhibitToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["EXHIBIT_HOME"] = self.tmp.name
        os.environ["EXHIBIT_NO_BROWSER"] = "1"
        os.environ["EXHIBIT_NO_LIB_DOWNLOAD"] = "1"
        os.environ["EXHIBIT_NO_RENDER_CHECK"] = "1"  # a headless browser per show; one test turns it on
        MOD._lib_cache.clear()
        self.tool = MOD.ExhibitTool()

    def tearDown(self):
        MOD._stop_server()
        self.tmp.cleanup()

    def call(self, **inputs):
        return asyncio.run(self.tool.invoke(inputs))

    def show(self, **extra):
        inputs = {"action": "show", "title": "Test exhibit", "html": "<p>Hello</p>"}
        inputs.update(extra)
        result = self.call(**inputs)
        self.assertTrue(result["success"], result)
        return result

    # Tool behavior ---------------------------------------------------------
    def test_card_lists_all_actions(self):
        self.assertEqual(self.tool.card.name, "exhibit")
        self.assertEqual(self.tool.card.input_params["properties"]["action"]["enum"], list(MOD._ACTIONS))

    def test_card_is_directly_visible(self):
        # Progressive tool loading hides tools that don't declare an exposure.
        self.assertIsNotNone(MOD.ToolExposure)
        self.assertEqual(self.tool.card.exposure, MOD.ToolExposure.DIRECT)

    # Edits (0.4.2) ------------------------------------------------------------
    def test_show_edits_change_the_latest_version(self):
        # 0.4.2: ~85% of user-asked changes rewrote the whole page (median 13.6k chars, about a minute).
        # show takes edits on the saved page instead, like str_replace: no file round-trip, any chat.
        first = self.show(html="<h1>Packing list</h1>\n<ul>\n  <li>Umbrella</li>\n</ul>")
        xid = first["exhibit_id"]
        edited = self.call(action="show", exhibit_id=xid, edits=[
            {"old": "<h1>Packing list</h1>", "new": "<h1>Beach packing list</h1>"},
            {"old": "<ul> <li>Umbrella</li>", "new": "<ul>\n  <li>Umbrella</li>\n  <li>Sunscreen</li>"},  # whitespace differs
        ])
        self.assertTrue(edited["success"], edited)
        self.assertEqual(edited["version"], 2)
        page = MOD._exhibit_html(xid, None)[0]
        self.assertIn("<h1>Beach packing list</h1>", page)
        self.assertIn("<li>Sunscreen</li>", page)
        self.assertEqual(page.count("<!doctype html>"), 1)  # the stored page isn't wrapped twice

    def test_gallery_pictures_are_made_once_and_kept(self):
        # 0.4.3: the gallery ran every exhibit as two live pages (266 for 133 exhibits): slow to load and scroll.
        # Each version is pictured once, light and dark, kept, and made again when its saved data changes.
        exhibit = self.show(html="<style>@media (prefers-color-scheme: dark){body{background:#111;color:#eee}}</style>"
                                 "<h1>Rent</h1><p>1500</p>")
        xid, base = exhibit["exhibit_id"], exhibit["url"].split("/e/")[0] + "/"
        with mock.patch.object(MOD, "_pdf_browser", return_value=None):  # no browser: no picture, a live page instead
            self.assertIsNone(MOD._gallery_picture(xid, 1))
            self.assertEqual(_http(f"{base}thumb/{xid}/1")[0], 404)
        self.assertIsNone(MOD._gallery_picture(xid, 9))  # no such version
        if MOD._pdf_browser() is None:
            return
        light, dark = MOD._gallery_picture(xid, 1), MOD._gallery_picture(xid, 1, dark=True)
        self.assertTrue(light.read_bytes().startswith(b"\x89PNG") and dark.read_bytes().startswith(b"\x89PNG"))
        self.assertNotEqual(light.read_bytes(), dark.read_bytes())
        with mock.patch.object(MOD.subprocess, "run", side_effect=AssertionError("made again")):
            self.assertEqual(MOD._gallery_picture(xid, 1), light)  # kept
            with _NO_PROXY.open(f"{base}thumb/{xid}/1", timeout=5) as served:
                self.assertEqual(served.headers.get("Content-Type"), "image/png")
                self.assertTrue(served.read().startswith(b"\x89PNG"))
        os.utime(light, (light.stat().st_mtime - 60,) * 2)  # made a minute before the data changes
        MOD._apply_data_op(xid, {"op": "set", "key": "rent", "value": 1600})
        self.assertFalse(MOD._picture_fresh(light))  # saved data changed
        # 2026-11-30: an out-of-date picture is shown at once and made again behind it (a gallery was blank,
        # then filled in at a few pictures a second, after every plugin update).
        self.assertEqual(MOD._gallery_picture(xid, 1), light)
        deadline = time.monotonic() + 30
        while not MOD._picture_fresh(light) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(MOD._picture_fresh(light))

    def test_fixes_go_through_edits_even_for_a_page_sent_as_a_file(self):
        # 2026-11-26: agents that sent a long page as an html_file fixed it by rewriting the file whole each time
        # (and WorkSwarm makes them read it before overwriting), so each fix put the page in the chat twice.
        self.assertIn("if you sent it as an html_file, don't edit or rewrite that file, send the edits instead", MOD._EDITS_HINT)
        self.assertIn("once the exhibit is shown, change it with edits, not by editing or", TOOL_FILE.read_text(encoding="utf-8"))
        skill = (TOOL_FILE.parent.parent / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("once the exhibit is shown, change it with `edits` (below), never by editing, rewriting or re-sending the file", skill)

    def test_preset_comes_before_planning(self):
        # DeepSeek v4 Pro (2026-11-19) spent 37-155 s planning the whole page before calling preset, then planned
        # again after the answer. preset is the next call after the instructions; the plan comes after the answer.
        text = TOOL_FILE.read_text(encoding="utf-8")
        self.assertIn("call preset first (no name needed), before you plan or research it", text)
        self.assertIn("preset: call it first for a new exhibit", text)
        skill = (TOOL_FILE.parent.parent / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("your next call after reading these instructions, before you plan the page", skill)
        self.assertIn("After `preset` has answered and before writing, plan each section", skill)

    def test_headless_browser_runs_without_background_services(self):
        # 2026-11-25: Edge sometimes took ~15 s to shut down after the page was done, so 1 show in 30 took ~20 s.
        # Every headless run (render check, slide and page outlines, PDF export) starts with its background
        # services off.
        commands = []
        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            raise OSError("no browser here")
        with mock.patch.object(MOD, "_pdf_browser", return_value="edge.exe"), mock.patch.object(MOD.subprocess, "run", fake_run):
            MOD._headless_dom("http://127.0.0.1:1/x", 1000, 5)
            xid = self.show(html="<h1>Report</h1><p>Text</p>")["exhibit_id"]
            try: MOD._export_pdf(xid, None)
            except Exception: pass
        self.assertGreaterEqual(len(commands), 2)
        for cmd in commands:
            for flag in ("--disable-background-networking", "--disable-component-update", "--disable-breakpad"):
                self.assertIn(flag, cmd)

    def test_item_rail_makes_room_in_a_narrow_window(self):
        # 0.4.3: in a narrow window the content runs to the edge, and the rail's buttons were drawn on top of it.
        # The page gets a gutter while there's no room (Page and Document views; the slides keep room at their
        # sides), and the Document view fits its paper to the width left.
        items = MOD._ITEMS_SCRIPT
        self.assertIn('html[data-exhibit-rail-room]{padding-right:" + GUTTER + "px!important}', items)
        self.assertIn("room ? right + GUTTER + NEED <= width : right + NEED > width", items)
        self.assertIn("!window.__exhibitMoldView", items)
        self.assertIn("scale = Math.min(1, (room - 32) / W);", MOD._DOCUMENT_SCRIPT)

    def test_edits_without_an_id_go_to_this_chats_exhibit(self):
        # 0.4.3 testing (Toronto): edits sent without exhibit_id were refused; told to add the id, the agent re-sent
        # the id without its edits 12 times. Edits with no id change the exhibit this chat last made or changed.
        mine = MOD._run({"action": "show", "title": "Mine", "html": "<p>Rent is 1500</p>"}, "web_a1")["exhibit_id"]
        MOD._run({"action": "show", "title": "Other chat", "html": "<p>Rent is 1500</p>"}, "web_b2")
        changed = MOD._run({"action": "show", "edits": [{"old": "1500", "new": "1600"}]}, "web_a1")
        self.assertEqual((changed["exhibit_id"], changed["version"]), (mine, 2))
        self.assertIn("1600", MOD._exhibit_html(mine, None)[0])
        orphan = self.call(action="show", edits=[{"old": "1500", "new": "1700"}])  # no chat, no exhibit of its own
        self.assertEqual(orphan["error_code"], "invalid_input")
        # A change whose edits didn't come with it is told how the call should look, with its own id.
        bare = self.call(action="show", exhibit_id=mine)
        self.assertEqual(bare["error_code"], "missing_html")
        self.assertIn(f'"exhibit_id": "{mine}", "edits": [', bare["error"])

    def test_show_refuses_the_same_page_again(self):
        # 0.4.3: agents meaning to change an exhibit re-sent its unchanged file, and each call saved a copy and
        # reported success (2026-11-18: 12 copies in 5 exhibits, up to 4 in a turn).
        page = "<!doctype html><html><head><title>T</title></head><body><p>Rent</p></body></html>"
        xid = self.show(html=page)["exhibit_id"]
        again = self.call(action="show", exhibit_id=xid, html=page)
        self.assertEqual((again["success"], again["error_code"]), (False, "no_change"), again)
        self.assertIn("exactly version 1", again["error"])
        self.assertEqual(len(MOD._load_meta(xid)["versions"]), 1)
        # A changed page, or the same page under a new title, is saved.
        self.assertTrue(self.call(action="show", exhibit_id=xid, html=page.replace("Rent", "Lease"))["success"])
        self.assertTrue(self.call(action="show", exhibit_id=xid, html=page.replace("Rent", "Lease"), title="New name")["success"])

    def test_show_edits_that_miss_save_nothing_and_say_why(self):
        xid = self.show(html="<p>Rent is 1500 a month.</p><p>Food</p><p>Food</p>")["exhibit_id"]
        cases = (
            ([{"old": "Rent is 1600 a month", "new": "x"}], "edit_not_found", "first 2 words"),
            ([{"old": "<p>Food</p>", "new": "x"}], "edit_not_unique", "occurs 2 times"),
            ([{"old": "Rent", "new": "Lease"}, {"old": "Rent", "new": "x"}], "edit_not_found", "edit 2"),
            ([{"old": "", "new": "x"}], "invalid_input", "Edit 1 needs"),
            ([], None, None),
        )
        for edits, code, text in cases:
            result = self.call(action="show", exhibit_id=xid, edits=edits)
            if code is None:
                self.assertEqual(result["error_code"], "missing_html")  # an empty list is no edits
                continue
            self.assertEqual((result["success"], result["error_code"]), (False, code), result)
            self.assertIn(text, result["error"] if "error" in result else str(result))
        self.assertEqual(len(MOD._load_meta(xid)["versions"]), 1)
        both = self.call(action="show", exhibit_id=xid, html="<p>x</p>", edits=[{"old": "Food", "new": "y"}])
        self.assertEqual(both["error_code"], "invalid_input")
        new = self.call(action="show", title="New", edits=[{"old": "a", "new": "b"}])
        self.assertEqual(new["error_code"], "invalid_input")
        self.assertIn("edits", self.tool.card.input_params["properties"])
        # Some models send the list as a JSON string.
        as_text = self.call(action="show", exhibit_id=xid, edits=json.dumps([{"old": "Rent is 1500", "new": "Rent is 1600"}]))
        self.assertTrue(as_text["success"], as_text)
        # A long old text that drifted is found by its longest matching start, without one search per word.
        long_old = "Rent is 1600 " + " ".join(f"w{i}" for i in range(2000))
        with mock.patch.object(MOD.re, "search", wraps=MOD.re.search) as searched:
            miss = self.call(action="show", exhibit_id=xid, edits=[{"old": long_old, "new": "x"}])
        self.assertIn("first 3 words", miss["error"])
        self.assertLess(searched.call_count, 30)

    # Presets -----------------------------------------------------------------
    def test_preset_sets_the_view_a_new_exhibit_opens_in(self):
        # 0.4.1: no starting pages. The user's pick only sets the view the next new exhibit opens in.
        for name, view in (("document", "document"), ("slides", "slides"), ("Freeform ", "page"),
                           ("none", "page"), ("charts", "page")):  # old names still work
            result = self.call(action="preset", name=name)
            self.assertTrue(result["success"], result)
            self.assertEqual(result["view"], view)
            self.assertNotIn("html", result)
            self.assertIn("one idea per section", result["next"])
        self.call(action="preset", name="slides")
        shown = self.show(title="Picked slides")
        self.assertEqual(shown["view"], "slides")
        self.assertEqual(MOD._load_meta(shown["exhibit_id"])["view"], "slides")
        self.assertIn("&view=slides", _http(shown["url"])[2])  # the viewer opens in it
        self.assertEqual(self.show(title="Not picked")["view"], "page")  # each pick is used once

    def test_preset_without_a_name_lists_them_and_bad_names_fail(self):
        listed = self.call(action="preset")
        self.assertEqual([p["name"] for p in listed["presets"]], ["document", "slides", "freeform"])
        bad = self.call(action="preset", name="poster")
        self.assertEqual((bad["success"], bad["error_code"]), (False, "invalid_preset"))
        self.assertEqual(self.tool.card.input_params["properties"]["name"]["enum"], ["document", "slides", "freeform"])

    def test_preset_files_follow_the_exhibit_rules(self):
        for name in ("document", "slides"):
            page = (LEGACY_PRESETS / f"{name}.html").read_text(encoding="utf-8")
            self.assertTrue(page.startswith("<!doctype html>"), name)
            # Theme: light by default, dark only for the screen theme, and paper always light.
            self.assertIn("@media (prefers-color-scheme: dark)", page, name)
            self.assertIn("@media print", page, name)
            # CSP: nothing loaded from the network, so nothing for the page's CSP to block.
            self.assertNotRegex(page, r'(?:src|href)\s*=\s*"(?:https?:)?//', name)
            self.assertNotRegex(page, r"@import|url\(\s*['\"]?https?:", name)
            self.assertNotRegex(page, r"\bfetch\(|XMLHttpRequest|localStorage", name)
            # The guidance comment stays a single comment.
            comment = page.split("<!--", 1)[1].split("-->", 1)[0]
            self.assertNotIn("--", comment, name)
            # Served through the viewer with the saved-data bridge, like any exhibit.
            shown = self.show(title=f"Preset {name}", html=page)
            status, _, served = _http(shown["url"].replace("/e/", "/raw/") + "/1")
            self.assertEqual(status, 200)
            self.assertIn("window.exhibit", served)

    def test_titles_show_what_kind_of_exhibit_it_is(self):
        doc = self.show(title="Report", html=(LEGACY_PRESETS / "document.html").read_text(encoding="utf-8"))
        deck = self.show(title="Deck", html=(LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8"))
        plain = self.show(title="Plain")
        kinds = {r["exhibit_id"]: MOD._exhibit_kind(MOD._load_meta(r["exhibit_id"])) for r in (doc, deck, plain)}
        self.assertEqual(list(kinds.values()), ["document", "slides", "freeform"])
        viewer = _http(doc["url"])[2]
        self.assertIn('class="kind kind-document"', viewer.split('id="title"')[0].rsplit("<header", 1)[1])
        # PDF export is offered for documents and slides only, by the kind of the version shown.
        self.assertIn('if (true) formats.push({ label: "PDF (.pdf)"', viewer)
        self.assertIn("if (false) formats.push", _http(plain["url"])[2])
        self.assertIn("if (true) formats.push", _http(deck["url"])[2])
        gallery = _http(doc["url"].split("/e/")[0] + "/")[2]
        self.assertEqual(gallery.count('class="kind kind-document"'), 3)  # card, list row, open tab
        self.assertIn('"kind": "freeform"', gallery)  # for search results

    def test_exhibits_made_from_old_presets_keep_working_and_change_freely(self):
        doc_page = (LEGACY_PRESETS / "document.html").read_text(encoding="utf-8")
        deck_page = (LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8")
        doc = self.show(title="Report", html=doc_page)
        deck = self.show(title="Deck", html=deck_page)
        self.assertEqual((doc["view"], deck["view"]), ("document", "slides"))
        meta = lambda r: MOD._load_meta(r["exhibit_id"])
        self.assertEqual(meta(doc)["versions"][0]["preset"], "document")  # recorded with the version
        # Versions saved before 0.2.3 stored freeform as "exhibit": they still read as freeform.
        self.assertEqual(MOD._exhibit_kind({"id": "x", "versions": [{"version": 1, "preset": "exhibit"}]}), "freeform")
        # No format to keep any more: an old deck's next version can be any page, and it opens in Slides.
        made_before = meta(deck)
        made_before.pop("view", None)
        MOD._atomic_write(MOD._exhibit_dir(deck["exhibit_id"]) / "meta.json", json.dumps(made_before))
        edited = self.show(exhibit_id=deck["exhibit_id"], html="<h1>Q3</h1><h2>One</h2><p>a</p>")
        self.assertTrue(edited["success"], edited)
        self.assertEqual((edited["view"], meta(deck)["view"]), ("slides", "slides"))
        self.assertIn("&view=slides", _http(deck["url"])[2])
        self.assertTrue(self.show(exhibit_id=doc["exhibit_id"], html=deck_page)["success"])
        # The old decks' locked geometry still applies to their old versions.
        raw = _http(deck["url"].replace("/e/", "/raw/") + "/1")[2]
        self.assertIn("@page{size:13.333in 7.5in!important", raw)
        self.assertIn(".slide{aspect-ratio:16/9!important}", raw)
        # Speaker notes were removed; any left in older decks stay hidden.
        self.assertIn("#notes-panel,.notes-panel,.slide .notes{display:none!important}", raw)

    def test_the_view_last_seen_is_saved_and_shown_by_the_icon(self):
        shown = self.show(title="Plain")
        base = shown["url"].split("/e/")[0]
        put = lambda view: _http(base + "/api/" + shown["exhibit_id"] + "/view", "PUT",
                                 json.dumps({"view": view}).encode(), {"Content-Type": "application/json"})
        self.assertEqual(put("poster")[0], 400)
        self.assertEqual(put("document")[0], 200)
        self.assertEqual(self.call(action="read", exhibit_id=shown["exhibit_id"])["view"], "document")
        viewer = _http(shown["url"])[2]
        self.assertIn('let currentView = "document"', viewer)
        self.assertIn('<span id="view-icon"><span class="kind kind-document"', viewer)
        self.assertIn('"kind": "document"', _http(base + "/")[2])  # the gallery's icon too
        _http(shown["url"] + "?view=slides")  # opening it in another view makes that the last one
        self.assertEqual(MOD._load_meta(shown["exhibit_id"])["view"], "slides")

    def test_missing_page_error_says_what_the_call_had(self):
        # The agent kept insisting it sent html_file; the error now lists exactly what arrived.
        exhibit = self.show()
        missing = self.call(action="show", exhibit_id=exhibit["exhibit_id"], open=True)
        self.assertEqual(missing["error_code"], "missing_html")
        self.assertIn("your call had only action, exhibit_id, open,", missing["error"])
        self.assertIn("html_file", missing["error"])
        new = self.call(action="show", title="New", open=True)  # a new exhibit's call: the general wording
        self.assertIn("Your call had only: action, title, open.", new["error"])

    def test_slides_preset_has_no_controls_of_its_own_and_fits_its_text(self):
        page = (LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8")
        # Printing is in Export, and moving between slides is added by Exhibit, not written in the deck.
        self.assertNotIn('class="controls"', page)
        self.assertNotIn('class="edge', page)
        self.assertNotIn("print()", page)
        self.assertNotIn('bridge.set("slide"', page)
        self.assertIn("const fit = (slide)", page)
        self.assertIn(".slide.overfull > .in { overflow-y: auto; }", page)
        self.assertNotIn("40 words", page)

    def test_pages_and_slides_get_navigation_from_exhibit_not_the_page(self):
        deck = self.show(title="Deck", html=(LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8"))
        doc = self.show(title="Report", html=(LEGACY_PRESETS / "document.html").read_text(encoding="utf-8"))
        plain = self.show(title="Plain")
        raw = lambda r, extra="": _http(r["url"].replace("/e/", "/raw/") + "/1" + extra)[2]
        # Decks get slide navigation (also in thumbnails, to show the first slide); documents get pages.
        self.assertIn("const standalone = parent === window, thumbnail = false", raw(deck))
        self.assertIn("thumbnail = true", raw(deck, "?thumb=1"))
        self.assertIn("const W = 816, H = 1056", raw(doc))
        for page in (raw(deck), raw(doc)):
            self.assertIn('channel: "exhibit-pages"', page)
        self.assertNotIn("exhibit-pages", raw(plain))
        # The scripts land in the real <head>, not in the preset's guidance comment (which mentions
        # <header>), so the saved-data bridge works in documents too.
        for page in (raw(deck), raw(doc)):
            comment_end = page.index("-->")
            self.assertGreater(page.index("window.exhibit = {"), comment_end)
        # The top bar has the page control for documents and slides only.
        self.assertIn('id="pager"', _http(deck["url"])[2])
        self.assertIn('aria-label="Current slide"', _http(deck["url"])[2])
        self.assertIn('aria-label="Current page"', _http(doc["url"])[2])
        # A freeform page has its page control hidden until it's switched to the Slides or Document view.
        self.assertIn('id="pager" role="group" aria-label="Pages" hidden', _http(plain["url"])[2])
        # An exported deck brings its own buttons; an exported document its pages.
        self.assertIn("exhibit-slide-nav", MOD._export_html(deck["exhibit_id"], None)[1])
        self.assertIn("exhibit-page-stage", MOD._export_html(doc["exhibit_id"], None)[1])
        self.assertNotIn("exhibit-slide-nav", MOD._export_html(plain["exhibit_id"], None)[1])

    @unittest.skipUnless(MOD._pdf_browser(), "needs Edge or Chrome")
    def test_pdf_of_a_document_is_letter_pages(self):
        doc = self.show(title="Report", html=(LEGACY_PRESETS / "document.html").read_text(encoding="utf-8"))
        _, pdf = MOD._export_pdf(doc["exhibit_id"], None)
        self.assertEqual(set(re.findall(rb"/MediaBox\s*\[([^\]]*)\]", pdf)), {b"0 0 612 792"})

    def test_duplicate_names_get_numbered(self):
        first = self.show(title="Benchmark results")
        second = self.show(title="Benchmark results")
        third = self.show(title="benchmark RESULTS")  # case doesn't matter
        self.assertEqual(first["title"], "Benchmark results")
        self.assertEqual(second["title"], "Benchmark results (2)")
        self.assertEqual(third["title"], "benchmark RESULTS (3)")
        again = self.show(title="Benchmark results (2)")  # no "(2) (2)"
        self.assertEqual(again["title"], "Benchmark results (4)")
        # A new version keeping its own title isn't renumbered.
        kept = self.show(exhibit_id=second["exhibit_id"], title="Benchmark results (2)", html="<p>v2</p>")
        self.assertEqual(kept["title"], "Benchmark results (2)")
        # Renaming onto a taken name is numbered too; renaming to its own name isn't.
        self.assertEqual(MOD._rename_exhibit(first["exhibit_id"], "Benchmark results (3)")["title"], "Benchmark results (5)")
        self.assertEqual(MOD._rename_exhibit(second["exhibit_id"], "Benchmark results (2)")["title"], "Benchmark results (2)")
        self.assertEqual(MOD._rename_exhibit(second["exhibit_id"], "Something new")["title"], "Something new")
        long_title = "x" * MOD._MAX_TITLE_CHARS
        self.show(title=long_title)
        numbered = self.show(title=long_title)["title"]
        self.assertTrue(numbered.endswith(" (2)") and len(numbered) == MOD._MAX_TITLE_CHARS)

    def test_show_creates_exhibit_and_wraps_body_html(self):
        result = self.show()
        self.assertEqual(result["version"], 1)
        self.assertFalse(result["opened"])
        self.assertTrue(result["exhibit_id"].startswith("test-exhibit-"))
        saved = Path(self.tmp.name, "exhibits", result["exhibit_id"], "v1.html").read_text(encoding="utf-8")
        self.assertIn("<!doctype html>", saved)
        self.assertIn("<p>Hello</p>", saved)

    def test_show_with_exhibit_id_adds_a_version(self):
        first = self.show()
        second = self.show(exhibit_id=first["exhibit_id"], title=None, html="<!doctype html><html><body>v2</body></html>")
        self.assertEqual(second["version"], 2)
        listed = self.call(action="list")["exhibits"]
        self.assertEqual(listed[0]["versions"], 2)

    def test_full_documents_are_kept_as_is(self):
        doc = "<!DOCTYPE html><html><head></head><body>x</body></html>"
        result = self.show(html=doc)
        saved = Path(self.tmp.name, "exhibits", result["exhibit_id"], "v1.html").read_text(encoding="utf-8")
        self.assertEqual(saved, doc)

    def test_bad_inputs_return_error_codes(self):
        self.assertEqual(self.call(action="nope")["error_code"], "invalid_input")
        self.assertEqual(self.call(action="show", title="t", html="  ")["error_code"], "missing_html")
        self.assertEqual(self.call(action="show", html="<p>x</p>")["error_code"], "invalid_input")
        self.assertEqual(self.call(action="read", exhibit_id="../etc")["error_code"], "invalid_exhibit_id")
        self.assertEqual(self.call(action="read", exhibit_id="missing-abc123")["error_code"], "exhibit_not_found")
        exhibit = self.show()
        self.assertEqual(self.call(action="open", exhibit_id=exhibit["exhibit_id"], version=5)["error_code"], "invalid_version")
        too_big = "x" * (MOD._MAX_HTML_BYTES + 1)
        self.assertEqual(self.call(action="show", title="t", html=too_big)["error_code"], "too_large")

    def test_delete_needs_confirmation(self):
        exhibit = self.show()
        self.assertEqual(self.call(action="delete", exhibit_id=exhibit["exhibit_id"])["error_code"], "confirmation_required")
        self.assertTrue(self.call(action="delete", exhibit_id=exhibit["exhibit_id"], confirm=True)["success"])
        self.assertEqual(self.call(action="list")["exhibits"], [])

    def test_bulk_delete_removes_several_at_once(self):
        ids = [self.show(title=t)["exhibit_id"] for t in ("One", "Two", "Three")]
        keep = self.show(title="Keep")["exhibit_id"]
        names = [ids[0], "#" + ids[1].rsplit("-", 1)[1], ids[2], "gone-000000"]
        refused = self.call(action="delete", exhibit_ids=names)
        self.assertEqual(refused["error_code"], "confirmation_required")
        result = self.call(action="delete", exhibit_ids=json.dumps(names), confirm=True)  # a JSON string works too
        self.assertEqual(result["deleted"], ids)
        self.assertEqual(result["not_found"], ["gone-000000"])
        self.assertEqual([e["exhibit_id"] for e in self.call(action="list")["exhibits"]], [keep])
        self.assertEqual(self.call(action="delete", exhibit_ids=[], confirm=True)["error_code"], "invalid_input")
        self.assertIn("exhibit_ids", self.tool.card.input_params["properties"])

    def test_read_returns_data_and_html(self):
        exhibit = self.show()
        MOD._apply_data_op(exhibit["exhibit_id"], {"op": "set", "key": "count", "value": 3})
        result = self.call(action="read", exhibit_id=exhibit["exhibit_id"], include_html=True)
        self.assertEqual(result["data"], {"count": 3})
        self.assertIn("<p>Hello</p>", result["html"])
        self.assertFalse(result["truncated"])

    def test_data_ops_and_size_limit(self):
        exhibit_id = self.show()["exhibit_id"]
        MOD._apply_data_op(exhibit_id, {"op": "set", "key": "a", "value": [1, 2]})
        MOD._apply_data_op(exhibit_id, {"op": "set", "key": "b", "value": {"x": True}})
        MOD._apply_data_op(exhibit_id, {"op": "delete", "key": "a"})
        self.assertEqual(MOD._read_data(exhibit_id), {"b": {"x": True}})
        MOD._apply_data_op(exhibit_id, {"op": "clear"})
        self.assertEqual(MOD._read_data(exhibit_id), {})
        with self.assertRaises(MOD._ToolFailure):
            MOD._apply_data_op(exhibit_id, {"op": "set", "key": "big", "value": "x" * (MOD._MAX_DATA_BYTES + 1)})
        with self.assertRaises(MOD._ToolFailure):
            MOD._apply_data_op(exhibit_id, {"op": "drop"})

    # Server ------------------------------------------------------------------
    def test_server_serves_shell_and_sandboxed_exhibit(self):
        exhibit = self.show()
        status, headers, body = _http(exhibit["url"])
        self.assertEqual(status, 200)
        self.assertIn('sandbox="allow-scripts', body)
        self.assertNotIn("allow-same-origin", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

        base = exhibit["url"].split("/e/")[0]
        status, headers, body = _http(f"{base}/raw/{exhibit['exhibit_id']}/1")
        self.assertEqual(status, 200)
        csp = headers["Content-Security-Policy"]
        self.assertTrue(csp.startswith("sandbox allow-scripts"))
        self.assertIn("connect-src 'none'", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("window.exhibit", body)
        self.assertLess(body.index("window.exhibit"), body.index("<p>Hello</p>"))

    def test_show_accepts_a_saved_html_file(self):
        page = Path(self.tmp.name, "deck.html")
        page.write_text("<!doctype html><html><body>From a file</body></html>", encoding="utf-8")
        result = self.show(html=None, html_file=str(page))
        saved = Path(self.tmp.name, "exhibits", result["exhibit_id"], "v1.html").read_text(encoding="utf-8")
        self.assertIn("From a file", saved)
        both = self.show(html="<p>inline wins</p>", html_file=str(page))
        self.assertIn("inline wins", Path(self.tmp.name, "exhibits", both["exhibit_id"], "v1.html").read_text(encoding="utf-8"))

    def test_html_file_errors_say_what_to_do(self):
        def code(**extra):
            return self.call(action="show", title="t", **extra)

        missing = code()
        self.assertEqual(missing["error_code"], "missing_html")
        self.assertIn("html_file", missing["error"])  # tells the agent the other route
        self.assertEqual(code(html_file="deck.html")["error_code"], "invalid_input")  # not a full path
        self.assertEqual(code(html_file=str(Path(self.tmp.name, "deck.txt")))["error_code"], "invalid_input")
        not_there = code(html_file=str(Path(self.tmp.name, "nope.html")))
        self.assertEqual(not_there["error_code"], "file_not_found")
        self.assertIn("write_file", not_there["error"])

    def test_markdown_export_of_a_document(self):
        doc = self.show(title="Q3 report", html=(LEGACY_PRESETS / "document.html").read_text(encoding="utf-8"))
        name, md, files = MOD._export_markdown(doc["exhibit_id"], None)
        self.assertEqual((name, files), ("Q3 report.md", {}))
        self.assertIn("# Support response times, Q3 2026", md)
        self.assertIn("## 1. Background", md)  # sections numbered like on the page
        self.assertIn("> [!note] Summary\n> - Median first response", md)  # Obsidian-style callouts
        self.assertIn("> [!warning] Risk", md)
        self.assertIn("| Channel | Tickets | Weekday | Weekend | Satisfaction |\n| --- | ---: |", md)
        self.assertIn("| **All channels** | **14,751** |", md)  # totals row
        self.assertIn("**Table 1.** Median hours", md)
        self.assertIn("**Figure 1.** Median hours", md)
        self.assertIn("![Median first response in hours, by month, 2025 and 2026](data:image/svg+xml;base64,", md)
        self.assertNotIn("Contents", md)  # the contents list is built by a script on the page
        # The embedded chart is a standalone SVG with the page's chart colors filled in.
        import base64
        svg = base64.b64decode(re.search(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", md).group(1)).decode()
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', svg)
        self.assertIn('viewBox="0 0 640 230"', svg)  # attribute case kept
        self.assertIn(".chart .bar { fill: #2b59c3; }", svg)
        # The .zip has the same text with the chart as a file.
        zip_name, data = MOD._export_markdown_zip(doc["exhibit_id"], None)
        import io
        import zipfile
        archive = zipfile.ZipFile(io.BytesIO(data))
        self.assertEqual(zip_name, "Q3 report.zip")
        self.assertEqual(sorted(archive.namelist()), ["Q3 report.md", "images/figure-1.svg"])
        self.assertIn("](images/figure-1.svg)", archive.read("Q3 report.md").decode())
        # Served as downloads, and offered in the Export menu for documents only.
        base = doc["url"].split("/e/")[0]
        status, headers, body = _http(f"{base}/api/{doc['exhibit_id']}/export?format=md")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/markdown; charset=utf-8"))
        self.assertIn("filename*=UTF-8''Q3%20report.md", headers["Content-Disposition"])
        with _NO_PROXY.open(urllib.request.Request(f"{base}/api/{doc['exhibit_id']}/export?format=md-zip"), timeout=10) as r:
            self.assertEqual(r.headers["Content-Type"], "application/zip")
        self.assertIn('label: "Markdown with images (.zip)"', _http(doc["url"])[2])
        self.assertIn("if (true) formats.push(\n    { label: \"Markdown (.md)\"", _http(doc["url"])[2])
        self.assertIn("if (false) formats.push(\n    { label: \"Markdown (.md)\"", _http(self.show(title="Plain")["url"])[2])

    def test_markdown_handles_memo_notes_and_brief_parts(self):
        page = """<!doctype html><html><head><meta name="exhibit-preset" content="document@2"></head><body>
<article class="sheet"><header class="top"><p class="eyebrow">Brief</p><h1>Launch</h1>
<ul class="meta"><li><b>For</b> Steering</li><li><b>Date</b> Nov</li></ul><span class="pill at-risk">At risk</span></header>
<section class="stats"><div class="stat"><div class="v">78%</div><div class="k">Done</div><div class="d up">+12 pts</div></div>
<div class="stat"><div class="v">3</div><div class="k">Blockers</div></div></section>
<dl class="memo-head"><dt>To</dt><dd>All staff</dd><dt>Subject</dt><dd>Rota</dd></dl>
<ul class="people"><li class="person">Ana</li><li class="person absent">Ben</li></ul>
<ul><li>Spent 40%<ul><li>Nested with <code>a|b</code> and a <a href="https://example.com">link</a></li></ul></li></ul>
<p class="decision">Keep it.</p>
<table class="actions"><tbody><tr data-id="a1"><td><input type="checkbox"></td><td>Publish</td><td>Ana</td><td>10 Nov</td></tr>
<tr data-id="a2"><td><input type="checkbox"></td><td>Book</td><td>Ben</td><td>12 Nov</td></tr></tbody></table>
<p>Costs $5 * 2 [not a link] and 50_000.</p></article></body></html>"""
        doc = self.show(title="Notes", html=page)
        MOD._exhibit_dir(doc["exhibit_id"]).joinpath("data.json").write_text('{"done": ["a1"]}', encoding="utf-8")
        md = MOD._export_markdown(doc["exhibit_id"], None)[1]
        for expected in ("*Brief*\n\n# Launch", "**For** Steering · **Date** Nov", "**At risk**",
                         "- **78%** Done (+12 pts)\n- **3** Blockers", "**To:** All staff  \n**Subject:** Rota",
                         "Ana · Ben (absent)", "- Spent 40%\n    - Nested with `a|b` and a [link](https://example.com)",
                         "**Decision:** Keep it.", "- [x] Publish (Ana, 10 Nov)\n- [ ] Book (Ben, 12 Nov)",
                         r"Costs $5 \* 2 \[not a link\] and 50\_000."):
            self.assertIn(expected, md)

    def test_results_include_the_reference(self):
        exhibit = self.show(title="Benchmark scores by app")
        code = exhibit["exhibit_id"].rsplit("-", 1)[-1]
        self.assertEqual(exhibit["reference"], f"@exhibit(Benchmark scores by app #{code})")
        self.assertEqual(self.call(action="list")["exhibits"][0]["reference"], exhibit["reference"])
        self.assertEqual(self.call(action="read", exhibit_id=exhibit["exhibit_id"])["reference"], exhibit["reference"])

    def test_exhibit_id_accepts_codes_and_references(self):
        exhibit = self.show(title="Benchmark scores by app")
        full = exhibit["exhibit_id"]
        code = full.rsplit("-", 1)[-1]
        MOD._rename_exhibit(full, "Renamed since")
        for given in (full, code, "#" + code, f"@exhibit(Benchmark scores by app #{code})",
                      f"@exhibit(Old name #{code}, version 1)"):
            result = self.call(action="read", exhibit_id=given)
            self.assertTrue(result["success"], (given, result))
            self.assertEqual((result["exhibit_id"], result["title"]), (full, "Renamed since"))
        edited = self.show(exhibit_id="#" + code, title=None, html="<p>v2</p>")
        self.assertEqual((edited["exhibit_id"], edited["version"]), (full, 2))
        self.assertEqual(self.call(action="read", exhibit_id="#000000")["error_code"], "invalid_exhibit_id")

    def test_versions_are_cached_and_pages_are_not(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        _, headers, _ = _http(f"{base}/raw/{exhibit['exhibit_id']}/1")
        self.assertEqual(headers["Cache-Control"], "private, max-age=31536000, immutable")  # a version never changes
        for page in (exhibit["url"], base + "/"):
            self.assertEqual(_http(page)[1]["Cache-Control"], "no-store")  # pages show live state

    def test_thumbnails_load_a_calm_copy(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        gallery = _http(base + "/")[2]
        # The live page is the fallback when no picture can be made (0.4.3), and pictures draw the calm copy too.
        self.assertIn(f'data-live="/{base.split("/")[-1]}/raw/{exhibit["exhibit_id"]}/1?thumb=1&amp;b={MOD._page_version()}"', gallery)
        self.assertIn("animation:none!important", _http(f"{base}/raw/{exhibit['exhibit_id']}/1?snap=1")[2])
        calm = _http(f"{base}/raw/{exhibit['exhibit_id']}/1?thumb=1")[2]
        self.assertIn('Object.defineProperty(window, "Chart"', calm)
        self.assertIn("animation:none!important", calm)
        full = _http(f"{base}/raw/{exhibit['exhibit_id']}/1")[2]
        self.assertNotIn('Object.defineProperty(window, "Chart"', full)  # the exhibit itself keeps animations
        self.assertIn("window.exhibit", full)
        self.assertIn('channel: "exhibit-quote"', full)  # selections can be quoted in the viewer
        self.assertNotIn('channel: "exhibit-quote"', calm)  # but not in thumbnails

    def test_chart_kit_is_added_only_to_pages_that_use_it(self):
        html = '<html><head></head><body><div id="c"></div><script>exhibit.chart("#c", {type: "line"})</script></body></html>'
        charted = self.show(title="Charted", html=html)
        plain = self.show(title="Plain")
        raw = lambda r, extra="": _http(r["url"].replace("/e/", "/raw/") + "/1" + extra)[2]
        page = raw(charted)
        self.assertIn("host.chart = ", page)
        self.assertIn(MOD._ECHARTS_URL, page)  # pinned ECharts, loaded from an allowed CDN
        self.assertTrue(MOD._ECHARTS_URL.startswith("https://cdn.jsdelivr.net/"))
        self.assertLess(page.index("window.exhibit = {"), page.index("host.chart = "))  # after the bridge
        self.assertNotIn("host.chart = ", raw(plain))
        # Thumbnails draw it calmly; exports bring it along.
        thumb = raw(charted, "?thumb=1")
        self.assertIn("host.chart = ", thumb)
        self.assertLess(thumb.index("window.__exhibitCalm = true"), thumb.index("host.chart = "))
        self.assertIn("host.chart = ", MOD._export_html(charted["exhibit_id"], None)[1])
        # Interactions are on by default: series focus, pie slice details, zoom for long series,
        # vector (SVG) drawing for the PDF, and the raw-options escape hatch.
        kit = MOD._CHART_KIT_SCRIPT
        for setting in ('focus: "series"', 'trigger: "item"', "p.percent", "dataZoom", 'renderer: "svg"',
                        "aria: { enabled: true }", "spec.options", "prefers-color-scheme"):
            self.assertIn(setting, kit)
        # Two blocks: the shared library loader, then the kit; neither may close its own tag early.
        self.assertTrue(kit.startswith(MOD._LIB_LOADER_SCRIPT))
        for block in (MOD._LIB_LOADER_SCRIPT, kit[len(MOD._LIB_LOADER_SCRIPT):]):
            self.assertNotIn("</script", block[len("<script>"):-len("</script>")])
        # Every chart's data can be edited, whatever its size (2026-11-10: the 100-value limit and table: false
        # went away), and only from the viewer's Edit data panel: the page has no editor of its own. The kit
        # reports its charts to the viewer and applies the edits, resets and PNG requests it sends back.
        self.assertNotIn("EDIT_LIMIT", kit)
        self.assertNotIn("spec.table", kit.replace("(spec.table is ignored)", ""))
        self.assertNotIn("exhibit-chart-data", kit)
        for setting in ("try { toTable(spec); editable = true; }", '"chart-data:"', "host.set(entry.key, { ...entry.table, base: entry.base })",
                        "host.remove(entry.key)", 'channel: "exhibit-charts"', '"exhibit-chart-edit"', '"exhibit-chart-reset"',
                        "notify(entry.spec.onChange, plainData(entry.table))",
                        "const inViewer = parent !== window && !window.__exhibitCalm;"):
            self.assertIn(setting, kit)

    def test_calling_the_chart_kit_again_on_an_element_replaces_its_chart(self):
        # Found 2026-11-10: a page that redrew its chart on every slider move went blank, with an
        # extra edit table each time. A repeat call now replaces the chart, drops slower earlier
        # calls, keeps an element's saved-data key, and edits come back only on the data they were made on.
        kit = MOD._CHART_KIT_SCRIPT
        for setting in ("live.set(el, ticket)", "if (!current()) return null;", "c.inst.dispose()",
                        "c.observer.disconnect()", "echarts.getInstanceByDom(el)", "numbers.set(el, ++chartCount)",
                        "edits.base === base"):
            self.assertIn(setting, kit)

    def test_chart_kit_runs_on_change_at_load_and_takes_colors_by_name(self):
        # Round 3: stat tiles filled only in onChange stayed empty ("—") until an edit, and
        # colors given by series name drew a black, dots-only line chart.
        kit = MOD._CHART_KIT_SCRIPT
        for setting in ("if (!nested) notify(spec.onChange, data());", "const nested = changing > 0;",
                        "base.color = colorsFor(spec, t, series.map((s) => s.name));",
                        "base.color = colorsFor(spec, t, data.map((d) => d.name));", "valid(c[n]) ? c[n]"):
            self.assertIn(setting, kit)
        self.assertNotIn("color: spec.colors ||", kit)

    def test_show_notes_a_table_of_its_own_next_to_the_chart_kit(self):
        chart = '<div id="c"></div><script>exhibit.chart("#c", {type: "line", x: [1], series: {A: [1]}%s})</script>'
        self.assertIn("Edit data button", self.show(title="T1", html=chart % "" + "<table><tr><td>1</td></tr></table>").get("note", ""))
        self.assertNotIn("note", self.show(title="T2", html=chart % ", table: false"))  # no longer turns the editor off
        self.assertNotIn("note", self.show(title="T3", html=chart % ", editable: false"))
        self.assertNotIn("note", self.show(title="T4", html="<table><tr><td>1</td></tr></table>"))  # no chart: fine
        self.assertIn("Fix it now, before you reply", MOD._OWN_TABLE_NOTE)  # round 4: later fixes never came

    def test_tool_description_keeps_what_the_rail_relies_on(self):
        # Shortened 2026-11-10; delete, references and gallery live in the parameter descriptions.
        text = MOD.ExhibitTool().card.description
        for phrase in ('skill_name "exhibit"', "call preset", "[USER_CHOSE_CHAT]", "html_file",
                       "send_file_to_user", "window.exhibit", "Skip it for short answers"):
            self.assertIn(phrase, text)
        self.assertLess(len(text.split()), 230)
        params = MOD.ExhibitTool().card.input_params["properties"]
        self.assertIn("the user confirms in a dialog", params["action"]["description"])
        self.assertIn("@exhibit(...)", params["exhibit_id"]["description"])
        self.assertIn("one dialog", params["exhibit_ids"]["description"])

    def test_old_charts_exhibits_are_still_drawn_from_their_data_block(self):
        # Charts & Graphs pages (0.3.0 to 0.4.0): the plugin draws the charts from the page's JSON block. No
        # new ones are made since 0.4.1, but exhibits made then still open and edit as before.
        page = (LEGACY_PRESETS / "charts.html").read_text(encoding="utf-8")
        shown = self.show(title="Sales charts", html=page)
        self.assertEqual(MOD._exhibit_kind(MOD._load_meta(shown["exhibit_id"])), "charts")
        raw = _http(shown["url"].replace("/e/", "/raw/") + "/1")[2]
        self.assertIn("host.chart = ", raw)  # the kit, though the page never calls exhibit.chart(
        self.assertIn('document.getElementById("exhibit-charts")', raw)
        self.assertLess(raw.index("host.chart = "), raw.index('document.getElementById("exhibit-charts")'))
        viewer = _http(shown["url"])[2]
        self.assertIn('class="kind kind-charts"', viewer)
        self.assertIn('label: "PDF (.pdf)"', viewer)
        for setting in ('case "growth":', 'onChange: (data) => { latest[spec.id] = data; refresh(spec.id); }', '"exhibit-stats"'):
            self.assertIn(setting, MOD._CHARTS_SCRIPT)
        # Its next version can be any page.
        self.assertTrue(self.show(exhibit_id=shown["exhibit_id"], html="<p>plain</p>")["success"])

    def test_viewer_has_the_edit_data_button_and_png_export(self):
        # Edit data lives in the viewer's top bar for every exhibit (shown once the page reports charts).
        viewer = _http(self.show(title="Any")["url"])[2]
        self.assertIn('id="data-btn"', viewer)
        self.assertIn('id="data-panel"', viewer)
        self.assertIn("window.exhibitDataCharts", viewer)
        # PNG is a picture of the whole page, for every exhibit (not of one chart): the page draws itself.
        self.assertIn('{ label: "PNG image (.png)", run: exportPng }', viewer)
        raw = _http(self.show(title="Png")["url"].replace("/e/", "/raw/") + "/1")[2]
        self.assertIn('m.channel !== "exhibit-snapshot"', raw)
        self.assertIn(MOD._HTML_TO_IMAGE_URL, raw)
        self.assertTrue(MOD._HTML_TO_IMAGE_URL.startswith("https://cdn.jsdelivr.net/"))
        self.assertNotIn("exhibit-snapshot", MOD._inject_bridge("<p>x</p>", thumbnail=True))
        # Edit data: values only. Labels and series names are text; a row the user adds gets a name field.
        self.assertIn('else first.appendChild(make("span", "dp-label", row.label));', viewer)
        self.assertIn('wrap.append(dot, make("span", "", name));', viewer)
        # Rows move by dragging a grip or with the arrow keys on it; the chart follows the new order.
        for setting in ('const moveRow = (from, to, focusGrip) => {', 'grip.addEventListener("keydown"', 'tr.addEventListener("drop"'):
            self.assertIn(setting, viewer)
        self.assertIn('"exhibit-chart-edit"', viewer)
        self.assertIn('"exhibit-chart-reset"', viewer)

    def test_item_rail_on_freeform_pages_with_kit_charts_or_diagrams(self):
        # 0.4.1: freeform pages with kit charts or diagrams get a column of tools beside each one, outside
        # the page, and no Edit data in the top bar.
        charted = self.show(title="Rail", html='<h2>Sales</h2><div id="sales"></div><script>exhibit.chart("#sales", '
                            '{type:"bar", x:["a"], series:{S:[1]}})</script>')
        viewer = _http(charted["url"])[2]
        self.assertIn("const dataInBar = false;", viewer)
        self.assertIn("const toggleChartData = (key) =>", viewer)
        for label in ('"PNG image (.png)", run: () => exportPng(it)', '"PDF (.pdf)", run: () => exportItem(it, "pdf"',
                      '"HTML file (.html)", run: () => exportItem(it, "html"'):
            self.assertIn(label, viewer)
        # The buttons are drawn in the page, in a closed shadow root, and scroll with it.
        raw = _http(charted["url"].replace("/e/", "/raw/") + "/1")[2]
        self.assertIn("window.__exhibitItems = () =>", raw)
        self.assertIn('host.attachShadow({ mode: "closed" })', raw)
        self.assertIn('channel: "exhibit-item-action"', raw)
        self.assertNotIn("__ICONS__", raw)
        # Diagrams count too; pages without either, and presets, keep the top bar as it was.
        drawn = self.show(title="Flow", html='<pre class="exhibit-diagram">flowchart LR\n  A --> B</pre>')
        self.assertIn("const dataInBar = false;", _http(drawn["url"])[2])
        plain = _http(self.show(title="Plain")["url"])
        self.assertIn("const dataInBar = true;", plain[2])
        self.assertNotIn("window.__exhibitItems = () =>", _http(self.show(title="Plain2")["url"].replace("/e/", "/raw/") + "/1")[2])
        self.assertNotIn("window.__exhibitItems = () =>", MOD._inject_bridge('<div></div><script>exhibit.chart("#x",{})</script>', thumbnail=True))
        # Callouts, panels and code blocks get a Copy button; the viewer copies the text the page sends.
        for html in ('<aside class="ex-callout ex-warn"><p>x</p></aside>', "<div class='ex-panel'><h4>x</h4></div>", "<pre><code>x</code></pre>"):
            self.assertTrue(MOD._has_items(html), html)
        self.assertFalse(MOD._has_items('<p class="ex-tag">x</p><div class="ex-callouts">x</div>'))
        copied = self.show(title="Copy", html='<aside class="ex-callout"><p>Key finding.</p></aside>')
        self.assertIn('ask("copy", c.it, b)', _http(copied["url"].replace("/e/", "/raw/") + "/1")[2])
        self.assertIn('if (m.action === "copy")', _http(copied["url"])[2])
        # One item as HTML (or PDF): the page with everything else hidden, named after the item.
        name, page = MOD._export_html(charted["exhibit_id"], None, "chart:sales", "Sales")
        self.assertEqual(name, "Rail - Sales.html")
        self.assertIn('const wanted = "chart:sales";', page)
        self.assertIn("window.__exhibitItems = () =>", page)
        with self.assertRaises(MOD._ToolFailure):
            MOD._export_html(charted["exhibit_id"], None, "<script>", None)
        base = charted["url"].replace("/e/", "/api/")
        self.assertEqual(_http(base + "/export?format=md&item=chart:sales")[0], 400)
        status, headers, _ = _http(base + "/export?format=html&item=chart:sales&iname=Sales")
        self.assertEqual(status, 200)
        self.assertIn("Rail - Sales.html", headers.get("Content-Disposition", ""))

    def test_new_exhibit_page_says_to_ask_in_a_chat(self):
        # New exhibit opens a page with a box to ask WorkSwarm, not connected (a plugin can't start a chat). 0.4.3:
        # the formats to start from were taken off (the chat's format question picks one).
        shown = self.show(title="Any")
        base = shown["url"].split("/e/")[0] + "/"
        viewer = _http(shown["url"])[2]
        self.assertIn(f'href="{base.split("127.0.0.1:")[1].split("/", 1)[1]}new"'.replace('href="', 'href="/'), viewer)
        status, _, page = _http(base + "new")
        self.assertEqual(status, 200)
        self.assertIn('class="new-btn on"', page)
        self.assertNotIn("Start from a format", page)
        self.assertNotIn("format-card", page)
        self.assertIn('id="ask-text"', page)
        # 0.4.3: a large notice says to ask in a WorkSwarm chat, and the box is disabled and barred.
        self.assertIn("To make a new exhibit, ask for it in a WorkSwarm chat.", page)
        self.assertIn('class="unavailable" aria-disabled="true"', page)
        self.assertIn('<textarea id="ask-text" rows="3" disabled', page)
        self.assertIn('id="ask-start" type="button" disabled', page)
        # The more-actions menu has an icon beside each item.
        self.assertIn('{ label: "Rename", icon: config.menuIcons.rename,', _http(base)[2])
        self.assertEqual(_http(base + "preset/slides")[0], 404)  # no sample pages since 0.4.1

    def test_edit_data_panel_resizes_and_has_no_edited_dot(self):
        viewer = _http(self.show(title="Any")["url"])[2]
        self.assertIn('id="dp-resize" role="separator"', viewer)
        self.assertIn('const PANEL_WIDTH_KEY = "exhibit-data-panel-width";', viewer)
        self.assertIn("Math.max(320, Math.min(w, room - 320))", viewer)
        self.assertNotIn("data-dot", viewer)

    def test_a_made_up_id_says_to_leave_it_out_for_a_new_exhibit(self):
        result = self.call(action="show", exhibit_id="bakeoff-sales-echarts", title="Sales", html="<p>x</p>")
        self.assertFalse(result.get("success"))
        self.assertIn("leave exhibit_id out", json.dumps(result))

    def test_skill_makes_exhibits_interactive_and_uses_the_chart_kit(self):
        skill = (TOOL_FILE.parents[1] / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        # JWMemory capstone (2026-11-12): "Interactive by default" and "a table of contents" gave boxed prose,
        # section menus and collapsibles; the form now follows what each section has to show.
        self.assertIn("whether or not the user asked. See \"Choosing the form\" below.", skill)
        self.assertIn("#### Choosing the form", skill)
        self.assertIn("plan each section in one line", skill)
        self.assertIn("A mechanism gets a widget only when the reader has an input to change", skill)
        self.assertIn("Never a read-only table of numbers:** `show` fails on one", skill)
        self.assertIn("**No emojis** in headings", skill)
        self.assertIn("`page_rules`: nothing was saved", skill)
        for gone in ("Interactive by default", "table of contents", "--card", "Make it interactive"):
            self.assertNotIn(gone, skill)
        self.assertIn("exhibit.chart(", skill)
        self.assertNotIn("100 values", skill)  # every chart has the Edit data table
        self.assertIn("every chart's data can be edited from the **Edit data** button beside it", skill)
        # 0.4.1: no presets; the pick sets the view, and pages are written in sections.
        self.assertNotIn("Charts & Graphs", skill)
        self.assertIn("one idea per section", skill)
        self.assertNotIn("chart.js@", skill)  # the kit replaced the hand-written Chart.js advice
        # Phase 4: the agent hand-wrote ECharts, so the skill says not to, and names onChange for linked parts.
        self.assertIn("Don't load Chart.js, ECharts or any other chart library for these", skill)
        self.assertNotIn("ECharts itself is fine", skill)
        self.assertIn("onChange(data)", skill)
        # Round 2: pages that saved the chart's data themselves broke Reset, and copies of the data went stale.
        self.assertIn("never a saved copy, and don't save the chart's data with `exhibit.set`", skill)
        self.assertIn("call `exhibit.chart` again on the same element", skill)
        # Round 3: read-only copies of chart data, and `table: false` used to hide the editor.
        self.assertIn("A table goes in only when the user asks for one, with editable cells", skill)
        self.assertNotIn("`table: false` hides the table", skill)
        self.assertIn("It runs once when the chart first draws", skill)
        # Skill trim (2026-11-10): preset before gathering data, scripted counts, which chart for what.
        self.assertIn("before you plan the page, gather data or read files for it", skill)
        self.assertIn("count them with a script, not by reading", skill)
        # 0.4.0: the chooser asks the reader's question and covers the kit's 17 types.
        self.assertIn("| How did it change over time? | `line`", skill)
        for kind in ("`dot`", "`histogram`", "`boxplot`", "`heatmap`", "`calendar`", "`waterfall`", "`treemap`",
                     "`sunburst`", "`funnel`", "`sankey`", "`radar`"):
            self.assertIn(kind, skill)
        self.assertIn("a page of only bar charts usually means", skill)
        self.assertNotIn("Updates from elsewhere", skill)
        # 245 before the trim; +30 for diagrams and their steps; +18 for page parts; +5 for drawn pictures,
        # schedules and varied examples (0.4.0)
        self.assertLess(len(skill.splitlines()), 266)
        # E runs (2026-11-12): no run drew a picture or a Gantt chart; the forms list now names both.
        self.assertIn("**A plan or a history over time**", skill)
        self.assertIn("**A thing with a shape, a place or a scale**", skill)
        self.assertIn("*\"Explain the water cycle\"*", skill)
        self.assertIn("#### Page parts: `ex-` classes", skill)
        self.assertIn("which always win. Build your own element only when no part fits.", skill)
        self.assertIn("--accent:#ff8821; --accent-ink:#b85500;", skill)  # WorkSwarm's orange
        # Capstone run of 2026-11-12: every table became one total or one column, and one table became two charts.
        self.assertIn("Chart every column your source has: a breakdown by category is a stacked or grouped bar", skill)
        self.assertIn("never from the original count or positions", skill)

    def test_freeform_points_to_the_chart_kit_and_show_notes_own_chart_libraries(self):
        freeform = self.call(action="preset", name="freeform")["next"]
        self.assertIn("exhibit.chart(element, spec)", freeform)
        self.assertIn("pass it the original data and use onChange", freeform)
        own = ('<html><head><script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"></script>'
               "</head><body><div id=c></div></body></html>")
        noted = self.show(title="Own chart", html=own)
        self.assertIn("exhibit.chart(element, spec)", noted.get("note", ""))
        kit = '<div id="c"></div><script>exhibit.chart("#c", {type: "line", x: [1], series: {A: [1]}})</script>'
        self.assertNotIn("note", self.show(title="Kit chart", html=kit))
        self.assertNotIn("note", self.show(title="No chart"))
        # Round 5: a line chart drawn with d3 had no Edit data; d3 counts, and the note asks for the fix now.
        d3 = self.show(title="D3 chart", html='<html><head><script src="https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js"></script></head><body></body></html>')
        self.assertIn("fix it now, before you reply", d3.get("note", ""))
        other = '<html><head><script src="https://cdn.jsdelivr.net/npm/dayjs@1.11.13/dayjs.min.js"></script></head><body></body></html>'
        self.assertNotIn("note", self.show(title="Dates", html=other))

    def test_viewer_offers_copy_reference_and_quote(self):
        exhibit = self.show()
        page = _http(exhibit["url"])[2]
        self.assertIn('id="copy-ref"', page)
        self.assertIn('id="quote-btn"', page)
        self.assertIn(f'/raw/{exhibit["exhibit_id"]}/1?b={MOD._page_version()}"', page)  # a plugin update refetches pages
        self.assertIn('id="delete-exhibit"', page)  # delete is its own button in the bar
        self.assertNotIn('label: "Copy reference"', page)  # the bar's actions aren't repeated in the menu
        self.assertNotIn('label: "Delete"', page)
        self.assertIn('label: "Copy reference"', _http(exhibit["url"].split("/e/")[0] + "/")[2])

    def test_export_html_is_a_standalone_file_with_saved_data(self):
        exhibit = self.show(title='Budget: "Q1" / 2026', html="<html><head></head><body><p>v1</p></body></html>")
        exhibit_id = exhibit["exhibit_id"]
        self.show(exhibit_id=exhibit_id, title=None, html="<html><head></head><body><p>v2</p></body></html>")
        MOD._apply_data_op(exhibit_id, {"op": "set", "key": "note", "value": "</script><b>x</b>"})
        base = exhibit["url"].split("/e/")[0]
        status, headers, page = _http(f"{base}/api/{exhibit_id}/export")
        self.assertEqual(status, 200)
        self.assertIn("attachment;", headers["Content-Disposition"])
        self.assertIn("filename*=UTF-8''Budget%20Q1%202026.html", headers["Content-Disposition"])
        self.assertIn("<p>v2</p>", page)  # the latest version by default
        self.assertIn("window.exhibit", page)
        self.assertIn("\u003c/script>", page)  # saved data can't close the script early
        self.assertNotIn("</script><b>", page)
        self.assertNotIn("parent.postMessage", page)  # no viewer to talk to in a downloaded file
        self.assertIn("<p>v1</p>", _http(f"{base}/api/{exhibit_id}/export?v=1")[2])
        refused = _http(f"{base}/api/{exhibit_id}/export", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(refused[0], 403)
        viewer = _http(exhibit["url"])[2]
        self.assertIn('id="export"', viewer)
        self.assertIn('label: "HTML file (.html)"', viewer)
        self.assertIn("if (false) formats.push", viewer)  # no PDF for an exhibit made without a preset
        # The page prints itself when the viewer asks.
        raw = _http(exhibit["url"].replace("/e/", "/raw/") + "/1")[2]
        self.assertIn('m.channel === "exhibit-print"', raw)

    def test_freeform_views_switch_layout_and_export(self):
        # 0.4.1: a freeform exhibit can be viewed as its page, as slides or as document pages. The view sets
        # what Export offers: a PDF of those slides or pages in the Slides and Document views.
        shown = self.show(title="Plain")
        page = _http(shown["url"])[2]
        self.assertIn('<nav class="views" aria-label="View">', page)
        self.assertIn('<a href="?view=slides" data-view="slides">Slides</a>', page)
        self.assertIn('let currentView = "page"', page)
        self.assertIn("const switchView = (next) =>", page)  # switched in place, behind a loading cover
        self.assertIn('id="frame-loading"', page)
        slides = _http(shown["url"] + "?view=slides")[2]
        self.assertIn('let currentView = "slides"', slides)
        self.assertIn('const moldView = currentView === "page" ? "" : currentView;', slides)
        self.assertIn('id="pager"', slides)
        self.assertIn("&view=slides", slides)
        raw = _http(shown["url"].replace("/e/", "/raw/") + "/1?view=slides")[2]
        self.assertIn("window.__exhibitMoldView = true", raw)
        self.assertIn('addEventListener("exhibit-slides-ready"', raw)
        raw = _http(shown["url"].replace("/e/", "/raw/") + "/1?view=document")[2]
        self.assertIn("exhibit-mold-sheet", raw)
        self.assertIn("exhibit-page-stage", raw)
        self.assertNotIn("__exhibitMoldBlocks", _http(shown["url"].replace("/e/", "/raw/") + "/1")[2])
        # Presets keep their single view.
        deck = self.show(title="Deck", html=(LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8"))
        self.assertNotIn('class="views"', _http(deck["url"] + "?view=document")[2])
        self.assertEqual(set(MOD._MOLDS), {"slides", "document"})
        with self.assertRaises(MOD._ToolFailure):
            MOD._export_pdf(shown["exhibit_id"], None, mold="poster")

    def test_slides_mold_shrinks_slides_with_a_transform_not_zoom(self):
        # Under CSS zoom, ECharts read the mouse at zoom times its real position and hovered the wrong bar
        # (0.4.2); a transform is mapped back by the browser.
        script = MOD._MOLD_SLIDES_SCRIPT
        self.assertNotIn("style.zoom", script)
        self.assertIn('body.style.transform = "scale(" + k + ")"', script)

    def test_views_lay_diagrams_out_for_their_box(self):
        # 0.4.2: a diagram drawn for the page was squeezed onto slides (a tall flowchart at 7 px labels on a
        # "(continued)" slide). The Slides and Document views turn it to the direction that fits and size it
        # to the room left, through the diagram kit; Mermaid measures inside the diagram, since the Slides
        # view hides the rest of <body> (redrawn diagrams came out empty).
        kit = MOD._DIAGRAM_KIT_SCRIPT
        self.assertIn("window.__exhibitDiagramLayout = {", kit)
        self.assertIn("mermaid.render(id, source, scratch)", kit)
        for mold in ("slides", "document"):
            self.assertIn("layout.orient(", MOD._MOLDS[mold])
            self.assertIn("layout.fit(", MOD._MOLDS[mold])

    def test_document_pages_fit_blocks_too_big_for_a_page(self):
        # 0.4.2: in the Document view, a card taller than a page ran through the page gap, an inline <svg>
        # (no offsetTop) was never moved off a page break, and wide or tall blocks ran past the margins.
        # Blocks are measured by their box on screen, cards break between their children, and blocks
        # too wide or tall are shrunk to fit (a transform on screen, zoom on paper, so a PDF's pages match).
        script = MOD._DOCUMENT_SCRIPT
        self.assertNotIn("n.offsetTop", script)
        self.assertIn("isContainer(child) || breakable(child)", script)
        self.assertIn("fitWidth(list);", script)
        self.assertIn('el.style.setProperty("zoom", String(k), "important");', script)
        self.assertIn('"translateX(" + dx + "px) scale(" + k + ")"', script)

    def test_chart_kit_draws_what_each_type_is_read_by(self):
        # 0.4.2 testing: a waterfall was bare bars (read as broken), a funnel's last label was white on the page,
        # the radar's bottom axis name was cut off, the calendar was a thin strip, the treemap showed a path bar.
        kit = MOD._CHART_KIT_SCRIPT
        self.assertIn("signed(change, total)", kit)  # a value on every waterfall bar
        self.assertIn("lineDash: [3, 3]", kit)  # connectors between steps
        self.assertIn("i === 0 && spec.start ? [i, 0, c, c, 1]", kit)  # start: true is a total bar
        self.assertIn("% of previous", kit)  # funnel drop-off
        self.assertIn('position: "right", color: t.fg', kit)  # narrow funnel stages label beside them
        self.assertIn("const calendarPlan = ", kit)
        self.assertIn('nodeClick: zooms ? "zoomToNode" : false', kit)
        self.assertIn("start: true", (Path(MOD.__file__).parents[1] / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8"))

    def test_diagram_kit_colours_every_type(self):
        # 0.4.2 testing: Mermaid turns primary, secondary and tertiary into each type's colour set, and the kit
        # set secondary and tertiary to white, so mind map branches, Venn sets and timeline periods came out
        # white or grey; neo borders faded to white. The diagrams get the chart kit's palette as tints, rules for
        # what the theme doesn't reach, and empty space around a drawing is cut off.
        kit = MOD._diagram_kit_script()
        self.assertIn(json.dumps(MOD._PALETTE), kit)
        self.assertIn(json.dumps(MOD._PALETTE), MOD._CHART_KIT_SCRIPT)
        self.assertIn('["cScale" + i]: tint(c)', kit)
        self.assertIn('["venn" + (i + 1)]: solid(c)', kit)
        self.assertIn("secondaryBorderColor: accent", kit)
        self.assertIn('const s = "g[data-look].section-" + (i - 1);', kit)  # mind map branches, timeline periods
        self.assertIn('"circle.actor-" + i', kit)  # journey actors
        self.assertIn("themeCSS: t.css", kit)
        self.assertIn("block: { padding: 24 }", kit)
        self.assertIn("tidy(el);", kit)
        # A fresh install loads libraries from the CDN until its copy is there: not an error for the check.
        self.assertIn('s.dataset.exhibitLib = "";', MOD._LIB_LOADER_SCRIPT)
        self.assertIn('t.hasAttribute("data-exhibit-lib")', MOD._CHECK_SCRIPT)

    def test_browser_runs_without_a_compatibility_layer(self):
        # 0.4.2: with __COMPAT_LAYER=DetectorsAppHealth inherited from a parent app, Edge relaunched itself,
        # --dump-dom's output was lost and every render check silently reported nothing.
        with mock.patch.dict(os.environ, {"__COMPAT_LAYER": "DetectorsAppHealth"}):
            self.assertNotIn("__COMPAT_LAYER", MOD._browser_env("msedge.exe"))
            self.assertEqual(MOD._browser_env("msedge.exe").get("EXHIBIT_HOME"), self.tmp.name)

    def test_slides_give_a_picture_room_before_its_text(self):
        # 0.4.2 testing: a mind map kept with its slide's callout was drawn at 3.8 px labels (8 px alone), and a
        # diagram left to its width grew with a shrunk slide and pushed its step controls off it. Text after (or
        # long text before) the picture moves to a "(continued)" slide when it costs the picture over 15%, and
        # the picture is always sized to its room.
        script = MOD._MOLD_SLIDES_SCRIPT
        self.assertIn("const PICTURE_GIVE = 0.15;", script)
        self.assertIn("moveOn(s, kids.slice(at + 1));", script)
        self.assertIn("moveOn(s, kids.slice(from));", script)
        self.assertIn("textAt(wrap, width, height, opts = {})", MOD._DIAGRAM_KIT_SCRIPT)

    def test_document_pages_have_one_margin_standard(self):
        # 0.4.2: side margins were 64, 80 or 113 px depending on the page's own wrapper, and pages ended a
        # paragraph early (bottoms 84-380 px). Now 1 in all round, the page's outer wrappers give way to it,
        # paragraphs split at a line (2 lines each side), and a heading's lead-in goes with its figure.
        script = MOD._DOCUMENT_SCRIPT
        self.assertIn("MT = 96, MS = 96, MB = 96", script)
        self.assertIn("const rest = split(el, (page + 1) * H - MB);", script)
        self.assertIn("leadIn(list[i - 1])", script)
        self.assertIn("unsplitAll();", script)
        style = MOD._MOLD_DOCUMENT_STYLE
        self.assertIn("orphans: 2; widows: 2;", style)
        self.assertIn("wrappers.forEach(([el]) => { el.style.cssText += \";\" + unset; });", style)

    def test_check_note_names_diagrams_too_big_for_a_view(self):
        note = MOD._check_note({"views": [{"name": "Diagram 2", "slides": 3, "document": 6.1},
                                          {"name": "Diagram 3", "slides": 7.6, "document": 14}]})
        self.assertIn("Diagram 2 is too big to read in the Slides view (3 px) and the Document view (6.1 px)", note)
        self.assertIn("Diagram 3 is too big to read in the Slides view (7.6 px), even", note)
        self.assertIsNone(MOD._check_note({"views": [{"name": "Diagram 1", "slides": 9.5, "document": 12}]}))

    @unittest.skipUnless(MOD._pdf_browser(), "needs Edge or Chrome")
    def test_slides_mold_splits_a_freeform_page_like_pandoc(self):
        # Pandoc's rules: the first <h1> and a paragraph after it are the title slide; each <h2> (the slide
        # level here) starts a slide; an <h3> stays inside its slide.
        page = ("<!doctype html><html><head><meta charset='utf-8'></head><body><h1>Trip report — Q3</h1><p>Subtitle</p>"
                "<h2>One</h2><p>First.</p><h3>Detail</h3><p>Inside one.</p><h2>Two</h2><p>Second.</p></body></html>")
        shown = self.show(title="Trip", html=page)
        name, pdf = MOD._export_pdf(shown["exhibit_id"], None, mold="slides")
        self.assertEqual(name, "Trip (slides).pdf")
        self.assertEqual(pdf.count(b"/Type /Page") - pdf.count(b"/Type /Pages"), 3)
        name, pdf = MOD._export_pdf(shown["exhibit_id"], None, mold="document")
        self.assertEqual(name, "Trip.pdf")
        self.assertTrue(pdf.startswith(b"%PDF"))

    @unittest.skipUnless(MOD._pdf_browser(), "needs Edge or Chrome")
    def test_pdf_export_prints_slides_at_slide_size(self):
        deck = self.show(title="Deck: Q3 / review", html=(LEGACY_PRESETS / "slides.html").read_text(encoding="utf-8"))
        base = deck["url"].split("/e/")[0]
        url = f"{base}/api/{deck['exhibit_id']}/export?format=pdf"
        with _NO_PROXY.open(urllib.request.Request(url), timeout=60) as r:
            self.assertEqual(r.headers["Content-Type"], "application/pdf")
            self.assertIn("filename*=UTF-8''Deck%20Q3%20review.pdf", r.headers["Content-Disposition"])
            pdf = r.read()
        self.assertTrue(pdf.startswith(b"%PDF"))
        # Eight sample slides, each one 13.333 x 7.5 in page.
        self.assertEqual(len(re.findall(rb"/Type\s*/Page[^s]", pdf)), 8)
        self.assertEqual(set(re.findall(rb"/MediaBox\s*\[([^\]]*)\]", pdf)), {b"0 0 960 540"})

    def test_pdf_export_without_a_browser_says_so(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        real = MOD._pdf_browser
        MOD._pdf_browser = lambda: None
        try:
            status, _, body = _http(f"{base}/api/{exhibit['exhibit_id']}/export?format=pdf")
        finally:
            MOD._pdf_browser = real
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error_code"], "pdf_unavailable")
        viewer = _http(exhibit["url"])[2]
        self.assertIn('frame.contentWindow.postMessage({ channel: "exhibit-print" }', viewer)  # the fallback

    def test_new_codes_are_unique(self):
        first = self.show(title="Alpha")["exhibit_id"]
        taken = first.rsplit("-", 1)[-1]
        codes = iter([taken, taken, "abcdef"])
        real = MOD.secrets.token_hex
        MOD.secrets.token_hex = lambda n: next(codes)
        try:
            second = self.show(title="Beta")["exhibit_id"]
        finally:
            MOD.secrets.token_hex = real
        self.assertEqual(second, "beta-abcdef")

    def test_records_the_chat_session_and_points_to_its_history(self):
        def session(sid, parent=None):
            return types.SimpleNamespace(get_session_id=lambda: sid, get_parent_session_id=lambda: parent)

        jw = Path(self.tmp.name, "jw")
        history = jw / "agent" / "sessions" / "web_a1" / "history.jsonl"
        history.parent.mkdir(parents=True)
        history.write_text("{}\n", encoding="utf-8")
        os.environ["JIUWENSWARM_HOME"] = str(jw)
        self.addCleanup(os.environ.pop, "JIUWENSWARM_HOME", None)

        inputs = {"action": "show", "title": "Chart", "html": "<p>1</p>"}
        exhibit_id = asyncio.run(self.tool.invoke(inputs, session=session("web_a1")))["exhibit_id"]
        # A sub-agent's call is recorded under the chat that owns it.
        edit = {"action": "show", "exhibit_id": exhibit_id, "html": "<p>2</p>"}
        asyncio.run(self.tool.invoke(edit, session=session("child_9", parent="web_b2")))
        self.show(exhibit_id=exhibit_id, html="<p>3</p>")  # no session: nothing recorded

        meta = json.loads(Path(self.tmp.name, "exhibits", exhibit_id, "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["session_id"], "web_a1")
        self.assertEqual([v.get("session_id") for v in meta["versions"]], ["web_a1", "web_b2", None])
        read = self.call(action="read", exhibit_id=exhibit_id)
        self.assertEqual(read["session_id"], "web_a1")
        self.assertEqual(read["sessions"], ["web_a1", "web_b2"])
        self.assertEqual(read["session_history"], {"web_a1": str(history)})
        self.assertEqual(self.call(action="list")["exhibits"][0]["session_id"], "web_a1")
        # Exhibits made before sessions were recorded just leave the fields out.
        self.assertNotIn("session_id", self.call(action="read", exhibit_id=self.show(title="Old")["exhibit_id"]))

    def test_old_duplicate_codes_resolve_to_the_most_recent(self):
        older = self.show(title="Older")["exhibit_id"]
        code = older.rsplit("-", 1)[-1]
        root = Path(os.environ["EXHIBIT_HOME"], "exhibits")
        newer = root / f"newer-{code}"  # made before 0.2.2, when codes could repeat
        newer.mkdir()
        meta = json.loads((root / older / "meta.json").read_text(encoding="utf-8"))
        (newer / "v1.html").write_text("<p>new</p>", encoding="utf-8")
        (newer / "meta.json").write_text(json.dumps({**meta, "id": newer.name, "title": "Newer"}), encoding="utf-8")
        os.utime(root / older / "meta.json", (1, 1))
        self.assertEqual(self.call(action="read", exhibit_id="#" + code)["exhibit_id"], newer.name)

    def test_gallery_updates_in_place_after_rename_or_delete(self):
        exhibit = self.show()
        gallery = _http(exhibit["url"].split("/e/")[0] + "/")[2]
        script = gallery.split("// More actions on each exhibit.")[1]
        self.assertIn("applyRename(id, result.title)", script)
        self.assertIn("applyDelete(id)", script)
        self.assertEqual(script.count("location.reload()"), 1)  # only when the last exhibit is deleted
        self.assertIn(f'class="card-wrap" data-id="{exhibit["exhibit_id"]}"', gallery)
        self.assertIn(f'class="file-wrap" data-id="{exhibit["exhibit_id"]}"', gallery)

    def test_api_reads_and_writes_data(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        api = f"{base}/api/{exhibit['exhibit_id']}/data"
        body = json.dumps({"op": "set", "key": "k", "value": "v"}).encode()
        status, _, _ = _http(api, "PUT", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        status, _, text = _http(api)
        self.assertEqual(json.loads(text), {"values": {"k": "v"}})

    def test_server_refuses_wrong_token_host_and_cross_site(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        port = base.split(":")[2].split("/")[0]
        api = f"{base}/api/{exhibit['exhibit_id']}/data"
        put = json.dumps({"op": "set", "key": "k", "value": 1}).encode()

        self.assertEqual(_http(f"http://127.0.0.1:{port}/wrongtoken/health")[0], 404)
        self.assertEqual(_http(f"{base}/health", headers={"Host": f"evil.example:{port}"})[0], 421)
        self.assertEqual(_http(api, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(
            _http(api, "PUT", put, {"Content-Type": "application/json", "Origin": "null"})[0], 403
        )
        self.assertEqual(_http(api, "PUT", put, {"Content-Type": "text/plain"})[0], 403)
        self.assertEqual(MOD._read_data(exhibit["exhibit_id"]), {})

    def test_stop_then_show_restarts_server(self):
        first = self.show()
        old_health = first["url"].split("/e/")[0] + "/health"
        self.assertTrue(self.call(action="stop")["stopped"])
        with self.assertRaises(OSError):
            _http(old_health)
        second = self.call(action="open", exhibit_id=first["exhibit_id"])
        self.assertTrue(second["success"], second)
        self.assertEqual(_http(second["url"])[0], 200)

    def test_column_lists_open_tabs_newest_first_with_new_button_and_search(self):
        first, second = self.show(title="First one"), self.show(title="Second one")
        status, _, body = _http(first["url"])
        self.assertEqual(status, 200)
        self.assertIn('id="new-exhibit"', body)
        self.assertIn('<input id="q" type="search"', body)
        self.assertLess(body.index(f'data-close="{second["exhibit_id"]}"'), body.index(f'data-close="{first["exhibit_id"]}"'))
        self.assertIn('class="row on"', body)  # the open exhibit is highlighted
        self.assertIn('"title": "Second one"', body)  # all exhibits embedded for search

    def test_panel_collapsed_state_is_remembered(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        put = json.dumps({"op": "panel", "collapsed": True}).encode()
        self.assertEqual(_http(base + "/api/tabs", "PUT", put, {"Content-Type": "application/json", "Origin": "null"})[0], 403)
        self.assertEqual(_http(base + "/api/tabs", "PUT", put, {"Content-Type": "application/json"})[0], 200)
        self.assertIn('<body class="collapsed">', _http(base + "/")[2])
        put = json.dumps({"op": "panel", "collapsed": False}).encode()
        _http(base + "/api/tabs", "PUT", put, {"Content-Type": "application/json"})
        self.assertIn('<body class="">', _http(base + "/")[2])
        # 0.4.1: opening an exhibit collapses the column, giving the exhibit the room.
        self.assertIn('<body class="collapsed">', _http(exhibit["url"])[2])
        self.assertNotIn("flyout", _http(exhibit["url"])[2])

    def test_titles_cannot_break_out_of_the_inline_config(self):
        exhibit = self.show(title="</script><script>alert(1)</script>")
        body = _http(exhibit["url"])[2]
        self.assertNotIn("</script><script>alert(1)", body)

    def test_viewer_bar_has_editable_title_and_version_menu(self):
        exhibit = self.show(summary="Not shown in the bar")
        body = _http(exhibit["url"])[2]
        self.assertIn('<input class="title-input" id="title" value="Test exhibit"', body)
        self.assertNotIn("Not shown in the bar", body.split("<main")[1].split("<script")[0])
        self.assertNotIn("Sandboxed", body)
        self.assertNotIn('id="ver-btn"', body)  # a single version has nothing to pick
        for n in (2, 3):
            self.show(exhibit_id=exhibit["exhibit_id"], title=None, html=f"<p>v{n}</p>")
        latest = _http(exhibit["url"])[2]
        self.assertIn("Version 3 of 3", latest)
        self.assertIn('<span class="latest">Latest</span>', latest)
        self.assertNotIn('class="ver-btn old"', latest)
        older = _http(exhibit["url"] + "?v=1")[2]
        self.assertIn("Version 1 of 3", older)
        self.assertIn('class="ver-btn old"', older)  # stands out when not on the latest

    def test_delete_api_needs_confirm_and_same_origin(self):
        keep, gone = self.show(title="Keep"), self.show(title="Gone")
        base = gone["url"].split("/e/")[0]
        url = f"{base}/api/{gone['exhibit_id']}/delete"

        def delete(body, headers=None):
            return _http(url, "PUT", json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})})

        self.assertEqual(delete({"confirm": True}, {"Origin": "null"})[0], 403)
        self.assertEqual(delete({})[0], 400)  # no confirm, nothing deleted
        self.assertEqual(delete({"confirm": "yes"})[0], 400)
        self.assertTrue(Path(self.tmp.name, "exhibits", gone["exhibit_id"]).is_dir())
        status, _, text = delete({"confirm": True})
        self.assertEqual((status, json.loads(text)["tabs"]), (200, [keep["exhibit_id"]]))
        self.assertFalse(Path(self.tmp.name, "exhibits", gone["exhibit_id"]).exists())
        self.assertEqual(delete({"confirm": True})[0], 404)

    def test_more_actions_buttons(self):
        exhibit = self.show(title="Q1 <plan>")
        base = exhibit["url"].split("/e/")[0]
        gallery = _http(base + "/")[2]
        self.assertEqual(gallery.count(f'class="more-btn" type="button" data-id="{exhibit["exhibit_id"]}"'), 2)  # card + row
        self.assertIn('data-title="Q1 &lt;plan&gt;"', gallery)  # escaped
        self.assertIn('{ label: "Rename"', gallery)
        self.assertIn('id="item-menu"', gallery)
        self.assertIn('id="modal"', gallery)
        viewer = _http(exhibit["url"])[2]
        self.assertNotIn('id="exhibit-more"', viewer)  # the exhibit bar has no ⋯ menu
        self.assertNotIn('label: "Rename"', viewer)
        # Export is an icon button like the others, with no label or arrow.
        self.assertIn('<button class="bar-icon" id="export"', viewer)
        self.assertNotIn("<span>Export</span>", viewer)

    def test_rename_api(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        url = f"{base}/api/{exhibit['exhibit_id']}/title"

        def rename(title, headers=None):
            body = json.dumps({"title": title}).encode()
            return _http(url, "PUT", body, {"Content-Type": "application/json", **(headers or {})})

        self.assertEqual(rename("Hijacked", {"Origin": "null"})[0], 403)
        self.assertEqual(rename("   ")[0], 400)
        status, _, text = rename("  Benchmark   scores by app ")
        self.assertEqual((status, json.loads(text)["title"]), (200, "Benchmark scores by app"))
        self.assertEqual(MOD._load_meta(exhibit["exhibit_id"])["title"], "Benchmark scores by app")
        self.assertEqual(len(json.loads(rename("x" * 500)[2])["title"]), MOD._MAX_TITLE_CHARS)
        self.assertEqual(len(MOD._load_meta(exhibit["exhibit_id"])["versions"]), 1)  # no new version

    def test_gallery_action_returns_the_exhibits_page(self):
        self.show(summary="Shown in the gallery")
        result = self.call(action="gallery")
        self.assertTrue(result["success"], result)
        self.assertFalse(result["opened"])  # browser disabled in tests
        status, _, body = _http(result["url"])
        self.assertEqual(status, 200)
        self.assertIn("Shown in the gallery", body)
        self.assertEqual(self.call(action="list")["gallery_url"], result["url"])

    def test_server_from_older_code_is_not_reused(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        def fake_health(build):
            class Health(BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"ok": True, "pid": os.getpid(), **({"build": build} if build else {})}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args):
                    pass

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Health)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            return httpd.server_address[1]

        old_port, same_port = fake_health(None), fake_health(MOD._BUILD)
        self.assertFalse(MOD._probe(old_port, "token"))  # no build id: an older version
        self.assertTrue(MOD._probe(same_port, "token"))

        MOD._atomic_write(Path(self.tmp.name, "server.json"),
                          json.dumps({"port": old_port, "token": "token", "pid": os.getpid()}))
        url = MOD._ensure_server()
        self.assertNotIn(f":{old_port}/", url)  # started a fresh server instead

    # Gallery, tabs and summaries ------------------------------------------
    def test_summary_is_stored_or_derived(self):
        given = self.show(summary="Scores   for 20 tests")
        self.assertEqual(MOD._load_meta(given["exhibit_id"])["summary"], "Scores for 20 tests")
        html = "<h1>Test exhibit</h1><p>Compares three apps across twenty tests</p><script>x()</script>"
        derived = self.show(html=html)
        self.assertEqual(MOD._load_meta(derived["exhibit_id"])["summary"], "Compares three apps across twenty tests")
        updated = self.show(exhibit_id=given["exhibit_id"], title=None, html="<p>v2</p>")
        self.assertEqual(MOD._load_meta(updated["exhibit_id"])["summary"], "Scores for 20 tests")  # kept

    def test_exhibits_are_sorted_by_created_date(self):
        older, newer = self.show(title="Older"), self.show(title="Newer")
        self.show(exhibit_id=older["exhibit_id"], title=None, html="<p>edited later</p>")  # updated, not created
        listed = [e["exhibit_id"] for e in self.call(action="list")["exhibits"]]
        self.assertEqual(listed, [newer["exhibit_id"], older["exhibit_id"]])

    def test_show_and_open_add_tabs_and_delete_removes_them(self):
        first, second = self.show(), self.show(title="Other exhibit")
        self.assertEqual(MOD._load_tabs(), [first["exhibit_id"], second["exhibit_id"]])
        self.call(action="open", exhibit_id=first["exhibit_id"])
        self.assertEqual(MOD._load_tabs(), [first["exhibit_id"], second["exhibit_id"]])  # no duplicates
        self.call(action="delete", exhibit_id=first["exhibit_id"], confirm=True)
        self.assertEqual(MOD._load_tabs(), [second["exhibit_id"]])

    def test_gallery_shows_cards_with_thumbnails_and_rail(self):
        exhibit = self.show(summary="A short description")
        MOD._apply_data_op(exhibit["exhibit_id"], {"op": "set", "key": "k", "value": 1})
        base = exhibit["url"].split("/e/")[0]
        status, headers, body = _http(base + "/")
        self.assertEqual(status, 200)
        self.assertIn("a short description", body)  # searchable, though not shown
        self.assertNotIn('class="desc"', body)
        self.assertNotIn("version", body.split("<main>")[1].split("<script")[0].lower())  # no version counts
        self.assertIn("Updated ", body)
        self.assertIn("<br>Created ", body)
        self.assertIn('class="card"', body)
        self.assertIn('class="file-row"', body)  # every exhibit also has a list row
        self.assertNotIn("Today<", body)  # no time-based groups
        self.assertIn('<h1 class="page-title">Exhibits Gallery</h1>', body)
        self.assertIn("<title>Exhibits Gallery</title>", body)
        self.assertNotIn("More exhibits", body)
        self.assertNotRegex(body, r'class="ico[ "]')  # no letter icons (icon-btn is a button)
        self.assertNotIn('id="expand"', body)  # collapsed column comes back via the rail only
        self.assertIn(f'data-close="{exhibit["exhibit_id"]}"', body)  # open as a tab in the rail
        # 0.4.3: thumbnails are pictures (light and dark), not live pages; a live page only if no picture can be made.
        self.assertIn('class="thumb"><picture><source media="(prefers-color-scheme: dark)"', body)
        self.assertIn(f'thumb/{exhibit["exhibit_id"]}/1?b=', body)
        self.assertIn('data-live="', body)
        self.assertNotIn("<iframe", body.split("<main>")[1].split("</main>")[0])
        self.assertIn('class="nav-row on"', body)  # Exhibits Gallery link, current page
        self.assertIn("Exhibits Gallery</a>", body)
        self.assertNotIn('id="results-section"', body)  # search filters the gallery, not a list in the column
        self.assertIn('placeholder="Search"', body)
        self.assertRegex(body, r'id="new-exhibit"[^>]*>.*?New</a>')
        self.assertNotIn("allow-same-origin", body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_local_library_copy_is_checked_and_served(self):
        base = self.show()["url"].split("/e/")[0]
        lib = MOD._LIBRARIES["html-to-image"]
        url = f"{base}/lib/{lib['file']}"
        self.assertEqual(_http(url)[0], 404)  # no copy yet: the page falls back to the CDN
        self.assertEqual(_http(f"{base}/lib/evil.js")[0], 404)
        # A file that doesn't match the fingerprint is never served.
        folder = Path(self.tmp.name) / "lib"
        folder.mkdir()
        (folder / lib["file"]).write_bytes(b"alert(1)")
        self.assertEqual(_http(url)[0], 404)
        # The fetch keeps only the pinned file: a wrong download is dropped, the right one is kept.
        payload = {"html-to-image": b"tampered", "other": b""}

        class Fake:
            def __init__(self, data): self.data = data
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n): return self.data[:n]
        real_open = MOD.urllib.request.urlopen
        good = None
        try:
            MOD.urllib.request.urlopen = lambda u, timeout: Fake(payload["html-to-image"]) if "html-to-image" in u else (_ for _ in ()).throw(OSError("offline"))
            MOD._fetch_libraries()
            self.assertEqual((folder / lib["file"]).read_bytes(), b"alert(1)")  # unchanged
            # Pretend the pinned fingerprint is that of a small file, so the test needn't download.
            good = b"window.htmlToImage = {};"
            payload["html-to-image"] = good
            saved = dict(lib)
            lib.update(sha256=MOD.hashlib.sha256(good).hexdigest(), size=len(good))
            MOD._fetch_libraries()
            self.assertEqual((folder / lib["file"]).read_bytes(), good)
            status, headers, body = _http(url)
            self.assertEqual(status, 200)
            self.assertEqual(body, good.decode())
            self.assertTrue(headers["Content-Type"].startswith("text/javascript"))
        finally:
            MOD.urllib.request.urlopen = real_open
            lib.update(saved) if good else None
            MOD._lib_cache.clear()

    def test_pages_may_load_scripts_from_the_plugin_server(self):
        exhibit = self.show(html='<div id="c"></div><script>exhibit.chart("#c", {type: "bar", data: {a: 1}})</script>')
        base = exhibit["url"].split("/e/")[0]
        port = base.split(":")[2].split("/")[0]
        status, headers, page = _http(f"{base}/raw/{exhibit['exhibit_id']}/1")
        self.assertEqual(status, 200)
        self.assertIn(f"http://127.0.0.1:{port}", headers["Content-Security-Policy"].split("script-src")[1].split(";")[0])
        self.assertIn("window.__exhibitLoad", page)
        self.assertIn(MOD._LIBRARIES["echarts"]["file"], page)
        self.assertIn(MOD._LIBRARIES["echarts"]["url"], page)  # the CDN stays as the fallback
        self.assertEqual(page.count("if (window.__exhibitLoad) return;"), 2)  # chart kit and PNG export share one loader
        # An exported file can't reach the plugin's server, so it only has the CDN to load from.
        name, exported = MOD._export_html(exhibit["exhibit_id"], None)
        self.assertNotIn("127.0.0.1", exported)

    def test_diagram_kit_only_on_pages_with_diagrams(self):
        plain = self.show()
        drawn = self.show(html='<h1>Flow</h1><pre class="exhibit-diagram" data-name="Flow">flowchart LR\n  A[Start] --> B[End<br>here]\n  %% steps: off</pre>')
        self.assertNotIn("note", drawn)
        base = drawn["url"].split("/e/")[0]
        page = _http(f"{base}/raw/{drawn['exhibit_id']}/1")[2]
        self.assertIn('LOOK = "neo", LAYOUT = "elk"', page)
        self.assertIn('window.__exhibitLoad("mermaid"', page)
        self.assertIn('"look", "layout"', page)  # a diagram's own settings can't change the look
        self.assertNotIn("exhibit-diagram-box", _http(f"{base}/raw/{plain['exhibit_id']}/1")[2])
        # The kit reads the block the way the browser will: tags dropped, <br> kept, entities decoded.
        self.assertEqual(MOD._diagram_sources('<pre class="x exhibit-diagram">A &amp; B<br/>C <b>D</b></pre>'), ["A & B<br>C D"])
        self.assertEqual(MOD._diagram_type("\n---\nconfig:\n  look: classic\n---\n%% note\nflowchart LR\nA-->B"), "flowchart")

    def test_documents_keep_diagram_controls_on_screen_and_paper_layout_for_pdf(self):
        # 2026-11-12: a Document page copies print rules onto the screen; it copied the diagram kit's too,
        # which hid every diagram's step and zoom controls in documents. Kit styles are now left for paper.
        kit = MOD._diagram_kit_script()
        self.assertIn('style.setAttribute("data-exhibit-kit", "diagram")', kit)
        self.assertIn('"@media print{" + PAPER + "}" + asPaper(PAPER)', kit)  # printing, and html.exhibit-paper
        doc = MOD._DOCUMENT_SCRIPT
        self.assertIn('owner.hasAttribute("data-exhibit-kit")) continue;', doc)
        self.assertIn("new ResizeObserver", doc)  # page breaks follow late drawing, zoom and steps
        self.assertIn('addEventListener("beforeprint", () => paper(true))', doc)
        # The PDF export lays the pages out in paper form from the start.
        exhibit = self.show(html='<pre class="exhibit-diagram">flowchart LR\n A-->B</pre>')
        captured = {}
        if MOD._pdf_browser() is None:  # before the mocked run: finding the browser may check its libraries
            self.skipTest("no Edge or Chrome")
        real_run = MOD.subprocess.run
        def fake_run(command, **kw):
            link = [c for c in command if c.startswith("file:")][0]
            source = Path(urllib.request.url2pathname(urllib.parse.urlparse(link).path))
            captured["page"] = source.read_text(encoding="utf-8")
            Path([c for c in command if c.startswith("--print-to-pdf=")][0].split("=", 1)[1]).write_bytes(b"%PDF-1.4\n%%EOF")
            return types.SimpleNamespace(returncode=0)
        MOD.subprocess.run = fake_run
        try:
            MOD._export_pdf(exhibit["exhibit_id"], None)
        finally:
            MOD.subprocess.run = real_run
        self.assertIn('document.documentElement.classList.add("exhibit-paper")', captured["page"])

    def test_diagrams_are_interactive_and_the_agent_is_told_to_step_through(self):
        kit = MOD._diagram_kit_script()
        # Hover and click focus, steps (listed and automatic), details, zoom, the page hook, print.
        for part in ('addEventListener("pointerover"', '%% step A, A->B: caption', "%% detail A: text", "%% steps: off",
                     'role.startsWith("sequence")', 'role === "timeline"', 'role === "gantt"', 'role === "journey"',
                     'role === "gitgraph"', 'role === "eventmodeling"', 'role === "mindmap"', 'role === "treeview"',
                     'role === "architecture"', 'role === "wardley"', "innermost group with both a shape and a label",
                     "▶ Play", "Next ›",
                     'aria-label", label', "Zoom in", "host.diagram = ", "redraw(text)", 'on(event, fn)',
                     "exhibit-diagram-print", "@media print", "prefers-reduced-motion", "IntersectionObserver"):
            self.assertIn(part, kit, part)
        for block in MOD.re.findall(r"<script>(.*?)</script>", kit, MOD.re.S):
            self.assertNotIn("</script", block)
        skill = (TOOL_FILE.parents[1] / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("always add a step-through", skill)
        self.assertIn("%% step A->B, B:", skill)
        self.assertIn("%% detail", skill)
        self.assertIn('exhibit.diagram("#id")', skill)
        self.assertNotIn("A diagram is a picture", skill)  # what made agents stop adding interaction
        self.assertIn("%% step lines for a step-through", MOD._FREEFORM_NEXT)
        # Explainers aren't forced into Mermaid: a visual that moves with real state is built by hand.
        self.assertIn("#### Visuals that move: build them yourself", skill)
        self.assertIn("so it moves with the real state", MOD._FREEFORM_NEXT)
        self.assertIn("`timeline` (each event)", skill)

    def test_diagram_kit_general_behaviour(self):
        kit = MOD._diagram_kit_script()
        # The agent's Mermaid is drawn as written: mistakes come back from show's render check instead
        # of being patched per diagram type.
        self.assertIn("drawIn(d, mermaid, d.renderId, d.source)", kit)
        self.assertNotIn("forMermaid", kit)
        # The source block never takes space, whatever the page's CSS gives it.
        self.assertIn("pre.exhibit-diagram{display:none!important}", kit)
        # On ordered types every step line is a caption, however it's written.
        self.assertIn("d.extras.steps.map((s) => s.caption)", kit)
        # Timelines step through each event with its period, not each period.
        self.assertIn('caption: p.label + ": " + ev.label', kit)
        # Each diagram says whether it drew, for the render check.
        self.assertIn('d.wrap.dataset.state = "failed"', kit)
        self.assertIn('d.wrap.dataset.state = "drawn"', kit)
        # Wide diagrams aren't shrunk until their text is unreadable (Kit round 3: 7.5 px timeline labels):
        # they start at a readable size and scroll sideways; Zoom out still fits the width.
        self.assertIn("const MIN_TEXT = 11;", kit)
        self.assertIn("let level = readable > fit * 1.05 ? 1 : 0;", kit)
        # Every step the user takes brings what it lights up into view (with the controls when both fit).
        self.assertIn("if (show) reveal(d, on);", kit)
        self.assertIn('ui.next = button("Next ›", "Next step", () => { stopPlay(d); showStep(d, d.step + 1, true); });', kit)
        self.assertIn("mark.scrollIntoView(", kit)

    def test_check_note_lists_what_went_wrong(self):
        self.assertIsNone(MOD._check_note({"errors": [], "diagrams": [{"state": "drawn"}], "text": "Hi"}))
        note = MOD._check_note({"errors": ["boom (line 3)"], "diagrams": [
            {"state": "drawn"}, {"state": "failed", "error": "Parse error on line 4"}, {"state": "empty"}]})
        self.assertIn("Diagram 2 couldn't be drawn. Mermaid says: Parse error on line 4", note)
        self.assertIn("Diagram 3 came out empty.", note)
        self.assertIn("Script error: boom (line 3)", note)
        small = MOD._check_note({"errors": [], "diagrams": [{"state": "drawn"}], "small": [{"name": "Diagram 1", "px": 7.5}]})
        self.assertIn("Diagram 1 has text drawn at 7.5 px in a 1280 px wide window, too small to read.", small)
        self.assertIn("call show with this exhibit_id and edits", note)
        self.assertEqual(MOD._page_text({"text": "  A \n\n\n B  "}), "A\nB")
        self.assertTrue(MOD._page_text({"text": "x" * 5000}).endswith(" …"))
        skill = (TOOL_FILE.parents[1] / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("`page_text` is the page's visible text", skill)
        self.assertNotIn("Syntax traps", skill)

    def test_check_page_is_only_served_on_request(self):
        exhibit = self.show(html="<p>Hello</p>")
        base = exhibit["url"].split("/e/")[0] + "/"
        plain = _http(f"{base}raw/{exhibit['exhibit_id']}/1")
        checked = _http(f"{base}raw/{exhibit['exhibit_id']}/1?check=1")
        self.assertNotIn('id = "exhibit-check"', plain[2])
        self.assertIn('id = "exhibit-check"', checked[2])
        self.assertEqual(checked[1].get("Cache-Control"), "no-store")
        self.assertNotIn("page_text", exhibit)  # the check is off in tests unless a test turns it on

    def test_render_check_lets_pages_save_and_read_their_data(self):
        # 2026-11-12, widget round W8: the check opened pages with no viewer, so exhibit.set failed and
        # show told the agent to fix a working page. In the check, saving works on a copy of the data.
        page = ('<p id="out">waiting</p><script>(async () => { await exhibit.set("ticks", 2);'
                ' const t = await exhibit.get("ticks"); const old = await exhibit.get("streak");'
                ' document.getElementById("out").textContent = "ticks " + t + ", streak " + old; })();</script>')
        exhibit = self.show(html=page)
        MOD._apply_data_op(exhibit["exhibit_id"], {"op": "set", "key": "streak", "value": 5})
        base = exhibit["url"].split("/e/")[0] + "/"
        checked = _http(f"{base}raw/{exhibit['exhibit_id']}/1?check=1")[2]
        self.assertIn('const values = {"streak": 5};', checked)  # the saved data, as a copy
        self.assertNotIn('"exhibit-print"', checked)  # not the viewer bridge
        self.assertIn('"exhibit-print"', _http(f"{base}raw/{exhibit['exhibit_id']}/1")[2])  # the viewer still gets it
        if MOD._pdf_browser() is None:
            return
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        again = self.show(html=page + "<!-- v2 -->", exhibit_id=exhibit["exhibit_id"])  # the same page is refused
        self.assertNotIn("note", again)
        self.assertEqual(again["page_text"], "ticks 2, streak 5")
        self.assertEqual(MOD._read_data(exhibit["exhibit_id"]), {"streak": 5})  # the check saved nothing for real

    def test_render_check_in_a_real_browser(self):
        browser, lib = MOD._pdf_browser(), Path.home() / ".exhibit" / "lib"
        if browser is None or not (lib / MOD._LIBRARIES["mermaid"]["file"]).is_file():
            self.skipTest("needs Edge or Chrome and a downloaded Mermaid")
        for f in lib.iterdir():
            (MOD._lib_dir()).mkdir(parents=True, exist_ok=True)
            (MOD._lib_dir() / f.name).write_bytes(f.read_bytes())
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        clean = self.show(html="<h1>Hello</h1><p>World</p>")
        self.assertNotIn("note", clean)
        self.assertEqual(clean["page_text"], "Hello\nWorld")
        broken = self.show(html='<pre class="exhibit-diagram">stateDiagram-v2\n  A --> "Two words"\n  %% steps: off</pre>'
                                '<script>throw new Error("boom")</script><script>console.error("bad data", 3)</script>')
        self.assertIn("Diagram 1 couldn't be drawn. Mermaid says: Parse error", broken["note"])
        self.assertIn("Script error: Uncaught Error: boom", broken["note"])
        self.assertIn("Script error: bad data 3", broken["note"])
        # Text too small to read is reported for the page's own drawings...
        tiny = self.show(html='<svg viewBox="0 0 2400 300" width="100%"><text x="10" y="40" font-size="16">Alpha</text>'
                              '<text x="900" y="40" font-size="16">Beta</text></svg>')
        self.assertIn("Drawing 1 (it starts “Alpha Beta”) has text drawn at", tiny["note"])
        # ...while a wide Mermaid diagram stays readable on its own: the kit scrolls it instead of shrinking it.
        events = "\n".join(f"  2026-{m:02d} : Milestone number {m}" for m in range(1, 13))
        wide = self.show(html=f'<pre class="exhibit-diagram">timeline\n{events}</pre>')
        self.assertNotIn("too small to read", wide.get("note", ""))

    def test_chart_kit_picks_bar_orientation(self):
        # Capstone rerun (2026-11-12): every bar chart stood up, even 9 long labels. Unless the spec says,
        # the kit lays bars down for long or many named labels and keeps short ordered ones upright
        # (checked in headless Edge at 1100 and 390 px: scores and variants lie down, months stay up).
        kit = MOD._CHART_KIT_SCRIPT if hasattr(MOD, "_CHART_KIT_SCRIPT") else Path(MOD.__file__).read_text(encoding="utf-8")
        self.assertIn("const horizontal = lying(spec, el);", kit)
        self.assertIn("if (spec.horizontal !== undefined) return !!spec.horizontal;", kit)
        self.assertIn("(x.length >= 7 && longest > 60) || longest > 100", kit)
        self.assertIn("if (spec.stack && seriesOf(spec).length > 1) return true;", kit)  # stacked bars always lie down
        # Stacked segments: only the outer one is rounded (rounding each left a notch at every join), and
        # axis names stay inside the chart (centred under the bottom axis, above a side axis).
        self.assertIn("borderRadius: k === outer[i] ?", kit)
        self.assertIn('Object.assign(x, { nameLocation: "middle", nameGap: 28 });', kit)

    def test_every_chart_type_draws_in_a_real_browser(self):
        browser, lib = MOD._pdf_browser(), Path.home() / ".exhibit" / "lib"
        if browser is None or not (lib / MOD._LIBRARIES["echarts"]["file"]).is_file():
            self.skipTest("needs Edge or Chrome and a downloaded ECharts")
        MOD._lib_dir().mkdir(parents=True, exist_ok=True)
        (MOD._lib_dir() / MOD._LIBRARIES["echarts"]["file"]).write_bytes((lib / MOD._LIBRARIES["echarts"]["file"]).read_bytes())
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        x, two = ["Alpha", "Beta", "Gamma"], {"A": [1, 5, 3], "B": [4, 2, 6]}
        specs = {
            "line": {"x": x, "series": two}, "area": {"x": x, "series": two}, "bar": {"x": x, "series": {"Change": [3, -2, 5]}},
            "scatter": {"series": {"P": [[1, 2], [3, 4]]}}, "pie": {"data": {"a": 1, "b": 2}}, "donut": {"data": {"a": 1, "b": 2}},
            "histogram": {"series": {"T": [1, 2, 2, 3, 3, 3, 4, 9]}}, "boxplot": {"series": {"T": [1, 2, 2, 3, 3, 3, 4, 19], "U": [5, 6, 7]}},
            "dot": {"x": x, "series": {"A": [1, None, 3], "B": [4, 2, 6]}}, "heatmap": {"x": x, "series": two},
            "calendar": {"data": {"2026-03-01": 4, "2026-04-12": 7}}, "waterfall": {"x": x, "series": {"Change": [10, -4, 3]}},
            "funnel": {"data": {"Seen": 100, "Tried": 40, "Paid": 9}}, "treemap": {"data": {"G / a": 3, "G / b": 2, "c": 4}},
            "sunburst": {"data": {"G / a": 3, "G / b": 2, "c": 4}}, "sankey": {"data": {"In → Out": 5, "In → Lost": 2}},
            "radar": {"x": ["p", "q", "r"], "series": two},
            "candlestick": {"x": x, "series": {"Open": [10, 11, 10.4], "Close": [11, 10.5, 11.2], "Low": [9.8, 10.2, 10.1],
                                               "High": [11.2, 11.4, 11.5], "5-day average": [10.5, 10.8, 10.9]}},
        }
        self.assertEqual(set(specs), set(MOD._CHART_TYPES))
        calls = "".join(f'<div id="c-{k}"></div><script>exhibit.chart("#c-{k}", {json.dumps({"type": k, "title": k, "yLabel": "Units", **v})})</script>'
                        for k, v in specs.items())
        drawn = self.show(html='<main style="max-width:960px;margin:0 auto"><h1>Every type</h1>' + calls + "</main>")
        self.assertNotIn("note", drawn)  # no script errors, nothing the kit refused
        bad = self.show(html='<div id="s"></div><script>exhibit.chart("#s", {type: "sankey", data: {"In Out": 5}})</script>')
        self.assertIn('Each sankey link is written \\"From → To\\"', json.dumps(bad["note"], ensure_ascii=False))

    def test_page_parts_are_added_when_used_and_page_css_wins(self):
        # Page parts (0.4.0): styles only on pages that use an ex- part, as plain class rules at the top of the
        # head, so a page's blanket reset loses to them but its own rules for a part win; the render check
        # doesn't call them "text in a box". (A cascade layer lost to a page's * { padding:0 }, 2026-11-12.)
        self.assertTrue(MOD._uses_page_parts('<aside class="ex-callout">x</aside>'))
        self.assertTrue(MOD._uses_page_parts("<span class='note ex-tag ex-warn'>x</span>"))
        self.assertFalse(MOD._uses_page_parts('<div class="flex-row index-card">x</div>'))
        # Every page gets a default font, first in <head> and with zero specificity, so the page's own wins.
        page = MOD._inject_bridge("<html><head><style>body{font-family:Georgia}</style></head><body><p>x</p></body></html>")
        self.assertIn('data-exhibit-kit="font"', page)
        self.assertLess(page.index('data-exhibit-kit="font"'), page.index("font-family:Georgia"))
        self.assertIn(":where(html){font-family:system-ui", MOD._BASE_FONT_STYLE)
        self.assertNotIn("@layer", MOD._PARTS_STYLE)
        self.assertNotIn("!important", MOD._PARTS_STYLE)
        plain = self.show(html="<p>No parts here.</p>")
        base = plain["url"].split("/e/")[0] + "/"
        self.assertNotIn('data-exhibit-kit="parts"', _http(f"{base}raw/{plain['exhibit_id']}/1")[2])
        if MOD._pdf_browser() is None:
            return
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        prose = "Retrieval was the bottleneck for JWMemory: it saved 97% of the facts but delivered 76%. " * 2
        probe = ('<script>document.body.insertAdjacentText("beforeend", " EDGES " + [...document.querySelectorAll(".ex-callout")]'
                 '.map((e) => getComputedStyle(e).borderLeftColor).join("|") + " STEP " + getComputedStyle(document.querySelector(".ex-steps li")).paddingLeft'
                 ' + " LIST " + getComputedStyle(document.querySelector(".ex-panel ul")).paddingLeft);</script>')
        body = (f'<main style="max-width:960px;margin:0 auto"><h1>Parts</h1><aside class="ex-callout"><p>{prose}</p></aside><div class="mine"><aside class="ex-callout"><p>{prose}</p></aside></div>'
                f'<div class="ex-panel"><h4>Problems</h4><ul><li>{prose}</li></ul></div><ol class="ex-steps"><li><b>Retrieve</b>Each method searches.</li></ol></main>')
        # A page with a blanket reset and no CSS for the parts: the reset doesn't flatten them, and there's no note.
        reset = self.show(html="<style>* { margin: 0; padding: 0; } li { margin-bottom: .7rem; }</style>" + body + probe)
        self.assertNotIn("note", reset)
        self.assertIn("EDGES rgb(255, 136, 33)|rgb(255, 136, 33) STEP 46px LIST 20px", reset["page_text"])
        # A page that restyles a part on purpose: its rule wins, and the note asks whether the user wanted that.
        mine = self.show(html="<style>.mine .ex-callout { border-left-color: rgb(0, 128, 0); }</style>" + body + probe)
        self.assertIn("EDGES rgb(255, 136, 33)|rgb(0, 128, 0)", mine["page_text"])
        self.assertIn("The page's own CSS restyles Exhibit's page parts (.ex-callout)", mine["note"])
        # Reference items that number themselves read "1. 1." inside a numbered list.
        refs = self.show(html='<h1>Refs</h1><ol class="ex-refs"><li>1. LongMemEval.md</li><li>2. Agents.md</li></ol>')
        self.assertIn("Reference items start with their own number (“1. LongMemEval.md”", refs["note"])

    def test_chart_notes_and_lost_text_in_a_real_browser(self):
        # Capstone rerun (2026-11-12): every chart sat under a heading repeating its title, and fixing a refused
        # page deleted 33 lines. Notes on one-type pages and recited numbers were tried and dropped the same day.
        browser, lib = MOD._pdf_browser(), Path.home() / ".exhibit" / "lib"
        if browser is None or not (lib / MOD._LIBRARIES["echarts"]["file"]).is_file():
            self.skipTest("needs Edge or Chrome and a downloaded ECharts")
        MOD._lib_dir().mkdir(parents=True, exist_ok=True)
        (MOD._lib_dir() / MOD._LIBRARIES["echarts"]["file"]).write_bytes((lib / MOD._LIBRARIES["echarts"]["file"]).read_bytes())
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        chart = ('<h3>Correct answers by setup</h3><div id="c"></div><script>exhibit.chart("#c", {type: "bar", '
                 'title: "Correct answers by setup", x: ["Reflect", "Recall", "JWMemory", "Auto"], series: {Score: [37, 35, 33, 31]}})</script>')
        recite = "<p>Reflect scored 37, recall 35, JWMemory 33 and auto memory 31 out of 40.</p>"
        point = "<p>Reflect leads at 37, two ahead of recall, mostly on multi-session questions.</p>"
        shown = self.show(html="<h1>Scores</h1>" + chart + recite + point)
        self.assertIn("“Correct answers by setup” repeats the chart's own title", shown["note"])
        # A paragraph above the chart is not a heading, even when it shares the title's words (café, 2026-11-26:
        # the note came back four times under "Where 2025 gained ground" until the chart lost its title).
        para = self.show(html='<h2>Where 2025 gained ground</h2><p>Every month of 2025 beat the same month in 2024.</p>'
                              '<div id="d"></div><script>exhibit.chart("#d", {type: "bar", title: "Change vs 2024, by month", '
                              'yLabel: "Dollars", x: ["Jan", "Feb"], series: {Change: [1300, 1500]}})</script>')
        self.assertNotIn("repeats the chart's own title", para.get("note", ""))
        # No yLabel: the value axis has no name or unit (every chart in the capstone runs). Named, with a
        # direction: the kit writes it on the axis and the note goes away.
        self.assertIn("The value axis of “Correct answers by setup” has no name", shown["note"])
        named = self.show(html='<div id="n"></div><script>exhibit.chart("#n", {type: "bar", title: "Scores", yLabel: "Questions correct (of 40)", '
                               'better: "higher", x: ["A", "B"], series: {Score: [37, 35]}})</script>')
        self.assertNotIn("has no name", named.get("note", ""))
        # A score bar on its own gets a note; two in a group don't.
        bar = '<div class="ex-score"><span>{0}</span><div class="ex-track"><div class="ex-fill" style="width:50%"></div></div><span>36 / 72</span></div>'
        lone = self.show(html="<h1>Lone</h1><p>Text.</p>" + bar.format("Keyword"))
        self.assertIn("A score bar stands alone (“Keyword", lone["note"])
        pair = self.show(html="<h1>Pair</h1><div>" + bar.format("Keyword") + bar.format("Semantic") + "</div>")
        self.assertNotIn("score bar", pair.get("note", ""))
        self.assertNotIn("recites", shown["note"])
        bars = "".join(f'<div id="b{i}"></div><script>exhibit.chart("#b{i}", {{type: "bar", yLabel: "Units", x: ["a", "b"], series: {{v: [{i}, 2]}}}})</script>'
                       for i in range(4))
        self.assertNotIn("note", self.show(html="<h1>Bars</h1>" + bars))
        # Lost text: the refused attempt's prose is remembered under its file and title.
        prose = [f"<p>Passage {i}: a sentence long enough to count as prose in the lost text check.</p>" for i in range(4)]
        page_file = Path(MOD._home()) / "draft.html"
        page_file.write_text("<h1>Draft</h1><h2>🧠 Ideas</h2>" + "".join(prose), encoding="utf-8")
        refused = self.call(action="show", title="Draft", html_file=str(page_file))
        self.assertEqual(refused["error_code"], "page_rules")
        page_file.write_text("<h1>Draft</h1><h2>Ideas</h2>" + prose[0], encoding="utf-8")
        cut = self.show(title="Draft", html_file=str(page_file), html=None)
        self.assertIn("3 passages of text that were on the page show refused are gone", cut["note"])
        self.assertEqual(MOD._refused, {})  # used once, then forgotten

    def test_page_rules_from_the_render_report(self):
        layout = {"tables": ["Setup IE MR KU 9 8 4 3"], "nav": ["Intro Methods Benchmarks"],
                  "emoji": ["🔤 Keyword-Based Retrieval"], "boxes": ["How it works: Matches memory entries"]}
        broken = MOD._page_rules({"layout": layout}, "freeform")
        self.assertEqual(len(broken), 3)
        self.assertIn("1 read-only table of numbers (“Setup IE MR KU 9 8 4 3”)", broken[0])
        self.assertIn("Exhibit adds page-wide navigation itself", broken[1])
        self.assertIn("Emojis in headings, buttons or labels (“🔤 Keyword-Based Retrieval”)", broken[2])
        # Documents print their tables and get their table of contents from the preset; emojis count everywhere.
        self.assertEqual(len(MOD._page_rules({"layout": layout}, "document")), 1)
        self.assertEqual(MOD._page_rules({"errors": []}, "freeform"), [])
        self.assertIn("1 block of text is drawn in a box", MOD._layout_note({"layout": layout}, "freeform"))
        self.assertIsNone(MOD._layout_note({"layout": layout}, "document"))
        # Page width: freeform pages keep to a 960 px column; a little over is fine, other formats aren't checked.
        wide = {"layout": {"column": 1240, "window": 1280}}
        self.assertIn("runs 1240 px wide in a 1280 px window", MOD._layout_note(wide, "freeform"))
        self.assertIsNone(MOD._layout_note(wide, "document"))
        self.assertIsNone(MOD._layout_note({"layout": {"column": 1000, "window": 1280}}, "freeform"))
        self.assertIn("and 2 more", MOD._quote_list(["a", "b", "c", "d", "e"]))

    def test_chart_options_merge_series_by_position(self):
        # 0.4.2 testing (Café sales): options: {series: [{areaStyle: {}}]} replaced the kit's series, data and all,
        # and the chart drew empty. Lists of settings objects merge item by item, as ECharts' setOption does, and
        # options that still leave no data are reported for the render check.
        kit = MOD._CHART_KIT_SCRIPT
        self.assertIn("return [...b.map((item, i) => merge(a[i], item)), ...a.slice(b.length)];", kit)
        self.assertIn("its options replaced the chart's data", kit)

    def test_pages_get_the_skill_colours_they_draw_with(self):
        # 0.4.2 testing (Office perk satisfaction): an SVG drew with var(--fg) and var(--line) in a page with no
        # :root block, so its axes and grid vanished. Pages get the skill's light colours at zero specificity,
        # and show tells the agent to declare them.
        page = '<svg viewBox="0 0 10 10"><line stroke="var(--line)"/><text fill="var(--fg, #000)">x</text></svg>'
        self.assertIn(":where(:root){--bg:#ffffff;--fg:#1d1d1b", MOD._preset_scripts(page, False))
        skill = (TOOL_FILE.parents[1] / "skills" / "exhibit" / "SKILL.md").read_text(encoding="utf-8")
        for pair in MOD._SKILL_COLORS.split(";"):  # the same light colours the skill gives
            self.assertIn(pair + ";", next(line for line in skill.splitlines() if line.startswith(":root { --bg")))
        note = self.show(html=page).get("note", "")
        self.assertIn("never declares (--line)", note)  # --fg has a fallback
        self.assertIsNone(MOD._undeclared_colors_note("<style>:root{--line:#ddd}</style>" + page))

    def test_read_uses_a_kept_outline_and_never_lays_out_twice(self):
        # Audit, 0.4.2: read laid the page out in headless browsers after every plugin update, and again on
        # every read when a layout failed. read takes any kept outline (an earlier build's too), and a failed
        # layout is kept as such.
        xid = self.show(html="<h2>A</h2><p>x</p>")["exhibit_id"]
        folder = MOD._exhibit_dir(xid)
        (folder / "outline-v1.json").write_text(json.dumps({"build": "old", "outline": {"slides": [{"slide": 1, "title": "A"}]}}))
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        with mock.patch.object(MOD, "_headless_dom", side_effect=AssertionError("laid out again")):
            self.assertEqual(self.call(action="read", exhibit_id=xid)["slides"], [{"slide": 1, "title": "A"}])
            (folder / "outline-v1.json").write_text(json.dumps({"build": "old", "outline": None}))
            self.assertNotIn("slides", self.call(action="read", exhibit_id=xid))
        # show lays a new version out for the build and look it runs with.
        self.assertIn("_page_version", MOD._outline.__code__.co_names)

    def test_show_and_read_say_what_is_on_each_slide_and_page(self):
        # 0.4.2, page awareness: the views cut the page into slides and pages in the browser, so agents couldn't
        # write to a slide count or find "the chart on page 3". show lays the page out in both views and says
        # what is on each; read returns the same, kept with the version.
        if MOD._pdf_browser() is None:
            self.skipTest("needs Edge or Chrome")
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        words = " ".join(["plans"] * 900)
        page = ("<h1>Report</h1><p>Short intro.</p><h2>Costs</h2><p>Spending went up.</p>"
                '<pre class="exhibit-diagram" data-name="Approval flow">flowchart LR\n A --> B</pre>'
                f"<h2>Detail</h2><p>{words}</p><h2>Next steps</h2><p>Hire two people.</p>")
        shown = self.show(html=page)
        slides, pages = shown["slides"], shown["pages"]
        self.assertEqual([s["title"] for s in slides][:3], ["Report", "Costs", "Detail"])
        self.assertEqual(slides[0]["kind"], "title")
        self.assertIn("diagram: Approval flow", slides[1]["has"])  # the Slides view moves the drawing from its source
        self.assertGreaterEqual(len(pages), 2)
        self.assertIn("diagram: Approval flow", pages[0]["has"])
        self.assertTrue(any(p.get("continues") == "Detail" for p in pages[1:]), pages)
        # Quotes and the item rail's references from those views name the slide or page.
        self.assertIn("window.__exhibitWhere = (el, top) =>", MOD._QUOTE_SCRIPT)
        self.assertIn("where: window.__exhibitWhere(range.startContainer, first.top)", MOD._QUOTE_SCRIPT)
        self.assertIn('", " + where.kind + " " + where.n', TOOL_FILE.read_text(encoding="utf-8"))  # referenceFor in the viewer
        read = self.call(action="read", exhibit_id=shown["exhibit_id"])
        self.assertEqual((read["slides"], read["pages"]), (slides, pages))
        self.assertTrue((MOD._exhibit_dir(shown["exhibit_id"]) / "outline-v1.json").is_file())

    def test_the_pages_own_drawings_are_items_too(self):
        # 0.4.3: only kit charts and diagrams had the item rail, so a map, a simulation or a chart drawn by hand
        # (13 of 144 exhibits drew data charts themselves) had no Export or Reference. Every sizeable SVG and
        # canvas of the page's own is an item now, named like the rest; icons and the kits' own parts aren't.
        self.assertTrue(MOD._has_items('<svg viewBox="0 0 400 300"></svg>'))
        self.assertTrue(MOD._has_items("<script>document.body.append(document.createElement('canvas'))</script>"))
        self.assertTrue(MOD._has_items("<script>document.createElementNS('http://www.w3.org/2000/svg', 'svg')</script>"))
        self.assertTrue(MOD._has_items('<script type="module">import * as THREE from "three";</script>'))  # a library's canvas
        self.assertTrue(MOD._has_items('<script src="https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js"></script>'))
        self.assertFalse(MOD._has_items("<p>Just text</p>"))
        self.assertTrue(MOD._ITEM_ID_RE.match("drawing:route-map") and MOD._ITEM_ID_RE.match("drawing:3"))
        self.assertIn('railKind(it) + " \\"" + it.name', TOOL_FILE.read_text(encoding="utf-8"))  # its reference says drawing
        if MOD._pdf_browser() is None:
            self.skipTest("needs Edge or Chrome")
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        icon = '<button><svg width="16" height="16" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6"/></svg> Play</button>'
        page = ('<main style="max-width:960px;margin:0 auto"><h1>Trip</h1><h2>Where we drove</h2>' + icon
                + '<svg id="route" aria-label="Route map" width="600" height="300"><rect width="600" height="300" fill="#eee"/></svg>'
                + '<h2>Speed over time</h2><figure><canvas id="speed" width="500" height="240"></canvas>'
                + "<figcaption>Speed</figcaption></figure></main>")
        has = [h for p in self.show(html=page)["pages"] for h in p.get("has", [])]
        self.assertEqual(has, ["drawing: Route map", "drawing: Speed over time"])

    def test_page_rules_in_a_real_browser(self):
        if MOD._pdf_browser() is None:
            self.skipTest("needs Edge or Chrome")
        os.environ.pop("EXHIBIT_NO_RENDER_CHECK", None)
        rows = "".join(f"<tr><td>Setup {i}</td><td>{i * 3}</td><td>{i}%</td></tr>" for i in range(1, 4))
        table = f"<table><tr><th>Setup</th><th>Score</th><th>Share</th></tr>{rows}</table>"

        def refused(**inputs):
            result = self.call(**{"action": "show", "title": "Rules", **inputs})
            self.assertFalse(result["success"], result)
            self.assertEqual(result["error_code"], "page_rules", result)
            return json.dumps(result, ensure_ascii=False)

        # A new exhibit that breaks a rule isn't created at all.
        self.assertIn("read-only table of numbers", refused(html=f"<h1>Scores</h1>{table}"))
        self.assertEqual(MOD._list_exhibits(), [])
        # An existing one keeps its versions and title.
        first = self.show(html="<h1>Scores</h1><p>Plain text.</p>")
        message = refused(html="<h1>Scores</h1>" + table, exhibit_id=first["exhibit_id"], title="Renamed")
        self.assertIn(f"call show with exhibit_id {first['exhibit_id']} and edits", message)
        meta = MOD._load_meta(first["exhibit_id"])
        self.assertEqual((len(meta["versions"]), meta["title"]), (1, "Test exhibit"))
        self.assertFalse((MOD._exhibit_dir(first["exhibit_id"]) / "v2.html").exists())
        # Navigation the page builds for itself: a sticky bar, or a menu of in-page links.
        sections = "".join(f'<h2 id="s{i}">Part {i}</h2><p>Text.</p>' for i in range(1, 4))
        self.assertIn("Navigation built into the page",
                      refused(html='<div style="position:sticky;top:0"><a href="/x">One</a><button>Two</button></div>' + sections))
        menu = "<ul>" + "".join(f'<li><a href="#s{i}">Part {i}</a></li>' for i in range(1, 4)) + "</ul>"
        self.assertIn("“Part 1 Part 2 Part 3”", refused(html=menu + sections))
        self.assertIn("“🧠 Semantic”", refused(html="<h2>🧠 Semantic</h2><p>Text.</p>"))
        # Allowed: an editable table, media symbols on buttons, a single link to a section, and the presets.
        editable = table.replace("<td>", "<td contenteditable>")
        ok = self.show(html=f'<h1>Scores</h1>{editable}<button>▶ Play</button><button>⏸ Pause</button>'
                            f'<a href="#s1">Jump</a>{sections}')
        self.assertNotIn("note", ok)
        for name in ("document", "charts", "slides"):
            sample = (LEGACY_PRESETS / f"{name}.html").read_text(encoding="utf-8")
            self.assertTrue(self.call(action="show", title=f"Sample {name}", html=sample)["success"], name)
        # Prose in a box is advice, not a refusal.
        boxed = self.show(html='<h1>Methods</h1><div style="border:1px solid #ccc;padding:12px"><h3>Keyword</h3>'
                               '<p>' + "Matches memories to the question by the words they share. " * 4 + '</p></div>')
        self.assertIn("1 block of text is drawn in a box or card (“Keyword Matches memories", boxed["note"])

    def test_diagram_notes_from_show(self):
        own = self.show(html='<script src="https://cdn.jsdelivr.net/npm/mermaid@12/dist/mermaid.min.js"></script>'
                             '<pre class="mermaid">graph TD; A-->B</pre>')
        self.assertIn('<pre class=\\"exhibit-diagram\\">', json.dumps(own["note"]))
        self.assertIn("loads or uses Mermaid itself", self.show(html='<div class="mermaid">graph TD; A-->B</div>')["note"])
        pie = self.show(html='<pre class="exhibit-diagram">pie title Pets\n "Dogs" : 3</pre>')
        self.assertIn("exhibit.chart", pie["note"])
        self.assertIn("(pie)", pie["note"])
        beta = self.show(html='<pre class="exhibit-diagram">radar\n axis A, B</pre>')
        self.assertIn('Did you mean "radar-beta"?', beta["note"])
        empty = self.show(html='<pre class="exhibit-diagram">\n\n</pre>')
        self.assertIn('starts with "(nothing)"', empty["note"])
        for fine in ("sequenceDiagram\n A->>B: hi", "stateDiagram-v2\n [*] --> A\n %% step A: Start", "erDiagram\n A ||--o{ B : has",
                     "mindmap\n root", "architecture-beta\n service a(server)[A]", "flowchart LR\n A-->B\n %% steps: off",
                     "timeline\n March : First prototype"):
            self.assertNotIn("note", self.show(html=f'<pre class="exhibit-diagram">{fine}</pre>'), fine)
        # Flowcharts and state diagrams with no step lines are pointed out (none had them in Kit round 1).
        for stepless in ("flowchart TD\n A-->B", "stateDiagram-v2\n [*] --> A"):
            note = self.show(html=f'<pre class="exhibit-diagram">{stepless}</pre>')["note"]
            self.assertIn("Diagram 1 has no step-through", note)
            self.assertIn('"%% steps: off"', note)
        # A chart-library note and a diagram note can both apply.
        both = self.show(html='<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>'
                              '<pre class="exhibit-diagram">pie\n "A" : 1</pre>')
        self.assertIn("own chart library", both["note"])
        self.assertIn("(pie)", both["note"])

    def test_diagram_look_setting_changes_the_page_address(self):
        exhibit = self.show(html='<pre class="exhibit-diagram">flowchart LR\n A-->B</pre>')
        neo = _http(exhibit["url"])[2]
        self.assertIn(f"?b={MOD._BUILD}-neo", neo)
        MOD._atomic_write(MOD._ui_path(), json.dumps({"diagram_look": "classic"}))
        try:
            classic = _http(exhibit["url"])[2]
            self.assertIn(f"?b={MOD._BUILD}-classic", classic)  # cached pages get a new address, so the switch shows
            self.assertIn('LOOK = "classic", LAYOUT = "dagre"', MOD._diagram_kit_script())
            os.environ["EXHIBIT_DIAGRAM_LOOK"] = "neo"  # the environment variable wins
            self.assertIn('LOOK = "neo", LAYOUT = "elk"', MOD._diagram_kit_script())
        finally:
            os.environ.pop("EXHIBIT_DIAGRAM_LOOK", None)

    def test_pins_order_gallery_and_column(self):
        first, second, third = self.show(title="First"), self.show(title="Second"), self.show(title="Third")
        ids = [e["exhibit_id"] for e in (first, second, third)]
        base = first["url"].split("/e/")[0]
        put = lambda body: _http(base + "/api/tabs", "PUT", json.dumps(body).encode(), {"Content-Type": "application/json"})
        _, _, body = _http(base + "/")
        self.assertNotIn('<div id="pinned-section">', body)  # hidden while nothing is pinned
        self.assertIn('id="pinned-section" hidden', body)
        # Pin Second, then First: earliest pinned first, then the rest newest first.
        self.assertEqual(json.loads(put({"op": "pin", "id": ids[1], "pinned": True})[2])["pins"], [ids[1]])
        self.assertEqual(json.loads(put({"op": "pin", "id": ids[0], "pinned": True})[2])["pins"], [ids[1], ids[0]])
        _, _, body = _http(base + "/")
        cards = re.findall(r'class="card-wrap" data-id="([^"]+)"', body)
        self.assertEqual(cards, [ids[1], ids[0], ids[2]])
        pinned = body.split('<div class="tab-list" id="pinned">')[1].split("</div></div>\n")[0]
        self.assertLess(pinned.index("Second"), pinned.index("First"))
        self.assertNotIn("Third", pinned)
        self.assertNotIn("data-close", pinned)  # pinned rows have no close button
        self.assertLess(body.index('id="pinned-section"'), body.index('id="open-section"'))
        # A pin on its card and list row, and (0.4.3) on its rows in the column: Pinned, and Recently opened.
        opened = MOD._load_tabs()
        self.assertEqual(body.count(f'data-pin="{ids[1]}" aria-pressed="true"'), 3 + (ids[1] in opened))
        self.assertEqual(body.count(f'data-pin="{ids[2]}" aria-pressed="false"'), 2 + (ids[2] in opened))
        self.assertIn(f'data-pin="{ids[1]}"', pinned)
        self.assertIn("function syncPins()", body)  # one handler for every pin button, on every page
        # The Pinned list shows on an exhibit's page too.
        self.assertIn('<div class="tab-list" id="pinned"><div class="row" title="Second">', _http(third["url"])[2])
        # Unpinning, deleting, and bad ids.
        self.assertEqual(json.loads(put({"op": "pin", "id": ids[1], "pinned": False})[2])["pins"], [ids[0]])
        self.call(action="delete", exhibit_id=ids[0], confirm=True)
        self.assertEqual(MOD._load_pins(), [])
        self.assertNotIn(ids[0], json.dumps(MOD._load_ui()))
        self.assertEqual(put({"op": "pin", "id": "../x", "pinned": True})[0], 400)
        self.assertEqual(put({"op": "pin", "id": ids[0], "pinned": True})[0], 404)  # deleted

    def test_tabs_api_closes_and_refuses_cross_site(self):
        exhibit = self.show()
        base = exhibit["url"].split("/e/")[0]
        body = json.dumps({"op": "close", "id": exhibit["exhibit_id"]}).encode()
        self.assertEqual(_http(base + "/api/tabs", "PUT", body, {"Content-Type": "application/json", "Origin": "null"})[0], 403)
        self.assertEqual(MOD._load_tabs(), [exhibit["exhibit_id"]])
        status, _, text = _http(base + "/api/tabs", "PUT", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(text)["tabs"], [])
        self.assertEqual(_http(exhibit["url"])[0], 200)  # visiting reopens the tab
        self.assertEqual(MOD._load_tabs(), [exhibit["exhibit_id"]])

    def test_logo_route_serves_svg_or_404(self):
        base = self.show()["url"].split("/e/")[0]
        status, headers, _ = _http(base + "/logo.svg")
        if MOD._workswarm_logo() is None:
            self.assertEqual(status, 404)
        else:
            self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])

    def test_stamp_shows_local_date_and_time(self):
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 11, 5, 18, 0, tzinfo=timezone.utc)
        self.assertRegex(MOD._stamp(now.isoformat(), now), r"^[A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d\d (AM|PM)$")
        self.assertRegex(MOD._stamp((now - timedelta(days=400)).isoformat(), now), r", 20\d\d, ")  # older years
        self.assertEqual(MOD._stamp("not a date"), "")


if __name__ == "__main__":
    unittest.main()
