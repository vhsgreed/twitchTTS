"""Tests for Twitch alerts: formatting, settings, and a full EventSub run.

The end-to-end tests run ``TwitchEvents`` against a fake Twitch served by
aiohttp on localhost: device sign-in, token validate and refresh, the
EventSub WebSocket (welcome, keepalive, notification, reconnect) and the
subscription API. No real Twitch traffic.
"""

import asyncio
import json
import os
import tempfile
import unittest
import uuid

import twitch_events as te

try:
    from aiohttp import web

    AIOHTTP = True
except ImportError:  # pragma: no cover
    AIOHTTP = False


def settings(**over):
    s = te.normalize_settings({"enabled": True})
    s.update(over)
    return s


class FormatTests(unittest.TestCase):
    def test_every_type_has_a_sample_that_speaks(self):
        s = settings()
        for key, sample in te.SAMPLE_EVENTS.items():
            alert = te.format_event(key, sample, s)
            self.assertIsNotNone(alert, key)
            self.assertTrue(alert.line, key)
            self.assertNotIn("{", alert.line, key)

    def test_follow_uses_spoken_name(self):
        alert = te.format_event("follow", {"user_name": "xx_dexter_420"}, settings())
        self.assertEqual(alert.line, "xx dexter just followed!")

    def test_gifted_sub_is_read_once_by_the_gift_event(self):
        self.assertIsNone(te.format_event("sub", {"user_name": "a", "is_gift": True}, settings()))
        one = te.format_event("gift", {"user_name": "Gifter", "total": 1}, settings())
        many = te.format_event("gift", {"user_name": "Gifter", "total": 5}, settings())
        self.assertEqual(one.line, "Gifter gifted a sub!")
        self.assertEqual(many.line, "Gifter gifted 5 subs!")

    def test_anonymous_gift_and_cheer(self):
        gift = te.format_event("gift", {"user_name": "x", "total": 3, "is_anonymous": True}, settings())
        self.assertTrue(gift.line.startswith("An anonymous gifter gifted 3 subs"))
        cheer = te.format_event("cheer", {"bits": 50, "is_anonymous": True, "message": "hi"}, settings())
        self.assertTrue(cheer.line.startswith("Anonymous cheered 50 bits"))

    def test_cheer_message_drops_cheermotes_and_respects_minimum(self):
        event = {"user_name": "Fan", "bits": 200, "message": "Cheer100 great run Kappa100 gg"}
        alert = te.format_event("cheer", event, settings())
        self.assertEqual(alert.message, "great run gg")
        self.assertIsNone(te.format_event("cheer", event, settings(min_bits=500)))

    def test_read_messages_off_keeps_the_line_only(self):
        alert = te.format_event("redeem", te.SAMPLE_EVENTS["redeem"], settings(read_messages=False))
        self.assertEqual(alert.message, "")
        self.assertIn("Hydrate", alert.line)

    def test_disabled_type_is_silent(self):
        s = settings()
        s["events"]["raid"] = False
        self.assertIsNone(te.format_event("raid", te.SAMPLE_EVENTS["raid"], s))

    def test_custom_template(self):
        s = te.normalize_settings({"templates": {"raid": "Raid from {user}, {viewers} people {not_a_field}"}})
        alert = te.format_event("raid", te.SAMPLE_EVENTS["raid"], s)
        self.assertEqual(alert.line, "Raid from test raider, 42 people {not_a_field}")

    def test_normalize_settings_survives_junk(self):
        s = te.normalize_settings({"events": "nope", "min_bits": "x", "templates": {"follow": 5}})
        self.assertEqual(set(s["events"]), set(te.EVENT_TYPES))
        self.assertEqual(s["min_bits"], 1)
        self.assertEqual(s["templates"], {})
        self.assertFalse(s["enabled"])

    def test_scopes_cover_every_type_that_needs_one(self):
        for spec in te.EVENT_TYPES.values():
            if spec.scope:
                self.assertIn(spec.scope, te.SCOPES)


class TokenStoreTests(unittest.TestCase):
    def test_round_trip_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = te.TokenStore(os.path.join(tmp, "sub", "twitch_auth.json"))
            self.assertIsNone(store.load())
            store.save({"access_token": "a", "login": "me"})
            self.assertEqual(store.load()["login"], "me")
            if os.name != "nt":
                self.assertEqual(os.stat(store.path).st_mode & 0o777, 0o600)
            store.clear()
            store.clear()
            self.assertIsNone(store.load())


class FakeTwitch:
    """Just enough of id.twitch.tv, api.twitch.tv and EventSub."""

    def __init__(self):
        self.valid_tokens = {}
        self.refresh_tokens = {}
        self.subscriptions = []
        self.sockets = []
        self.polls = 0
        self.approve_after = 2
        self.reconnect_once = False
        self.reject = {}
        self.port = None

    def token_pair(self):
        access, refresh = uuid.uuid4().hex, uuid.uuid4().hex
        self.valid_tokens[access] = True
        self.refresh_tokens[refresh] = True
        return {"access_token": access, "refresh_token": refresh, "expires_in": 14400,
                "scope": te.SCOPES, "token_type": "bearer"}

    async def device(self, request):
        form = await request.post()
        assert form["client_id"] == "cid"
        return web.json_response({"device_code": "dev", "user_code": "ABCD-EFGH",
                                  "verification_uri": "https://www.twitch.tv/activate?x",
                                  "interval": 1, "expires_in": 60})

    async def token(self, request):
        form = await request.post()
        if form["grant_type"] == "refresh_token":
            if self.refresh_tokens.pop(form["refresh_token"], None):
                return web.json_response(self.token_pair())
            return web.json_response({"status": 400, "message": "Invalid refresh token"}, status=400)
        self.polls += 1
        if self.polls < self.approve_after:
            return web.json_response({"status": 400, "message": "authorization_pending"}, status=400)
        return web.json_response(self.token_pair())

    async def validate(self, request):
        token = request.headers.get("Authorization", "").removeprefix("OAuth ")
        if not self.valid_tokens.get(token):
            return web.json_response({"status": 401, "message": "invalid access token"}, status=401)
        return web.json_response({"client_id": "cid", "login": "streamer", "user_id": "1234",
                                  "scopes": te.SCOPES, "expires_in": 14000})

    async def revoke(self, request):
        form = await request.post()
        self.valid_tokens.pop(form["token"], None)
        return web.Response()

    async def subscribe(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not self.valid_tokens.get(token) or request.headers.get("Client-Id") != "cid":
            return web.json_response({"status": 401, "message": "bad"}, status=401)
        body = await request.json()
        if body["type"] in self.reject:
            status = self.reject[body["type"]]
            return web.json_response({"status": status, "message": "subscription missing proper authorization"},
                                     status=status)
        self.subscriptions.append(body)
        return web.json_response({"data": [{"id": uuid.uuid4().hex, "cost": 0}]}, status=202)

    async def ws(self, request):
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        self.sockets.append(sock)
        session_id = uuid.uuid4().hex
        await sock.send_json({"metadata": {"message_type": "session_welcome", "message_id": "w"},
                              "payload": {"session": {"id": session_id, "keepalive_timeout_seconds": 10}}})
        async for _msg in sock:
            pass
        return sock

    async def notify(self, sub_type, event, message_id=None, sock=None):
        sock = sock or self.sockets[-1]
        await sock.send_json({
            "metadata": {"message_type": "notification", "message_id": message_id or uuid.uuid4().hex,
                         "subscription_type": sub_type, "subscription_version": "1"},
            "payload": {"subscription": {"type": sub_type}, "event": event},
        })

    def app(self):
        app = web.Application()
        app.router.add_post("/oauth2/device", self.device)
        app.router.add_post("/oauth2/token", self.token)
        app.router.add_get("/oauth2/validate", self.validate)
        app.router.add_post("/oauth2/revoke", self.revoke)
        app.router.add_post("/helix/eventsub/subscriptions", self.subscribe)
        app.router.add_get("/ws", self.ws)
        return app


async def wait_for(predicate, timeout=8.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.02)


@unittest.skipUnless(AIOHTTP, "aiohttp not installed")
class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeTwitch()
        self.runner = web.AppRunner(self.fake.app())
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        self.saved_urls = (te.ID_URL, te.API_URL, te.EVENTSUB_URL)
        te.ID_URL, te.API_URL, te.EVENTSUB_URL = base, base, f"ws://127.0.0.1:{port}/ws"
        self.tmp = tempfile.TemporaryDirectory()
        self.store = te.TokenStore(os.path.join(self.tmp.name, "twitch_auth.json"))
        self.alerts = []
        self.logs = []
        self.client = te.TwitchEvents(
            self.store, self.alerts.append, lambda m, level="info": self.logs.append(m),
            client_id="cid", settings={"enabled": True},
        )
        self.task = asyncio.ensure_future(self.client.run())

    async def asyncTearDown(self):
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        await self.runner.cleanup()
        te.ID_URL, te.API_URL, te.EVENTSUB_URL = self.saved_urls
        self.tmp.cleanup()

    async def sign_in(self):
        await wait_for(lambda: self.client.state == "signed_out")
        code = await self.client.begin_login()
        self.assertEqual(code["user_code"], "ABCD-EFGH")
        self.assertEqual(self.client.status()["pending"]["user_code"], "ABCD-EFGH")
        await wait_for(lambda: self.client.state == "connected")

    async def test_sign_in_subscribe_and_speak(self):
        await self.sign_in()
        self.assertEqual(self.store.load()["login"], "streamer")
        self.assertIsNone(self.client.status()["pending"])
        types = {s["type"] for s in self.fake.subscriptions}
        self.assertEqual(types, {spec.subscription for spec in te.EVENT_TYPES.values()})
        raid = next(s for s in self.fake.subscriptions if s["type"] == "channel.raid")
        self.assertEqual(raid["condition"], {"to_broadcaster_user_id": "1234"})
        follow = next(s for s in self.fake.subscriptions if s["type"] == "channel.follow")
        self.assertEqual(follow["condition"]["moderator_user_id"], "1234")
        self.assertEqual(follow["version"], "2")

        await self.fake.notify("channel.follow", {"user_name": "NewFan"}, message_id="m1")
        await self.fake.notify("channel.follow", {"user_name": "NewFan"}, message_id="m1")  # duplicate
        await self.fake.notify("channel.cheer", {"user_name": "Fan", "bits": 100,
                                                 "message": "Cheer100 hello"})
        await wait_for(lambda: len(self.alerts) >= 2)
        await asyncio.sleep(0.1)
        self.assertEqual([a.kind for a in self.alerts], ["follow", "cheer"])
        self.assertEqual(self.alerts[1].message, "hello")
        self.assertEqual(self.client.subscribed_now(), list(te.EVENT_TYPES))

    async def test_session_reconnect_keeps_events_flowing(self):
        await self.sign_in()
        old = self.fake.sockets[-1]
        subs_before = len(self.fake.subscriptions)
        await old.send_json({"metadata": {"message_type": "session_reconnect"},
                             "payload": {"session": {"reconnect_url": te.EVENTSUB_URL}}})
        await wait_for(lambda: len(self.fake.sockets) == 2 and old.closed)
        await self.fake.notify("channel.raid", {"from_broadcaster_user_name": "Pal", "viewers": 9})
        await wait_for(lambda: self.alerts)
        self.assertEqual(self.alerts[0].line, "Pal is raiding with 9 viewers!")
        self.assertEqual(len(self.fake.subscriptions), subs_before)  # carried over

    async def test_expired_token_is_refreshed(self):
        await self.sign_in()
        saved = self.store.load()
        self.fake.valid_tokens[saved["access_token"]] = False
        await self.fake.sockets[-1].close()  # drop: the client reconnects
        await wait_for(lambda: self.store.load()["access_token"] != saved["access_token"]
                       and self.client.state == "connected", timeout=12)

    async def test_disable_and_logout(self):
        await self.sign_in()
        self.client.configure({"enabled": False})
        await wait_for(lambda: self.client.state == "off")
        self.assertEqual(self.client.subscribed_now(), [])
        self.client.configure({"enabled": True})
        await wait_for(lambda: self.client.state == "connected")
        await self.client.logout()
        await wait_for(lambda: self.client.state == "signed_out")
        self.assertIsNone(self.store.load())

    async def test_only_enabled_types_are_subscribed(self):
        events = {key: key == "raid" for key in te.EVENT_TYPES}
        self.client.configure({"enabled": True, "events": events})
        await self.sign_in()
        self.assertEqual([s["type"] for s in self.fake.subscriptions], ["channel.raid"])

    async def test_status_shows_last_event_and_why_it_was_quiet(self):
        await self.sign_in()
        status = self.client.status()
        self.assertGreater(status["connected_at"], 0)
        self.assertIsNone(status["last_event"])
        self.client.settings["min_bits"] = 500
        await self.fake.notify("channel.cheer", {"user_name": "Fan", "bits": 100, "message": "hi"})
        await wait_for(lambda: self.client.last_event is not None)
        last = self.client.status()["last_event"]
        self.assertEqual((last["kind"], last["read"]), ("cheer", False))
        self.assertIn("minimum", last["why"])
        self.assertTrue(any("not read" in line for line in self.logs))
        await self.fake.notify("channel.follow", {"user_name": "NewFan"})
        await wait_for(lambda: self.alerts)
        self.assertEqual(self.client.status()["last_event"]["kind"], "follow")
        self.assertTrue(self.client.status()["last_event"]["read"])

    async def test_refused_type_is_reported_and_the_rest_still_work(self):
        self.fake.reject["channel.follow"] = 403
        await self.sign_in()
        problems = self.client.status()["problems"]
        self.assertEqual(list(problems), ["follow"])
        self.assertIn("403", problems["follow"])
        self.assertNotIn("follow", self.client.subscribed_now())
        self.assertIn("raid", self.client.subscribed_now())

    async def test_no_client_id_explains(self):
        self.client.client_id = ""
        with self.assertRaises(te.TwitchError) as ctx:
            await self.client.begin_login()
        self.assertIn("client ID", str(ctx.exception))


class AppWiringTests(unittest.TestCase):
    """How app.py speaks alerts and keeps chat from reading them twice."""

    def setUp(self):
        import queue
        from unittest import mock

        import app

        self.app = app
        self.saved = (app.speech_queue, app.audio_enabled, app.twitch_alerts.state,
                      list(app.twitch_alerts._subscribed))
        app.speech_queue = queue.Queue(maxsize=4)
        app.audio_enabled = True
        patcher = mock.patch.object(app, "app_log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        app = self.app
        (app.speech_queue, app.audio_enabled, app.twitch_alerts.state,
         app.twitch_alerts._subscribed) = self.saved

    def test_alert_is_queued_as_alert_with_its_message(self):
        alert = te.format_event("resub", te.SAMPLE_EVENTS["resub"], settings())
        self.app.on_twitch_alert(alert)
        user, text, _voice, first, is_alert = self.app.speech_queue.get_nowait()
        self.assertEqual(user, "test_subscriber")
        self.assertEqual(text, "test subscriber resubscribed for 12 months! "
                               "a whole year already, love the streams")
        self.assertFalse(first)
        self.assertTrue(is_alert)

    def test_long_viewer_message_is_trimmed_not_dropped(self):
        alert = te.Alert("cheer", "Fan", "Fan cheered 100 bits!", "word " * 200)
        text = self.app.alert_speech(alert)
        self.assertTrue(text.startswith("Fan cheered 100 bits! word"))
        self.assertLessEqual(len(text), len(alert.line) + 1 + self.app.MAX_CHARS)

    def test_chat_copy_of_a_cheer_or_redeem_is_skipped_only_while_subscribed(self):
        alerts = self.app.twitch_alerts
        cheer_tags = {"bits": "100"}
        reward_tags = {"custom-reward-id": "abc"}
        alerts.state, alerts._subscribed = "off", []
        self.assertFalse(self.app.read_by_alerts(cheer_tags))
        alerts.state, alerts._subscribed = "connected", ["cheer"]
        self.assertTrue(self.app.read_by_alerts(cheer_tags))
        self.assertFalse(self.app.read_by_alerts(reward_tags))
        self.assertFalse(self.app.read_by_alerts({}))
        alerts._subscribed = ["cheer", "redeem"]
        self.assertTrue(self.app.read_by_alerts(reward_tags))


if __name__ == "__main__":
    unittest.main()
