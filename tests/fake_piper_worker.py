"""A Piper helper with a fake model, for tests of the helper protocol.

Speaks "crash" by exiting, "hang" by sleeping, "boom" by raising, and
anything else by returning a small WAV-like payload.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import piper_engine  # noqa: E402


def fake_voice(name):
    return name


def fake_synthesize(text, voice):
    if text == "crash":
        os._exit(3)
    if text == "hang":
        time.sleep(60)
    if text == "boom":
        raise RuntimeError("model exploded")
    print("noise a library might print")  # must not corrupt replies
    return b"RIFF" + b"\0" * 60 + f"{voice}:{text}:{os.getpid()}".encode()


piper_engine._voice = fake_voice
piper_engine._synthesize_here = fake_synthesize
piper_engine.worker_main()
