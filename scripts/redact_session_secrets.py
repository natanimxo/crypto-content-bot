"""Blank out secrets that ended up in Claude Code's local files, without deleting any session or memory.

    python scripts/redact_session_secrets.py            # count only, changes nothing
    python scripts/redact_session_secrets.py --apply    # rewrite; quit Claude Code completely first

It finds secret VALUES two ways: by their shape inside this project's session files (bot token, database
URL password, DeepSeek, Etherscan and CryptoPanic keys) and from this folder's .env files. Every copy of
those values under ~/.claude and the Claude temp folder is replaced with [REDACTED]. No value is printed.
"""

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, unquote

PROJECT = Path(__file__).resolve().parent.parent
CLAUDE = Path.home() / ".claude"
SESSIONS = CLAUDE / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(PROJECT))
ROOTS = [CLAUDE, Path(tempfile.gettempdir()) / "claude"]

PATTERNS = {
    "Telegram bot token": re.compile(rb"(?<!\d)(\d{8,10}:[A-Za-z0-9_-]{35})(?![A-Za-z0-9_-])"),
    "database password": re.compile(rb"postgres(?:ql)?://[^\s:/\"'\\]+:([^\s@\"'\\]{8,})@"),
    "DeepSeek key": re.compile(rb"(sk-[0-9a-f]{32})"),
    "Etherscan key": re.compile(rb"(?:ETHERSCAN_API_KEY|apikey)[^A-Za-z0-9\n]{1,8}([A-Z0-9]{34})(?![A-Z0-9])"),
    "CryptoPanic key": re.compile(rb"CRYPTOPANIC_API_KEY[^A-Za-z0-9\n]{1,8}([a-f0-9]{30,})"),
}
ENV_NAMES = {"TELEGRAM_BOT_TOKEN": "Telegram bot token", "DEEPSEEK_API_KEY": "DeepSeek key",
             "ETHERSCAN_API_KEY": "Etherscan key", "CRYPTOPANIC_API_KEY": "CryptoPanic key"}
PLACEHOLDERS = (b"{", b"$", b"<", b"[", b"*", b"xxxx", b"password", b"PASSWORD")


def files(root: Path):
    for folder, _, names in os.walk(root):
        for name in names:
            yield Path(folder) / name


def read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def secrets() -> dict[bytes, str]:
    found: dict[bytes, str] = {}
    for path in files(SESSIONS):
        data = read(path)
        for kind, pattern in PATTERNS.items():
            for value in pattern.findall(data):
                if not value.startswith(PLACEHOLDERS):
                    found[value] = kind
    for env in (PROJECT / ".env", PROJECT / ".env.test"):
        for line in read(env).decode("utf-8", "replace").splitlines():
            name, _, value = line.partition("=")
            value = value.strip().strip("\"'")
            if name.strip() in ENV_NAMES and len(value) >= 20:
                found[value.encode()] = ENV_NAMES[name.strip()]
            if name.strip() == "DATABASE_URL":
                m = PATTERNS["database password"].search(value.encode())
                if m and not m.group(1).startswith(PLACEHOLDERS):
                    found[m.group(1)] = "database password"
    # the same secret written another way: URL-encoded, decoded, or JSON-escaped
    for value, kind in list(found.items()):
        text = value.decode("utf-8", "replace")
        for other in (quote(text, safe=""), unquote(text), json.dumps(text)[1:-1]):
            if len(other) >= 8:
                found[other.encode()] = kind
    return found


def main():
    apply = "--apply" in sys.argv
    found = secrets()
    if not found:
        print("No secret values found to look for.")
        return
    hits: dict[Path, list[bytes]] = {}
    for root in ROOTS:
        for path in files(root):
            data = read(path)
            inside = [v for v in found if v in data]
            if inside:
                hits[path] = inside
    kinds: dict[str, set] = {}
    for path, values in hits.items():
        for v in values:
            kinds.setdefault(found[v], set()).add(path)
    print(f"{len(hits)} file(s) contain a secret:")
    for kind, paths in sorted(kinds.items()):
        print(f"   {kind:20} {len(paths)} file(s)")
    if not apply:
        print("Nothing was changed. Quit Claude Code, then run again with --apply.")
        return
    busy = [p for p in hits if time.time() - p.stat().st_mtime < 90]
    if busy and "--force" not in sys.argv:
        print(f"STOPPED: {len(busy)} of these files were written in the last 90 seconds, so Claude Code is still running. Quit it, wait two minutes, run again.")
        sys.exit(1)
    done = failed = 0
    for path, values in hits.items():
        try:
            stamp = path.stat()
            data = path.read_bytes()
            for v in sorted(values, key=len, reverse=True):
                data = data.replace(v, b"[REDACTED]")
            path.write_bytes(data)
            os.utime(path, (stamp.st_atime, stamp.st_mtime))
            done += 1
        except OSError:
            failed += 1
    print(f"Redacted {done} file(s)." + (f" {failed} could not be written (still open?): quit Claude Code and run it again." if failed else ""))


if __name__ == "__main__":
    main()
