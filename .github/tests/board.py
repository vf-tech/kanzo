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

        def pick(bound, value):
            page.locator("#date-" + bound).click()
            picker = page.locator("#due-dialog")
            expect(picker.locator(".due-days span").first).to_have_text("Mon")
            picker.locator("input").fill(value)
            picker.get_by_role("button", name="Save").click()

        titles = page.locator(".card .title")
        page.locator("#date-filter").click()
        pick("from", "2024-02-29")
        pick("to", "2024-02-28")
        expect(page.locator("#date-apply")).to_be_disabled()
        expect(page.locator("#date-error")).to_be_visible()
        pick("to", "2024-03-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Leap", "March"])
        page.locator("#date-filter").click()
        pick("to", "")
        page.locator("#date-apply").click()
        expect(titles).to_have_text(["Leap", "March", "Later"])
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("created")
        pick("to", "2000-01-01")
        page.locator("#date-apply").click()
        expect(titles).to_have_count(0)
        expect(page.locator("#filters .chip")).to_have_count(2)
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("created")
        page.locator("#date-clear").click()
        expect(titles).to_have_text(["Leap", "March", "Later"])
        page.locator("#date-filter").click()
        page.locator("#date-kind").select_option("updated")
        pick("from", "2100-01-01")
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
