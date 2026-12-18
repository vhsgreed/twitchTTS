"""Run the engine (``app.py``) on a thread of the desktop app's own process.

The desktop app used to start the engine as a second Python process. Each
Python process carries its own interpreter and its own copy of every shared
module, so running both in one process saves that second copy (about
10-25 MB) and one process in the task manager.

The window still talks to the engine over its loopback HTTP API and SSE
stream, exactly as a browser page does, so nothing about the API changes.

``app`` reads ``config.json`` into module globals when it is imported.
"Save & Restart" therefore stops the engine, releases its ports and audio
device (``app.shutdown()``), and imports ``app`` afresh. Heavy shared
modules (edge-tts, Piper, pygame) stay imported and are not loaded twice.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import threading
import traceback
from typing import Callable


class EngineHost:
    """Start, stop and restart the engine on a background thread."""

    def __init__(self, log: Callable[[str], None] = print) -> None:
        self._log = log
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._started = threading.Event()
        self.module = None  # the running app module, once imported

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running:
                return
            self._started.clear()
            self._thread = threading.Thread(target=self._run, name="engine", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 10.0) -> bool:
        """Stop the engine and release its ports. True when it has ended."""
        # A stop right after start(): wait until there is a loop to stop.
        self._started.wait(timeout)
        with self._lock:
            thread, loop, task = self._thread, self._loop, self._task
        if thread is None:
            return True
        if loop is not None and task is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._cancel, task)
            except RuntimeError:
                pass  # loop closed meanwhile: the thread is already ending
        thread.join(timeout)
        return not thread.is_alive()

    def restart(self, timeout: float = 10.0) -> bool:
        """Stop, then start with the saved config. False if it would not stop."""
        if not self.stop(timeout):
            self._log("[engine did not stop in time; restart skipped]")
            return False
        self.start()
        return True

    # ------------------------------------------------------------ internals
    def _cancel(self, task: asyncio.Task) -> None:
        """Event loop only. Hang up stream clients, then cancel main().

        Closing the SSE server waits for its open connections (Python 3.12+),
        and the window's own event stream never hangs up by itself.
        """
        app = self.module
        for writer in list(getattr(app, "connected_clients", ())):
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
        task.cancel()

    def _import_app(self):
        # A fresh import re-reads config.json into the module's globals.
        sys.modules.pop("app", None)
        importlib.invalidate_caches()
        return importlib.import_module("app")

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        app = None
        try:
            asyncio.set_event_loop(loop)
            app = self.module = self._import_app()
            task = loop.create_task(app.main(argv=[], console=False))
            with self._lock:
                self._loop, self._task = loop, task
            self._started.set()
            try:
                loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass  # stop() or restart()
        except SystemExit:
            pass
        except BaseException:  # noqa: BLE001 - show the crash in the log pane
            for line in traceback.format_exc().rstrip().splitlines():
                self._log(line)
        finally:
            self._started.set()
            try:
                _cancel_pending(loop)
            finally:
                if app is not None:
                    try:
                        app.shutdown()
                    except Exception:  # noqa: BLE001
                        for line in traceback.format_exc().rstrip().splitlines():
                            self._log(line)
                asyncio.set_event_loop(None)
                loop.close()
                with self._lock:
                    self._loop = self._task = None
            self._log("[engine exited]")


def _cancel_pending(loop: asyncio.AbstractEventLoop) -> None:
    """Cancel leftover tasks (SSE clients, broadcasts) and let them finish."""
    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
    loop.run_until_complete(loop.shutdown_asyncgens())
