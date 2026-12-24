"""Tests for the Stage: throwing, booing, panel lines, the extension link."""

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

import app
import stage
from tests.test_http import EVIL, HTTPTestBase

# The same string is in extension/relay/test/rules.test.mjs.
RELAY_CODE = (
    "tts1.eyJ1IjoiaHR0cHM6Ly9yZWxheS5leGFtcGxlIiwiYyI6IjEyMyIsImsiOiJra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2tra2trIn0"
)


class StageBase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.events, self.spoken, self.skips = [], [], []
        self.stage = stage.Stage(
            self.events.append, self.spoken.append, lambda: self.skips.append(1),
            {"enabled": True}, clock=lambda: self.now,
        )


class ThrowTests(StageBase):
    def test_off_by_default(self):
        self.stage.configure({})
        self.assertFalse(self.stage.throw("tomato", "a"))
        self.assertFalse(self.stage.say(0))
        self.assertFalse(self.stage.handle_chat("a", "!tomato"))
        self.stage.clip_changed(True, False)
        self.assertEqual(self.events, [])

    def test_position_is_clamped_and_optional(self):
        self.stage.throw("egg", "a", "Ann", x=5, y=0.25)
        self.stage.throw("egg", "b", x="left", y=None)
        self.stage.throw("egg", "c", x=float("nan"), y=0.5)
        self.assertEqual(self.events, [
            {"event": "throw", "item": "egg", "user": "Ann", "x": 1.0, "y": 0.25},
            {"event": "throw", "item": "egg", "user": ""},
            {"event": "throw", "item": "egg", "user": ""},
        ])

    def test_cooldown_per_viewer(self):
        self.assertTrue(self.stage.throw("tomato", "a"))
        self.assertFalse(self.stage.throw("tomato", "a"))
        self.assertTrue(self.stage.throw("tomato", "b"))
        self.now += 1
        self.assertTrue(self.stage.throw("tomato", "a"))

    def test_a_crowd_is_capped(self):
        thrown = [self.stage.throw("tomato", f"v{i}") for i in range(50)]
        self.assertEqual(sum(thrown), stage.THROWS_PER_SECOND)
        self.now += 1
        self.assertTrue(self.stage.throw("tomato", "late"))

    def test_chat_commands(self):
        self.assertTrue(self.stage.handle_chat("Bob", "!Tomato take that"))
        self.assertEqual(self.events[0]["user"], "Bob")
        for text in ("tomato", "!tomatoes", "!tts hi", "", "   ", "!"):
            self.assertFalse(self.stage.handle_chat("Bob", text), text)
        self.stage.configure({"enabled": True, "chat_commands": False})
        self.assertFalse(self.stage.handle_chat("Bob", "!tomato"))


class BooTests(StageBase):
    def pelt(self, item="tomato", count=3):
        for i in range(count):
            self.stage.throw(item, f"{item}{i}{self.now}")
        self.now += 1

    def test_enough_tomatoes_stop_the_message_once(self):
        self.stage.clip_changed(True, False)
        self.pelt(count=2)
        self.assertEqual(self.skips, [])
        self.pelt(count=5)
        self.assertEqual(self.skips, [1])
        self.assertEqual(self.spoken, ["Tough crowd."])
        self.assertIn({"event": "booed", "line": "Tough crowd."}, self.events)

    def test_not_while_silent_and_not_during_alerts(self):
        self.pelt()
        self.stage.clip_changed(True, True)
        self.pelt()
        self.assertEqual(self.skips, [])

    def test_roses_do_not_count_and_hits_do_not_carry_over(self):
        self.stage.clip_changed(True, False)
        self.pelt("rose", 5)
        self.pelt(count=2)
        self.stage.clip_changed(False, False)
        self.stage.clip_changed(True, False)
        self.pelt(count=2)
        self.assertEqual(self.skips, [])

    def test_zero_turns_booing_off(self):
        self.stage.configure({"enabled": True, "boo_count": 0})
        self.stage.clip_changed(True, False)
        self.pelt(count=9)
        self.assertEqual(self.skips, [])


class SayTests(StageBase):
    def test_only_the_streamers_lines_and_one_at_a_time(self):
        for bad in (-1, 99, "0", None, True, 0.0):
            self.assertFalse(self.stage.say(bad), bad)
        self.assertTrue(self.stage.say(1))
        self.assertFalse(self.stage.say(0))
        self.now += stage.SAY_COOLDOWN_SECONDS
        self.assertTrue(self.stage.say(0))
        self.assertEqual(self.spoken, ["Behind you!", "Drink some water."])


class SettingsTests(unittest.TestCase):
    def test_example_config_matches_the_defaults(self):
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config.example.json")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["stage"], stage.DEFAULT_SETTINGS)

    def test_bad_values_fall_back(self):
        self.assertEqual(stage.normalize_settings(None), stage.DEFAULT_SETTINGS)
        s = stage.normalize_settings({
            "side": 4, "boo_count": "x", "cooldown_seconds": -5, "boo_line": 3,
            "lines": [" a  b ", "", 7, "c" * 500] + ["d"] * 20,
        })
        self.assertEqual((s["side"], s["boo_count"], s["cooldown_seconds"]), ("right", 3, 0))
        self.assertEqual(s["lines"][0], "a b")
        self.assertEqual(len(s["lines"]), stage.MAX_LINES)
        self.assertEqual(max(map(len, s["lines"])), stage.MAX_LINE_CHARS)


class PairingCodeTests(unittest.TestCase):
    def test_reads_the_relays_code(self):
        expected = {"url": "https://relay.example", "channel": "123", "key": "k" * 43}
        self.assertEqual(stage.parse_code(RELAY_CODE), expected)
        self.assertEqual(stage.parse_code(f" {RELAY_CODE[:40]}\n{RELAY_CODE[40:]} "), expected)

    def test_bad_codes(self):
        def code(**data):
            import base64
            return "tts1." + base64.urlsafe_b64encode(json.dumps(data).encode()).decode()

        good = {"u": "https://r.example", "c": "1", "k": "k" * 43}
        stage.parse_code(code(**good))
        for bad in ("", "hello", "tts1.", "tts1.!!!", RELAY_CODE[:60],
                    code(**{**good, "u": "http://r.example"}), code(**{**good, "c": "1&x=2"}),
                    code(**{**good, "k": "a\r\nX: y" * 5}), code(**{**good, "u": 5})):
            with self.assertRaises(ValueError, msg=bad):
                stage.parse_code(bad)


class LinkTests(unittest.IsolatedAsyncioTestCase):
    """StageLink against a stand-in relay."""

    async def asyncSetUp(self):
        from aiohttp import web

        self.hellos: asyncio.Queue = asyncio.Queue()
        self.sockets = []
        self.attempts = 0
        self.refuse = False

        async def handler(request):
            self.attempts += 1
            if self.refuse or request.headers.get("Authorization") != "Bearer " + "k" * 43:
                return web.Response(status=401)
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.sockets.append(ws)
            async for msg in ws:
                await self.hellos.put(json.loads(msg.data))
            return ws

        server = web.Application()
        server.router.add_get("/v1/app", handler)
        self.runner = web.AppRunner(server)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        import base64
        data = {"u": f"http://127.0.0.1:{port}", "c": "123", "k": "k" * 43}
        self.code = "tts1." + base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
        self.tmp = tempfile.TemporaryDirectory()
        self.events, self.spoken = [], []
        self.stage = stage.Stage(self.events.append, self.spoken.append, lambda: None, {"enabled": True})
        self.link = stage.StageLink(os.path.join(self.tmp.name, "stage_link.json"), self.stage,
                                    lambda *a, **k: None)
        self.task = asyncio.create_task(self.link.run())
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def until(self, predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)

    async def hello(self):
        return await asyncio.wait_for(self.hellos.get(), 5)

    async def test_never_connects_without_a_code(self):
        await asyncio.sleep(0.1)
        self.assertEqual((self.attempts, self.link.status()), (0, {"linked": False, "state": "off"}))

    async def test_pairs_relays_and_follows_settings(self):
        self.link.set_code(self.code)
        if os.name == "posix":
            self.assertEqual(os.stat(self.link.path).st_mode & 0o777, 0o600)
        self.assertEqual((await self.hello())["items"], list(stage.ITEMS))
        await self.until(lambda: self.link.state == "connected")
        for bad in ("nonsense", "[]", '{"t":"throw"}', '{"t":"throw","item":["x"]}', '{"t":"say","line":{}}'):
            await self.sockets[0].send_str(bad)
        await self.sockets[0].send_json({"t": "throw", "item": "tomato", "k": "U1", "x": 0.5, "y": 0.5})
        await self.sockets[0].send_json({"t": "say", "line": 0})
        await self.until(lambda: self.spoken)
        self.assertEqual([e["event"] for e in self.events], ["throw"])

        self.stage.configure({"enabled": True, "panel_title": "New title"})
        self.link.refresh()
        self.assertEqual((await self.hello())["title"], "New title")

        self.link.set_code("")
        await self.until(lambda: self.link.state == "off")
        self.assertFalse(os.path.exists(self.link.path))

    async def test_reconnects_after_a_drop(self):
        with mock.patch.object(stage, "RETRY_SECONDS", (0.01,)):
            self.link.set_code(self.code)
            await self.hello()
            await self.sockets[0].close()
            await self.hello()

    async def test_stops_when_the_code_expired_or_another_app_took_over(self):
        with mock.patch.object(stage, "RETRY_SECONDS", (0.01,)):
            self.link.set_code(self.code)
            await self.hello()
            await self.sockets[0].close(code=stage.CLOSE_REPLACED)
            await self.until(lambda: self.link.state == "replaced")
            self.refuse = True
            self.link.set_code(self.code)
            await self.until(lambda: self.link.state == "expired")
            await asyncio.sleep(0.1)
            self.assertEqual(self.attempts, 2)


class StageHTTPTests(HTTPTestBase):
    def setUp(self):
        self.saved = app.stage.settings
        self.addCleanup(setattr, app.stage, "settings", self.saved)
        (self.root / "stage.html").write_text("stage", encoding="utf-8")

    def test_page_follows_the_setting_not_the_web_ui(self):
        app.stage.configure({"enabled": False})
        self.assertEqual(self.request("GET", "/stage.html")[0], 404)
        app.stage.configure({"enabled": True})
        with mock.patch.object(app, "web_ui_active", lambda: False):
            self.assertEqual(self.request("GET", "/stage.html")[2], b"stage")
            self.assertEqual(self.request("GET", "/index.html")[0], 404)

    def test_link_and_test_requests(self):
        app.stage.configure({"enabled": True})
        reply = json.loads(self.request("POST", "/api/stage/link", '{"code": "nope"}')[2])
        self.assertEqual(reply, {"error": "That is not a pairing code"})
        self.assertEqual(self.request("POST", "/api/stage/link", "[]")[0], 400)
        self.assertTrue(json.loads(self.request("POST", "/api/stage/test", '{"item": "egg"}')[2])["ok"])
        self.assertFalse(json.loads(self.request("POST", "/api/stage/test", '{"item": "car"}')[2])["ok"])

    def test_other_sites_are_refused(self):
        for method, path in (("GET", "/api/stage/status"), ("POST", "/api/stage/link"),
                             ("POST", "/api/stage/test")):
            status, _, _ = self.request(method, path, "{}" if method == "POST" else None,
                                        {"Origin": EVIL})
            self.assertEqual(status, 403, path)


if __name__ == "__main__":
    unittest.main()
