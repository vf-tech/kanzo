"""Run against disposable local boards, never the user's Kanzo home."""
import json
import os
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing, contextmanager
from datetime import date, timedelta
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
EXE = "kanzo.exe" if os.name == "nt" else "kanzo"
BIN = Path(os.environ.get("KANZO_BIN", ROOT / "target" / "debug" / EXE)).resolve()
OLD = os.environ.get("KANZO_OLD_BIN")


@contextmanager
def server(binary, home):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    cmd = [binary, "--home", home, "--no-open", "--port", str(port)]
    # Avoid contacting the release service during tests.
    env = dict(os.environ, KANZO_RELEASES_URL=url + "/unused")
    with subprocess.Popen(cmd, cwd=home, env=env) as proc:
        try:
            opener = build_opener(ProxyHandler({}))
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError(f"Server exited with {proc.returncode}")
                try:
                    with opener.open(url + "/api/board", timeout=2):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("Kanzo failed to start")
            yield url
        finally:
            proc.terminate()


class Board(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(executable_path=os.getenv("CHROMIUM_BIN"))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    @contextmanager
    def running(self, binary=BIN):
        with server(binary, self.home) as self.url:
            self.api = self.pw.request.new_context(base_url=self.url, fail_on_status_code=True)
            try:
                yield
            finally:
                self.api.dispose()

    def start(self):
        self.enterContext(self.running())

    @unittest.skipUnless(OLD, "Set KANZO_OLD_BIN to the v0.4.3 executable")
    def test_release_round_trip(self):
        def snapshot():
            with closing(sqlite3.connect(self.home / "kanzo.db")) as con:
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
                return con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]

        with self.running(Path(OLD).resolve()):
            self.project()
            task = self.task("Yayınla", description="Before migration")
            path = f"/api/tasks/{task}"
            self.api.patch(path, data={"priority": "P1", "tags": "demo"})
            original = self.api.get(path).json()["task"]
        self.assertEqual(snapshot(), "13")
        with self.running():
            current = self.api.get(path).json()["task"]
            for key, value in original.items():
                self.assertEqual(current[key], value, key)
            self.api.patch(path, data={"due_date": "2028-02-29"})
            self.api.patch("/api/settings", data={"column": "todo", "name": "Yapılacaklar"})
        upgraded = snapshot()
        self.assertGreaterEqual(int(upgraded), 18)
        with self.running(Path(OLD).resolve()):
            self.assertEqual(self.api.get(path).json()["task"]["title"], "Yayınla")
            self.api.patch(path, data={"title": "Edited by v0.4.3"})
        self.assertEqual(snapshot(), upgraded)
        with self.running():
            restored = self.api.get(path).json()["task"]
            self.assertEqual(restored["title"], "Edited by v0.4.3")
            self.assertEqual(restored["due_date"], "2028-02-29")
            self.assertEqual(restored["priority"], 1)
            self.assertEqual(self.api.get("/api/board").json()["column_names"]["todo"], "Yapılacaklar")
        self.assertEqual(snapshot(), upgraded)

    def project(self):
        self.api.post("/api/projects", data={"slug": "demo", "name": "Deneme"})

    def task(self, title, **fields):
        return self.api.post("/api/tasks", data=dict(project="demo", title=title, **fields)).json()["id"]

    def page(self, **opts):
        page = self.browser.new_page(reduced_motion="reduce", **opts)
        self.addCleanup(page.close)
        page.set_default_timeout(5000)
        return page

    def test_monday_first_and_calendar_edits(self):
        self.start()
        self.project()
        task = self.task("Launch")
        for locale, zone, width, first, last in [
            ("tr-TR", "Europe/Istanbul", 1280, "Pzt", "Paz"),
            ("en-US", "America/Los_Angeles", 360, "Mon", "Sun"),
        ]:
            with self.subTest(locale=locale):
                self.api.patch(f"/api/tasks/{task}", data={"due_date": "2026-02-01"})
                page = self.page(locale=locale, timezone_id=zone, viewport={"width": width, "height": 740},
                                 color_scheme="dark" if width == 360 else "light")
                page.goto(self.url)
                page.locator(".card").click()
                trigger = page.locator("#p-due")
                trigger.click()
                picker = page.locator("#due-dialog")
                labels = picker.locator(".due-days span")
                expect(labels.first).to_have_text(first)
                expect(labels.last).to_have_text(last)
                # February 1, 2026 is a Sunday.
                expect(picker.locator(".due-days button").first).to_have_css("grid-column-start", "7")
                self.assertTrue(picker.evaluate("e => e.scrollWidth <= e.clientWidth"))
                page.keyboard.press("ArrowRight")
                page.keyboard.press("Enter")
                expect(trigger).to_have_text("2026-02-02")
                trigger.click()
                picker.locator("input").fill("2025-02-29")
                page.keyboard.press("Enter")
                expect(picker).to_be_visible()
                picker.locator("input").fill("2024-02-29")
                page.keyboard.press("Enter")
                expect(trigger).to_have_text("2024-02-29")
                trigger.click()
                picker.get_by_role("button", name="Clear").click()
                expect(trigger).to_have_text("Set date")
                self.assertNotIn("due_date", self.api.get(f"/api/tasks/{task}").json()["task"])
                page.close()

    def test_date_presets_combine_with_text_and_replace_each_other(self):
        self.start()
        self.project()
        today = date.today()
        for days in range(-8, 15):
            self.task(f"Release {days}", due_date=str(today + timedelta(days=days)))
        self.task("Release undated")
        self.task("Other", due_date=str(today))
        self.task("Release finished", due_date=str(today), status="done")
        page = self.page()
        page.goto(self.url)
        page.locator("#filter").fill("Release")
        monday = -today.weekday()
        for label, offsets in [
            ("Today", [0]), ("Tomorrow", [1]), ("Overdue", range(-8, 0)),
            ("This week", range(monday, monday+7)), ("Next week", range(monday+7, monday+14)),
            ("No due date", ["undated"]),
        ]:
            page.locator("#date-filter").click()
            page.locator("#date-presets").get_by_role("button", name=label, exact=True).click()
            expect(page.locator("#filters .chip")).to_have_count(1)
            expect(page.locator(".card .title")).to_have_text([f"Release {n}" for n in offsets])
        page.locator("#view").click()
        expect(page.locator("#list .title")).to_have_text("Release undated")
        page.reload()
        expect(page.locator("#list .title")).to_have_text("Release undated")
        page.locator("#date-filter").click()
        page.locator("#date-clear").click()
        expect(page.locator(".chip")).to_have_count(0)
        expect(page.locator("#list .title")).to_have_count(26)

    def pick_bound(self, page, bound, value):
        page.locator("#date-" + bound).click()
        picker = page.locator("#due-dialog")
        expect(picker.locator(".due-days span").first).to_have_text("Mon")
        picker.locator("input").fill(value)
        picker.get_by_role("button", name="Save").click()

    def test_date_single_day_end_only_and_cancel(self):
        self.start()
        self.project()
        self.task("Earlier", due_date="2024-02-28")
        self.task("Leap day", due_date="2024-02-29")
        self.task("Later", due_date="2024-03-01")
        self.task("Undated")
        page = self.page(locale="en-US")
        page.goto(self.url)
        titles = page.locator(".card .title")
        menu = page.locator("#date-filter")
        menu.click()
        expect(page.locator("#date-apply")).to_be_disabled()
        self.pick_bound(page, "to", "2024-02-29")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Earlier", "Leap day"])
        page.reload()
        menu.click()
        expect(page.locator("#date-to")).to_have_text("2024-02-29")
        expect(page.locator("#date-from")).to_have_text("Select date")
        self.pick_bound(page, "from", "2024-02-29")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Leap day"])
        menu.click()
        self.pick_bound(page, "to", "2024-03-01")
        page.keyboard.press("Escape")
        expect(page.locator("#date-dialog")).not_to_be_visible()
        menu.click()
        expect(page.locator("#date-to")).to_have_text("2024-02-29")
        page.locator("#date-cancel").click()
        expect(titles).to_have_text(["Leap day"])
        page.locator("#filters .chip button").click()
        expect(titles).to_have_count(4)

    def test_date_filter_preserves_tag_priority_and_negation(self):
        self.start()
        self.project()
        for title, tags, priority, due in [
            ("Match", "bug", "P0", "2000-01-01"),
            ("Future", "bug", "P0", "2099-01-01"),
            ("Low", "bug", "P3", "2000-01-01"),
            ("Other", "docs", "P0", "2000-01-01"),
            ("Excluded", "bug,skip", "P0", "2000-01-01"),
        ]:
            task = self.task(title, due_date=due)
            self.api.patch(f"/api/tasks/{task}", data={"priority": priority, "tags": tags})
        page = self.page()
        page.goto(self.url)
        query = "tag:bug priority:P0 -tag:skip"
        page.locator("#filter").fill(query)
        page.locator("#filter").press("Enter")
        titles = page.locator(".card .title")
        expect(titles).to_have_text(["Match", "Future"])
        page.locator("#date-filter").click()
        page.locator("#date-presets").get_by_text("Overdue").click()
        expect(titles).to_have_text(["Match"])
        page.reload()
        expect(titles).to_have_text(["Match"])
        page.locator("#date-filter").click()
        page.locator("#date-clear").click()
        expect(titles).to_have_text(["Match", "Future"])
        expect(page.locator("#filters .chip")).to_have_text(query)

    def test_date_filter_includes_finished_history_beyond_default_window(self):
        self.start()
        self.project()
        self.api.patch("/api/settings", data={"closed": True})
        for status in ["done", "closed"]:
            self.task("Old " + status, status=status, due_date="2000-01-01")
            for n in range(50):
                self.task(f"{status} {n}", status=status, due_date="2001-01-01")
        self.task("Still open", due_date="2000-01-01")
        page = self.page(locale="en-US")
        page.goto(self.url)
        titles = page.locator(".card .title")
        expect(titles).to_have_count(101)
        page.locator("#date-filter").click()
        self.pick_bound(page, "to", "2000-01-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_count(3)
        self.assertCountEqual(titles.all_text_contents(), ["Old done", "Old closed", "Still open"])
        page.locator("#date-filter").click()
        page.locator("#date-presets").get_by_text("Overdue").click()
        expect(titles).to_have_text(["Still open"])

    def test_date_filter_created_and_updated_intersection(self):
        self.start()
        self.project()
        for title, created, updated in [
            ("Both", "2025-12-31", "2026-01-01"),
            ("Only created", "2025-12-31", "2025-12-31"),
            ("Only updated", "2026-01-01", "2026-01-01"),
        ]:
            task = self.task(title)
            with closing(sqlite3.connect(self.home / "kanzo.db")) as db, db:
                db.execute("UPDATE tasks SET created_at=?, updated_at=? WHERE id=?",
                           (created + "T00:00:00Z", updated + "T23:59:59Z", task))
        page = self.page(locale="en-US", timezone_id="Europe/Istanbul")
        page.goto(self.url)
        titles = page.locator(".card .title")
        for field, bound, day, expected in [
            ("created", "to", "2025-12-31", ["Both", "Only created"]),
            ("updated", "from", "2026-01-01", ["Both"]),
        ]:
            page.locator("#date-filter").click()
            page.locator("#date-kind").select_option(field)
            expect(page.locator("#date-presets")).not_to_be_visible()
            self.pick_bound(page, bound, day)
            page.locator("#date-apply").click()
            expect(titles).to_have_text(expected)
        page.reload()
        expect(titles).to_have_text(["Both"])
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("created")
        page.locator("#date-clear").click()
        expect(titles).to_have_text(["Both", "Only updated"])

    def test_date_filter_requeries_at_local_midnight_without_writes(self):
        self.start()
        self.project()
        self.task("Due today", due_date=str(date.today()))
        page = self.page(timezone_id="Europe/Istanbul")
        page.clock.install(time="2028-02-29T20:58:00Z")
        page.clock.pause_at("2028-02-29T20:59:30Z")
        page.goto(self.url)
        page.locator("#date-filter").click()
        page.locator("#date-presets").get_by_text("Today", exact=True).click()
        expect(page.locator("#filters .chip")).to_have_text("Today")
        # The browser clock is virtual. Verify the refresh request without
        # assuming that the independent server clock advances along with it.
        with page.expect_response(lambda r: "/api/board?" in r.url and "due%3Atoday" in r.url) as refresh:
            page.clock.fast_forward(61000)
        self.assertTrue(refresh.value.ok)

    def test_date_bounds_use_the_monday_calendar_and_do_not_edit_tasks(self):
        self.start()
        self.project()
        self.task("Old", due_date="2024-02-28")
        self.task("Leap", due_date="2024-02-29")
        self.task("March", due_date="2024-03-01")
        self.task("Later", due_date="2024-03-02")
        before = self.api.get("/api/board").json()["tasks"]
        page = self.page(viewport={"width": 360, "height": 740}, locale="en-US")
        page.goto(self.url)

        titles = page.locator(".card .title")
        page.locator("#date-filter").click()
        self.pick_bound(page, "from", "2024-02-29")
        self.pick_bound(page, "to", "2024-02-28")
        expect(page.locator("#date-apply")).to_be_disabled()
        expect(page.locator("#date-error")).to_be_visible()
        self.pick_bound(page, "to", "2024-03-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Leap", "March"])
        page.locator("#date-filter").click()
        self.pick_bound(page, "to", "")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Leap", "March", "Later"])
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("created")
        self.pick_bound(page, "to", "2000-01-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_count(0)
        expect(page.locator("#filters .chip")).to_have_count(2)
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("created")
        page.locator("#date-clear").click()
        expect(titles).to_have_text(["Leap", "March", "Later"])
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("updated")
        self.pick_bound(page, "from", "2100-01-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_count(0)
        self.assertEqual(before, self.api.get("/api/board").json()["tasks"])

    def test_midnight_only_marks_open_tasks(self):
        self.start()
        self.project()
        self.task("Open", due_date="2028-02-29")
        self.task("Finished", status="done", due_date="2028-02-29")
        self.api.patch("/api/settings", data={"closed": True})
        self.task("Cancelled", status="closed", due_date="2028-02-29")
        page = self.page(timezone_id="Europe/Istanbul")
        page.clock.install(time="2028-02-29T20:58:00Z")
        page.clock.pause_at("2028-02-29T20:59:30Z")
        page.goto(self.url)
        expect(page.locator(".card")).to_have_count(3)
        expect(page.locator(".overdue")).to_have_count(0)
        page.clock.fast_forward(61000)
        expect(page.locator(".overdue")).to_have_count(1)
        expect(page.locator("[data-status=todo] .overdue")).to_have_text("Overdue 2028-02-29")

    def test_sort_is_local_and_drag_moves_across_columns(self):
        self.start()
        self.project()
        for title, priority in [("None", None), ("Low", "P3"), ("First", "P0"), ("Second", "P0")]:
            task = self.task(title)
            if priority:
                self.api.patch(f"/api/tasks/{task}", data={"priority": priority})
        page = self.page()
        page.goto(self.url)
        sort = page.locator("[data-status=todo] .priority-sort")
        titles = page.locator("[data-status=todo] .card .title")
        original = ["None", "Low", "First", "Second"]
        expect(titles).to_have_text(original)
        before = self.api.get("/api/board").json()["tasks"]
        sort.click()
        ranked = ["First", "Second", "Low", "None"]
        expect(titles).to_have_text(ranked)
        page.reload()
        expect(titles).to_have_text(ranked)
        expect(page.locator("[data-status=doing] .priority-sort")).to_have_attribute("aria-pressed", "false")
        sort.click()
        expect(titles).to_have_text(original)
        self.assertEqual(before, self.api.get("/api/board").json()["tasks"])
        first = page.locator("[data-status=todo] .card").first
        with page.expect_response(lambda r: r.url.endswith("/move") and r.request.method == "POST") as move:
            first.drag_to(page.locator("[data-status=doing] h2"))
        self.assertTrue(move.value.ok)
        expect(page.locator("[data-status=doing] .card .title")).to_have_text("None")

    def test_agent_updates_while_browser_save_is_in_flight(self):
        self.start()
        self.project()
        task = self.task("Draft")
        page = self.page()
        page.goto(self.url)
        page.locator(".card").click()
        # Delay the browser's PATCH so the MCP write always wins the race to SQLite.
        def intercept(route):
            if route.request.method == "PATCH":
                self.agent_edit(task)
            route.continue_()

        page.route(f"**/api/tasks/{task}", intercept)
        page.locator("#p-priority").select_option("P1")
        expect(page.locator(".card .prio")).to_have_text("P1")
        updated = self.api.get(f"/api/tasks/{task}").json()["task"]
        self.assertEqual((updated["priority"], updated["due_date"]), (1, "2028-03-01"))

    def agent_edit(self, task):
        messages = [
            dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={},
                 clientInfo=dict(name="test", version="1"))),
            dict(method="notifications/initialized", params={}),
            dict(id=2, method="tools/call", params=dict(name="update_task",
                 arguments={"id": f"demo#{task}", "due_date": "2028-03-01"})),
        ]
        data = "".join(json.dumps(dict(jsonrpc="2.0", **m)) + "\n" for m in messages)
        result = subprocess.run([BIN, "--home", self.home, "mcp"], cwd=self.home,
                                input=data, text=True, capture_output=True, timeout=10, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertTrue(any(r.get("id") == 2 and "result" in r and not r["result"].get("isError") for r in replies), replies)


if __name__ == "__main__":
    unittest.main(verbosity=2)
