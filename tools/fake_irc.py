"""Fake Twitch IRC server for local end-to-end and leak tests.

Two ports:

* ``--port`` speaks just enough IRC: it accepts CAP/NICK/JOIN, answers PING,
  and records every line the app sends so tests can assert on them.
* ``--control-port`` takes plain-text commands from the test driver:

    say <nick> <text>   send a PRIVMSG from <nick> to the joined channel
    sayraw <nick> <raw> send a PRIVMSG whose trailing text is <raw> verbatim
    raw <line>          send <line> verbatim (already "\\r\\n"-free)
    quit                close all chat connections (simulates a dropped link)
    lines               reply with the lines received from the app

Run it standalone:  python tools/fake_irc.py --port 16667 --control-port 16669
"""

from __future__ import annotations

import argparse
import asyncio

CONTROL_HELP = __doc__


class FakeIrc:
    def __init__(self) -> None:
        self.clients: set[asyncio.StreamWriter] = set()
        self.received: list[str] = []
        self.channel = "#testchannel"

    async def handle_chat(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                self.received.append(text)
                print(f"<< {text}", flush=True)
                if text.startswith("JOIN "):
                    self.channel = text.split(" ", 1)[1].strip() or self.channel
                    await self.send(f":tmi.twitch.tv 001 justinfan12345 :Welcome, GLHF!")
                elif text.startswith("PING"):
                    await self.send("PONG :tmi.twitch.tv")
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self.clients.discard(writer)
            writer.close()

    async def send(self, line: str) -> None:
        data = (line + "\r\n").encode("utf-8")
        for writer in list(self.clients):
            try:
                writer.write(data)
                await writer.drain()
            except (ConnectionError, RuntimeError):
                self.clients.discard(writer)

    async def say(self, nick: str, text: str) -> None:
        tags = f"@display-name={nick};id=1;mod=0;subscriber=0"
        await self.send(f"{tags} :{nick}!{nick}@tmi.twitch.tv PRIVMSG {self.channel} :{text}")

    async def handle_control(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                command = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if command.startswith("say "):
                    _, nick, text = command.split(" ", 2)
                    await self.say(nick, text)
                elif command.startswith("sayraw "):
                    _, nick, text = command.split(" ", 2)
                    await self.say(nick, text.replace("\\r", "\r").replace("\\n", "\n"))
                elif command.startswith("raw "):
                    await self.send(command[4:].replace("\\r", "\r").replace("\\n", "\n"))
                elif command == "lines":
                    writer.write(("\n".join(self.received) + "\n").encode("utf-8"))
                    await writer.drain()
                elif command == "quit":
                    for client in list(self.clients):
                        client.close()
                    self.clients.clear()
                writer.write(b"ok\n")
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()


async def serve(port: int, control_port: int) -> tuple[FakeIrc, list[asyncio.AbstractServer]]:
    fake = FakeIrc()
    chat = await asyncio.start_server(fake.handle_chat, "127.0.0.1", port)
    control = await asyncio.start_server(fake.handle_control, "127.0.0.1", control_port)
    print(f"fake IRC on 127.0.0.1:{port}, control on 127.0.0.1:{control_port}", flush=True)
    return fake, [chat, control]


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Fake Twitch IRC for twitchTTS tests")
    parser.add_argument("--port", type=int, default=16667)
    parser.add_argument("--control-port", type=int, default=16669)
    args = parser.parse_args()
    fake, servers = await serve(args.port, args.control_port)
    async with servers[0], servers[1]:
        await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
