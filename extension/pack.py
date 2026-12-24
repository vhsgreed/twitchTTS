"""Make the zip to upload under Asset Hosting in the Twitch console.

    python extension/pack.py https://twitchtts-stage.<you>.workers.dev
"""

import sys
import urllib.parse
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def pack(relay: str, out: Path) -> Path:
    parts = urllib.parse.urlsplit(relay)
    if parts.scheme != "https" or not parts.hostname:
        raise SystemExit("The relay address must start with https://")
    relay_js = f'window.STAGE_RELAY = "https://{parts.netloc}";\n'
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted((HERE / "panel").rglob("*")):
            if path.is_file() and path.name != "relay.js":
                zf.write(path, path.relative_to(HERE / "panel").as_posix())
        zf.writestr("relay.js", relay_js)
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(pack(sys.argv[1], HERE / "twitchtts-stage.zip"))
