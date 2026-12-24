"""Play synthesized MP3 bytes on the host machine with pygame.

``pygame-ce`` (imported as ``pygame``) is used so the engine is
self-contained — no external player binary is required. pygame's
``Sound()`` cannot decode MP3 from a buffer (it plays static noise), so
MP3 bytes are decoded with ``miniaudio`` and re-wrapped as WAV before
being handed to pygame. If pygame is missing or no audio device is
available, :func:`init_player` returns ``None`` and the application falls
back to browser-based playback.
"""

from __future__ import annotations

import array
import io
import os
import queue
import threading
import time
import wave
from typing import Callable

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import miniaudio  # noqa: E402
import pygame  # noqa: E402

from memtrim import trim_heap  # noqa: E402

MIXER_FREQUENCY = 44100
MIXER_SIZE = -16
MIXER_CHANNELS = 1

# pygame's mixer emits a short noise burst (~40-50 ms, near full scale)
# whenever a Channel starts playing, regardless of the buffer contents
# (measured: an all-silence WAV still "plays" a 0.7-amplitude burst at
# start). The channel is kept at volume 0 for this window and then faded
# in, so the burst never reaches the speakers. edge-tts clips start with
# 120-140 ms of silence, but Piper speaks after ~40 ms, so the guard cut the
# first syllable ("hello" -> "llo"). _pad_lead() therefore guarantees
# MIN_LEAD_MS of silence before speech, padding only clips that lack it.
BURST_GUARD_MS = 80
MIN_LEAD_MS = BURST_GUARD_MS + 40
SILENCE_LEVEL = 330  # ~1% of full scale; quieter samples count as silence

# After sleep or hibernate the device under pygame's mixer can vanish while
# the mixer still reports the channel as busy, so waiting on get_busy() alone
# hung the player for good. A clip that is still "playing" this long after
# its own length means the device is gone: the mixer is reopened.
PLAYBACK_SLACK_SECONDS = 3.0
# How long to wait between tries when the audio device cannot be reopened.
REOPEN_RETRY_SECONDS = 2.0


def _pad_lead(data: array.array, sample_rate: int, channels: int) -> array.array:
    """Prepend silence so speech starts at least MIN_LEAD_MS into the clip."""
    first = next((i for i, x in enumerate(data) if abs(x) > SILENCE_LEVEL), len(data))
    lead = first // channels
    need = int(sample_rate * MIN_LEAD_MS / 1000) - lead
    if need <= 0:
        return data
    return array.array("h", bytes(2 * need * channels)) + data


def _apply_fades(pcm: bytes, sample_rate: int, channels: int) -> bytes:
    """Fade the first/last 5 ms of PCM to silence.

    Decoded MP3 streams often start with a tiny discontinuity (encoder delay
    / padding) that pygame plays back as an audible click or pop at the
    start of each message. A 5 ms linear ramp is inaudible on speech but
    removes the click. Same treatment at the end avoids end-of-message pops.
    """
    fade_frames = max(1, int(sample_rate * 0.005))
    if isinstance(pcm, array.array):
        data = pcm  # miniaudio already returns a signed-16 array
    else:
        data = array.array("h")
        data.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    n_frames = len(data) // channels
    if n_frames == 0:
        return pcm

    for frame in range(min(fade_frames, n_frames)):
        gain = frame / fade_frames
        for c in range(channels):
            data[frame * channels + c] = int(data[frame * channels + c] * gain)

    for frame in range(max(0, n_frames - fade_frames), n_frames):
        gain = (n_frames - 1 - frame) / fade_frames
        for c in range(channels):
            data[frame * channels + c] = int(data[frame * channels + c] * gain)

    return data.tobytes()


def _mp3_to_pcm(mp3_bytes: bytes) -> bytes:
    """Decode MP3 bytes to raw signed-16 PCM in the mixer's actual format.

    ``pygame.mixer.Sound(buffer=...)`` takes *raw samples* in the mixer's
    format, not a file. Handing it a WAV container made the 44-byte header
    play as a noise burst, and any rate/channel mismatch between the decoded
    audio and the mixer changed the pitch (stereo PCM on a mono mixer plays
    an octave low). Decoding to the mixer's own rate and channel count fixes
    both. A short fade-in/out is applied to avoid clicks at boundaries.
    """
    init = pygame.mixer.get_init()
    rate, channels = (init[0], init[2]) if init else (MIXER_FREQUENCY, MIXER_CHANNELS)
    decoded = miniaudio.decode(
        mp3_bytes,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=channels,
        sample_rate=rate,
    )
    samples = _pad_lead(decoded.samples, decoded.sample_rate, decoded.nchannels)
    return _apply_fades(samples, decoded.sample_rate, decoded.nchannels)


class AudioPlayer:
    """Sequential MP3 player backed by pygame.mixer.

    Playback runs on a dedicated worker thread so callers can hand over MP3
    bytes without blocking. Volume and mute changes apply live to whatever
    sound is currently playing.
    """

    def __init__(
        self,
        volume: float = 0.8,
        muted: bool = False,
        queue_size: int = 50,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self._log = log or (lambda _message: None)
        self._reset_requested = threading.Event()
        self._reopen_failed = False
        self._queue: queue.Queue[tuple[bytes, bool]] = queue.Queue(maxsize=max(1, int(queue_size)))
        # Called on the worker thread as on_clip(playing, tag) around each clip.
        self.on_clip: Callable[[bool, bool], None] | None = None
        self._volume = max(0.0, min(1.0, volume))
        self._muted = bool(muted)
        self._current_sound: pygame.mixer.Sound | None = None
        self._current_channel: pygame.mixer.Channel | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Begin the playback worker thread."""
        if self._thread is not None:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._worker, name="audio-player", daemon=True
        )
        self._thread.start()

    def play(self, mp3_bytes: bytes, tag: bool = False) -> bool:
        """Queue MP3 bytes for playback; returns False when the queue is full.

        ``tag`` is handed back to ``on_clip`` when the clip plays.
        """
        try:
            self._queue.put_nowait((mp3_bytes, tag))
            return True
        except queue.Full:
            return False

    def skip(self) -> None:
        """Stop the sound that is currently playing."""
        if self._current_channel is not None:
            self._current_channel.stop()

    def clear(self) -> None:
        """Stop playback and drop any queued sounds."""
        self.skip()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def request_reset(self) -> None:
        """Reopen the audio device before the next clip (after sleep/unlock).

        The worker thread does the reopen between clips, so a clip that is
        playing is not cut off by a reset that turns out to be unneeded.
        """
        self._reset_requested.set()

    def set_volume(self, volume: float) -> None:
        """Set the playback volume (0.0–1.0), applied live."""
        self._volume = max(0.0, min(1.0, volume))
        self._apply_volume()

    def set_muted(self, muted: bool) -> None:
        """Mute or unmute the currently playing and future sounds."""
        self._muted = bool(muted)
        self._apply_volume()

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def volume(self) -> float:
        return self._volume

    @property
    def pending(self) -> int:
        """Number of MP3 blobs waiting in the playback queue."""
        return self._queue.qsize()

    def shutdown(self) -> None:
        """Drop queued audio, stop playback, and release the mixer."""
        self.clear()
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        pygame.mixer.quit()

    def _apply_volume(self) -> None:
        effective = 0.0 if self._muted else self._volume
        if self._current_sound is not None:
            self._current_sound.set_volume(effective)

    def _reopen_mixer(self) -> bool:
        """Close and reopen pygame's mixer; False while no device is available."""
        self._reset_requested.clear()
        try:
            pygame.mixer.quit()
        except pygame.error:
            pass
        try:
            pygame.mixer.pre_init(
                frequency=MIXER_FREQUENCY, size=MIXER_SIZE, channels=MIXER_CHANNELS
            )
            pygame.mixer.init()
        except (pygame.error, OSError) as exc:
            if not self._reopen_failed:
                self._log(f"Audio device not available yet ({exc}); retrying")
            self._reopen_failed = True
            self._reset_requested.set()
            return False
        if self._reopen_failed:
            self._log("Audio device is back")
        self._reopen_failed = False
        return True

    def _worker(self) -> None:
        while not self._stop_event.is_set():
            if self._reset_requested.is_set() and not self._reopen_mixer():
                # Keep queued clips until the device is back.
                self._stop_event.wait(REOPEN_RETRY_SECONDS)
                continue
            try:
                mp3_bytes, tag = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue

            self._notify(True, tag)
            if self._play_clip(mp3_bytes) is False:
                # The device died under the clip: reopen it and play it again
                # once, so the message that was cut off is still heard.
                self._log("Audio output stalled; reopening the audio device")
                if self._reopen_mixer():
                    self._play_clip(mp3_bytes)
            self._notify(False, tag)
            # The clip's decoded PCM (a few MB) is freed by now: give the
            # pages back to the OS.
            trim_heap()

    def _notify(self, playing: bool, tag: bool) -> None:
        if self.on_clip is None:
            return
        try:
            self.on_clip(playing, tag)
        except Exception as exc:  # noqa: BLE001 - never stop playback
            self._log(f"Clip listener failed: {exc}")

    def _play_clip(self, mp3_bytes: bytes) -> bool | None:
        """Play one clip to the end; False when the device stalled mid-clip.

        Returns None when the clip was dropped (undecodable) or stopped.
        """
        try:
            sound = pygame.mixer.Sound(buffer=_mp3_to_pcm(mp3_bytes))
        except (pygame.error, miniaudio.MiniaudioError, OSError):
            # Un-decodable or truncated MP3 from a failed synthesis, or the
            # mixer is closed; drop it.
            return None

        stalled = False
        self._current_sound = sound
        try:
            sound.set_volume(0.0 if self._muted else self._volume)
            self._current_channel = sound.play()

            if self._current_channel is not None:
                # Swallow pygame's start-of-playback noise burst.
                self._current_channel.set_volume(0.0)
                threading.Thread(target=self._ramp_channel, daemon=True).start()
                deadline = time.monotonic() + sound.get_length() + PLAYBACK_SLACK_SECONDS
                while self._current_channel.get_busy():
                    if self._stop_event.wait(0.05):
                        self._current_channel.stop()
                        break
                    if time.monotonic() > deadline:
                        self._current_channel.stop()
                        stalled = True
                        break
        except pygame.error:
            stalled = True
        finally:
            self._current_sound = None
            self._current_channel = None
        return False if stalled else True

    def _ramp_channel(self) -> None:
        """Restore the channel volume after the burst-guard window."""
        time.sleep(BURST_GUARD_MS / 1000.0)
        try:
            if self._current_channel is not None:
                self._current_channel.set_volume(1.0)
        except pygame.error:
            pass


def init_player(
    volume: float = 0.8,
    muted: bool = False,
    queue_size: int = 50,
    log: Callable[[str], None] | None = None,
) -> AudioPlayer | None:
    """Create and start an :class:`AudioPlayer`, or ``None`` when unavailable."""
    try:
        pygame.mixer.pre_init(
            frequency=MIXER_FREQUENCY, size=MIXER_SIZE, channels=MIXER_CHANNELS
        )
        pygame.mixer.init()
    except (pygame.error, OSError):
        return None
    player = AudioPlayer(volume=volume, muted=muted, queue_size=queue_size, log=log)
    player.start()
    return player
