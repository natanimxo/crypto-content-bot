"""Put a freshly rotated secret into Railway without it ever being printed or written to disk.

    python scripts/rotate_secret.py telegram     # after /revoke in BotFather
    python scripts/rotate_secret.py database     # after "Reset database password" in Supabase
    python scripts/rotate_secret.py etherscan    # after creating a new key on etherscan.io

Run it yourself in a terminal in this folder. It asks for the new value with hidden input, checks that it
works, sends it to Railway on stdin (never on a command line) and reads it back to confirm that all three
services have it. Railway redeploys them by itself. Output never contains a secret.
"""

import getpass
import json
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import quote, urlsplit, urlunsplit

import requests

SERVICES = ["crypto-content-bot", "collect-cycle", "collect-earning"]   # the poller first: the others may reference its variables
KEYS = {"telegram": "TELEGRAM_BOT_TOKEN", "database": "DATABASE_URL", "etherscan": "ETHERSCAN_API_KEY"}
RAILWAY = shutil.which("railway")


def stop(message: str):
    print(f"STOPPED: {message}")
    sys.exit(1)


def variables(service: str) -> dict:
    r = subprocess.run([RAILWAY, "variables", "--service", service, "--json"], capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        stop(f"could not read the variables of {service} (is `railway login` done and the folder linked?)")
    return json.loads(r.stdout)


def set_variable(service: str, key: str, value: str) -> None:
    r = subprocess.run([RAILWAY, "variable", "set", key, "--stdin", "--service", service], input=value, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        stop(f"Railway refused {key} on {service}: {(r.stderr or '').replace(value, '<value>')[:300]}. Set it in the Railway dashboard instead.")


def ask(label: str) -> str:
    value = getpass.getpass(f"Paste the new {label} and press Enter (nothing will show): ").strip()
    if any(ord(c) < 32 for c in value):
        stop("the input contains a control character: Ctrl+V did not paste here. Run it again and paste with a right-click.")
    return value


def new_telegram(old: str) -> str:
    token = ask("bot token")
    if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", token):
        stop(f"that does not look like a bot token ({len(token)} characters)")
    if token.split(":")[0] != old.split(":")[0]:
        stop("that token belongs to a DIFFERENT bot (the number before the colon differs)")
    if token == old:
        stop("that is the OLD token: use /revoke in BotFather first")
    try:
        answer = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=20).json()
    except Exception as exc:
        stop(f"could not reach Telegram ({type(exc).__name__})")
    if not answer.get("ok"):
        stop("Telegram rejects that token")
    print(f"Telegram accepts it (bot @{answer['result'].get('username')}).")
    return token


def new_database(old: str) -> str:
    import psycopg2
    password = ask("database password")
    if len(password) < 12:
        stop("that password is shorter than 12 characters: use Supabase's 'Generate a password'")
    parts = urlsplit(old)
    userinfo, _, hostport = parts.netloc.rpartition("@")
    user = userinfo.split(":", 1)[0]
    url = urlunsplit(parts._replace(netloc=f"{user}:{quote(password, safe='')}@{hostport}"))
    if url == old:
        stop("that is the OLD password")
    print("Checking it against the database (the pooler can take a minute to learn a new password)...")
    for attempt in range(12):
        try:
            psycopg2.connect(url, connect_timeout=10).close()
            print("The database accepts it.")
            return url
        except Exception as exc:
            last = type(exc).__name__
        time.sleep(15)
    stop(f"the database still refuses it after 3 minutes ({last}). Nothing in Railway was changed.")


def new_etherscan(old: str) -> str:
    key = ask("Etherscan API key")
    if not re.fullmatch(r"[A-Z0-9]{34}", key):
        stop(f"that does not look like an Etherscan key ({len(key)} characters)")
    if key == old:
        stop("that is the OLD key")
    try:
        answer = requests.get("https://api.etherscan.io/v2/api", params={"chainid": 1, "module": "proxy", "action": "eth_blockNumber", "apikey": key}, timeout=20).json()
    except Exception as exc:
        stop(f"could not reach Etherscan ({type(exc).__name__})")
    if not str(answer.get("result", "")).startswith("0x"):
        stop("Etherscan rejects that key (a brand new key can take a minute)")
    print("Etherscan accepts it.")
    return key


def main():
    kind = sys.argv[1] if len(sys.argv) == 2 else ""
    if kind not in KEYS:
        stop("say which one: telegram, database or etherscan")
    if not RAILWAY:
        stop("the railway command was not found")
    key = KEYS[kind]
    old = variables(SERVICES[0]).get(key)
    if not old:
        stop(f"{key} is not set on {SERVICES[0]}")
    value = {"telegram": new_telegram, "database": new_database, "etherscan": new_etherscan}[kind](old)

    for service in SERVICES:
        have = variables(service).get(key)
        if have is None:
            continue                      # this service does not use it
        if have != value:                 # a reference to the poller's variable already shows the new value
            set_variable(service, key, value)
    bad = [s for s in SERVICES if variables(s).get(key, value) != value]
    if bad:
        stop(f"these services still hold the old value: {', '.join(bad)}. Set {key} for them in the Railway dashboard.")
    print(f"Done: {key} is updated on every service that uses it. Railway is redeploying them now (about 1-2 minutes).")


if __name__ == "__main__":
    main()
