"""Recovery after sleep, hibernate and unlock: wake detection, the Twitch
link watchdog, and the audio player's stalled-device reset."""

import asyncio
import threading
import time
import unittest
from unittest import mock

import app
import audio
import power_events


class ResumeWatcherTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.now = 1000.0
        self.watcher = power_events.ResumeWatcher(
            lambda kind, detail: self.calls.append((kind, detail)),
            clock=lambda: self.now,
        )

    def test_normal_ticks_do_not_fire(self):
        last = self.now
        for _ in range(10):
            self.now += power_events.TICK_SECONDS + 1
            last = self.watcher.check_clock(last)
        self.assertEqual(self.calls, [])

    def test_clock_jump_fires_resume(self):
        last = self.now
        self.now += 3600
        self.watcher.check_clock(last)
        self.assertEqual(len(self.calls), 1)
        kind, detail = self.calls[0]
        self.assertEqual(kind, power_events.RESUME)
        self.assertIn("60 min", detail)

    def test_signals_for_one_wake_up_are_merged(self):
        self.assertTrue(self.watcher.fire(power_events.RESUME, "Windows resumed from sleep"))
        self.assertFalse(self.watcher.fire(power_events.RESUME, "computer was asleep"))
        self.assertFalse(self.watcher.fire(power_events.UNLOCK, "Windows session unlocked"))
        self.assertEqual(len(self.calls), 1)

    def test_unlock_does_not_hide_a_resume(self):
        self.watcher.fire(power_events.UNLOCK, "Windows session unlocked")
        self.watcher.fire(power_events.RESUME, "Windows resumed from sleep")
        self.assertEqual([k for k, _ in self.calls], [power_events.UNLOCK, power_events.RESUME])

    def test_failing_callback_does_not_raise(self):
        watcher = power_events.ResumeWatcher(mock.Mock(side_effect=RuntimeError("boom")))
        self.assertTrue(watcher.fire(power_events.RESUME, "x"))

    def test_windows_messages_are_classified(self):
        pe = power_events
        self.assertEqual(pe.classify_message(pe.WM_POWERBROADCAST, pe.PBT_APMRESUMEAUTOMATIC)[0], pe.RESUME)
        self.assertEqual(pe.classify_message(pe.WM_POWERBROADCAST, pe.PBT_APMRESUMESUSPEND)[0], pe.RESUME)
        self.assertIsNone(pe.classify_message(pe.WM_POWERBROADCAST, 0x4))  # PBT_APMSUSPEND
        self.assertEqual(pe.classify_message(pe.WM_WTSSESSION_CHANGE, pe.WTS_SESSION_UNLOCK)[0], pe.UNLOCK)
        self.assertIsNone(pe.classify_message(pe.WM_WTSSESSION_CHANGE, 0x7))  # WTS_SESSION_LOCK
        self.assertIsNone(pe.classify_message(0x0001, 0))


class IrcWatchdogTests(unittest.TestCase):
    """Runs the real listener against a local server on 127.0.0.1."""

    def setUp(self):
        patches = {
            "IRC_POLL_SECONDS": 0.05,
            "IRC_IDLE_SECONDS": 0.2,
            "IRC_PONG_SECONDS": 0.2,
            "IRC_RETRY_SECONDS": 0.05,
            "TWITCH_CHANNEL": "testchannel",
            "IRC_HOST": "127.0.0.1",
        }
        for name, value in patches.items():
            patcher = mock.patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.logs = []
        log_patch = mock.patch.object(app, "app_log", lambda m, level="info": self.logs.append(m))
        log_patch.start()
        self.addCleanup(log_patch.stop)

    def _run(self, answer_ping, scenario):
        """Serve IRC; ``scenario(state)`` drives the test and returns when done."""
        state = {"connections": 0, "received": []}

        async def handle(reader, writer):
            state["connections"] += 1
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    text = line.decode().strip()
                    state["received"].append(text)
                    if answer_ping and text.startswith("PING"):
                        writer.write(b":tmi.twitch.tv PONG tmi.twitch.tv :tmi.twitch.tv\r\n")
                        await writer.drain()
            except ConnectionError:
                pass
            finally:
                writer.close()

        async def main():
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            with mock.patch.object(app, "IRC_PORT", port):
                listener = asyncio.create_task(app.twitch_listener())
                try:
                    await asyncio.wait_for(scenario(state), timeout=10)
                finally:
                    listener.cancel()
                    try:
                        await listener
                    except asyncio.CancelledError:
                        pass
                    server.close()
                    await server.wait_closed()

        asyncio.run(main())
        return state

    def test_silent_link_is_dropped_and_reopened(self):
        # A half-open socket after sleep: bytes go out, nothing ever comes back.
        async def scenario(state):
            while state["connections"] < 2:
                await asyncio.sleep(0.02)

        state = self._run(answer_ping=False, scenario=scenario)
        self.assertIn("PING :tmi.twitch.tv", state["received"])
        self.assertTrue(any("no reply from Twitch" in m for m in self.logs), self.logs)

    def test_answered_pings_keep_the_link(self):
        async def scenario(state):
            await asyncio.sleep(1.0)  # five idle periods

        state = self._run(answer_ping=True, scenario=scenario)
        self.assertEqual(state["connections"], 1)
        self.assertGreaterEqual(state["received"].count("PING :tmi.twitch.tv"), 2)

    def test_resume_drops_the_link_at_once(self):
        with mock.patch.object(app, "IRC_IDLE_SECONDS", 60), mock.patch.object(app, "audio_player", None):
            async def scenario(state):
                while state["connections"] < 1 or app.irc_link["writer"] is None:
                    await asyncio.sleep(0.02)
                app.main_loop = asyncio.get_running_loop()
                try:
                    app.on_system_resume(power_events.RESUME, "computer was asleep for about 2 h 0 min")
                    while state["connections"] < 2:
                        await asyncio.sleep(0.02)
                finally:
                    app.main_loop = None

            self._run(answer_ping=True, scenario=scenario)
        self.assertTrue(any(m.startswith("Woke up") for m in self.logs), self.logs)

    def test_unlock_checks_the_link_with_a_ping(self):
        with mock.patch.object(app, "IRC_IDLE_SECONDS", 60), mock.patch.object(app, "audio_player", None):
            async def scenario(state):
                while app.irc_link["writer"] is None:
                    await asyncio.sleep(0.02)
                app.main_loop = asyncio.get_running_loop()
                try:
                    app.on_system_resume(power_events.UNLOCK, "Windows session unlocked")
                    while "PING :tmi.twitch.tv" not in state["received"]:
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(0.4)  # longer than IRC_PONG_SECONDS
                finally:
                    app.main_loop = None

            state = self._run(answer_ping=True, scenario=scenario)
        self.assertEqual(state["connections"], 1)


class FakeChannel:
    def __init__(self, busy_forever):
        self.busy_forever = busy_forever
        self.started = time.monotonic()
        self.stopped = False

    def get_busy(self):
        if self.stopped:
            return False
        return self.busy_forever or time.monotonic() - self.started < 0.05

    def stop(self):
        self.stopped = True

    def set_volume(self, _v):
        pass


class AudioResetTests(unittest.TestCase):
    def setUp(self):
        self.inits = 0
        self.channels = []
        self.stall_next = [True]  # the first clip stalls, like a lost device
        mixer = audio.pygame.mixer

        def make_sound(buffer=None):
            sound = mock.Mock()
            sound.get_length.return_value = 0.05

            def play():
                channel = FakeChannel(self.stall_next.pop(0) if self.stall_next else False)
                self.channels.append(channel)
                return channel

            sound.play.side_effect = play
            return sound

        def init():
            self.inits += 1

        for target, name, value in (
            (mixer, "Sound", make_sound),
            (mixer, "init", init),
            (mixer, "quit", lambda: None),
            (mixer, "pre_init", lambda **_kw: None),
            (audio, "_mp3_to_pcm", lambda b: b),
            (audio, "PLAYBACK_SLACK_SECONDS", 0.1),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _player(self, before_start=None):
        logs = []
        player = audio.AudioPlayer(log=logs.append)
        if before_start:
            before_start(player)
        player.start()
        self.addCleanup(lambda: (player._stop_event.set(), player._thread.join(2)))
        return player, logs

    def _wait(self, cond):
        deadline = time.monotonic() + 3
        while not cond() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(cond())

    def test_stalled_clip_reopens_the_device_and_plays_again(self):
        player, logs = self._player()
        player.play(b"clip")
        self._wait(lambda: len(self.channels) == 2 and not self.channels[1].get_busy())
        self.assertEqual(self.inits, 1)
        self.assertTrue(self.channels[0].stopped)
        self.assertTrue(any("stalled" in m for m in logs))

    def test_requested_reset_reopens_between_clips(self):
        self.stall_next.clear()
        player, _ = self._player()
        player.request_reset()
        self._wait(lambda: self.inits == 1)
        player.play(b"clip")
        self._wait(lambda: len(self.channels) == 1)

    def test_missing_device_keeps_clips_until_it_returns(self):
        self.stall_next.clear()
        attempts = []

        def failing_init():
            attempts.append(1)
            if len(attempts) < 2:
                raise audio.pygame.error("no audio device")
            self.inits += 1

        with mock.patch.object(audio.pygame.mixer, "init", failing_init), \
                mock.patch.object(audio, "REOPEN_RETRY_SECONDS", 0.05):
            # Queue the clip before the worker runs, so it must wait for the device.
            player, logs = self._player(lambda p: (p.request_reset(), p.play(b"clip")))
            self._wait(lambda: len(self.channels) == 1)
        self.assertEqual(len(attempts), 2)
        self.assertTrue(any("not available" in m for m in logs))
        self.assertTrue(any("is back" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
