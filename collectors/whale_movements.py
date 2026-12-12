"""Whale movements collector — watches known exchange hot wallets for large
native-ETH and ERC-20 transfers (Phase 2, 2026-09-10).

Deliberately watches known EXCHANGE wallets, not speculative "whale"
addresses — there's no reliable free source for "who are the individual
whales," but exchange hot/cold wallets are well-documented and unambiguous
(this is also how public whale-alert trackers actually work: flag large flows
in/out of known exchanges, not subjective wallet-tagging). See
config/category_config.yaml's whale_movements section for the full scoring/
design rationale and operator sign-off.

Runs standalone (`python -m collectors.whale_movements`) or via the collect
workflow. Every raw item carries the exact fields pipeline/score.py's
whale_movements scorer needs, fetched once here so scoring stays a pure,
network-free function over stored payload (same architecture as defi_yields).
"""

import logging
import os
import sys
import time

from datetime import datetime, timezone

from dotenv import load_dotenv

from pipeline import llm_usage
from pipeline.db import dict_cursor, get_conn
from pipeline.http import get_json
from pipeline.run_log import run_log
from pipeline.score import load_category_config
from pipeline.store import get_or_create_source, insert_raw_items_batch

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

CATEGORY = "whale_movements"
SOURCE_NAME = "etherscan_whale_watch"

# Flipped to False 2026-09-15 -- see collectors/defi_yields.py's comment
# (same operator direction, applied identically across every category):
# the always-on Railway poller is now verified healthy, which was the
# entire reason every collector held unconditionally. Existing held rows
# are untouched by this; only new candidates from here on are affected.
HOLD_ALL_CANDIDATES = False
# Etherscan's V1 endpoint (api.etherscan.io/api) is deprecated — live-discovered
# 2026-09-10, first real call against a funded key returned "You are using a
# deprecated V1 endpoint, switch to Etherscan API V2". V2 is a unified multi-
# chain endpoint requiring an explicit chainid param (1 = Ethereum mainnet).
ETHERSCAN_URL = "https://api.etherscan.io/v2/api"
ETHERSCAN_CHAIN_ID = 1
DEFILLAMA_PRICE_URL = "https://coins.llama.fi/prices/current/"

# Etherscan free tier is rate-limited to a few calls/sec — this is a floor
# between consecutive calls, not a queue, but keeps a straight-line loop of
# ~30-40 calls/cycle safely under that without needing real request pacing.
ETHERSCAN_CALL_DELAY_SECONDS = 0.35

# Verified 2026-09-10 via Etherscan's own address-label metadata (cross-checked
# through live web search against Etherscan's page titles, not recalled from
# memory alone — getting a checksum wrong here would mean silently watching
# the wrong wallet). Easy to extend: add entries here, no code change needed
# elsewhere. Lowercase — Etherscan's API returns addresses lowercase too, and
# all comparisons in this module assume that.
#
# TWO SEPARATE SETS (2026-09-10, structural fix — operator direction):
#
#   WATCHLIST — wallets we actively COLLECT FROM (txlist/tokentx calls). Kept
#   small deliberately: every address here costs real API calls every cycle.
#
#   KNOWN_EXCHANGE_ADDRESSES — a broader set used ONLY to CLASSIFY the far
#   side of a transfer, never polled directly. WATCHLIST is a subset of this.
#   Live bug this fixes: "counterparty not on our 8-address WATCHLIST" was
#   being treated as equivalent to "external/retail wallet" — false for any
#   of the hundreds of real labeled exchange addresses that simply weren't
#   one of the 8 we happened to poll. Confirmed live: 0xa9d1e08c...fb81d3e43
#   is Etherscan-labeled "Coinbase 10", but 7 "withdrawn from Coinbase to an
#   external wallet" posts described transfers TO it as if it were a retail
#   counterparty — it's almost certainly Coinbase moving funds between its
#   own wallets.
#
#   MAINTENANCE: both sets are hand-verified Python data (reviewable via
#   commit diffs, same rigor as WATCHLIST above), not auto-scraped — Etherscan
#   doesn't expose address labels via its free API, only its website (which
#   sits behind bot-detection we won't try to bypass). This can't practically
#   cover "hundreds" of addresses by hand, so it's deliberately paired with a
#   self-maintaining fallback that needs no list at all: any counterparty with
#   an enormous `sent_tx_count` (see _counterparty_establishment) is almost
#   certainly institutional/automated infrastructure regardless of whether
#   we've identified WHICH entity it is — see INSTITUTIONAL_SENT_TX_THRESHOLD
#   and _build_item's classification below. A natural future signal for
#   growing KNOWN_EXCHANGE_ADDRESSES by hand: counterparties that recur often
#   across raw_items AND clear that heuristic are good candidates to identify
#   and add explicitly (not automated here — a simple ad-hoc query against
#   existing data, not worth building a tracked feature for yet).
# REFRESHED 2026-11-14 (Phase 2). Of the original 8 wallets only 4 were still live: both OKX wallets
# had been silent for 219 days, Binance 0x631f... for 1,986 days (token side 62d), Coinbase
# 0x7166... for 80 days -- the watchlist was quietly down to Binance Cold Wallet 20, Coinbase 44 and
# Kraken Hot Wallets 2 and 3. Replacements were chosen the same way the originals were -- label read
# from the address's own Etherscan page (title quoted in the comment), never recalled from memory --
# and only if live on-chain (a transfer in the last ~2 days). The four retired wallets are not
# deleted: they move to KNOWN_EXCHANGE_ADDRESSES below, where being a verified exchange address is
# still useful for classifying a counterparty. Candidates that were verified but NOT added to the
# watchlist, and why, are listed after KNOWN_EXCHANGE_ADDRESSES.
WATCHLIST = [
    {"address": "0xf977814e90da44bfa03b6295a0616a897441acec", "exchange": "Binance"},   # "Binance: Cold Wallet 20"
    {"address": "0x690c3eebf6ee237f00fc96f9766282f096c191cc", "exchange": "Binance"},   # "Binance 151" (added 2026-12-12, replaces "Binance 14")
    {"address": "0xce43851485f437005ef3c1821e250c4d3c53b946", "exchange": "Binance"},   # "Binance 129" (added 2026-12-12, replaces the dormant "Binance 15")
    {"address": "0xb5d85cbf7cb3ee0d56b3bb207d5fc4b82f43f511", "exchange": "Coinbase"},  # "Coinbase 44"
    {"address": "0xa090e606e30bd747d4e6245a1517ebe430f0057e", "exchange": "Coinbase"},  # "Coinbase: Miscellaneous" (added 2026-11-14)
    {"address": "0xf30ba13e4b04ce5dc4d254ae5fa95477800f0eb0", "exchange": "Kraken"},    # "Kraken: Hot Wallet 2"
    {"address": "0xcc282e2004428939ee5149a9e7872f0b4d5d5ec7", "exchange": "Kraken"},    # "Kraken: Hot Wallet 3"
    {"address": "0x445f16314284b43dfa1fd3cd77b9dea4a1bebd97", "exchange": "OKX"},       # "OKX 225" (added 2026-12-12, replaces "OKX 7")
    {"address": "0xa9ac43f5b5e38155a288d1a01d2cbc4478e14573", "exchange": "OKX"},       # "OKX: Hot Wallet 3" (added 2026-12-12, replaces "OKX 3")
    {"address": "0x77134cbc06cb00b66f4c7e623d5fdbf6777635ec", "exchange": "Bitfinex"},  # "Bitfinex: Hot Wallet" (promoted from classification-only 2026-11-14)
]
WATCHLIST_BY_ADDRESS = {w["address"]: w for w in WATCHLIST}

# Broader classification-only set (see block comment above) — verified
# 2026-09-10 the same way as WATCHLIST. Deliberately not polled for collection.
KNOWN_EXCHANGE_ADDRESSES = WATCHLIST + [
    {"address": "0x21a31ee1afc51d94c2efccaa2092ad1028285549", "exchange": "Binance"},   # "Binance 15", retired 2026-12-12 (no transaction since 12-02)
    {"address": "0x28c6c06298d514db089934071355e5743bf21d60", "exchange": "Binance"},   # "Binance 14", retired 2026-12-12
    {"address": "0x5041ed759dd4afc3a72b8192c143f72f4724081a", "exchange": "OKX"},       # "OKX 7", retired 2026-12-12
    {"address": "0xa7efae728d2936e78bda97dc267687568dd593f3", "exchange": "OKX"},       # "OKX 3", retired 2026-12-12
    # The exchanges' own wallets that the watched ones move funds with (verified 2026-12-12, Etherscan title), so those moves are not read as outside transfers:
    {"address": "0xf3e9fdd1ae54e5ad88ee540855f83cf3918f4385", "exchange": "Binance"},   # "Binance 152"
    {"address": "0x037741ef196087b26abfb173b64d05df23fadc72", "exchange": "Binance"},   # "Binance 153"
    {"address": "0xb772fd70ea293335e5095597083e7da79e22ada7", "exchange": "Binance"},   # "Binance 154"
    {"address": "0xc6fe7b7fbc7ef114284896a6631251cf54a8c304", "exchange": "Binance"},   # "Binance 157"
    {"address": "0x3d5dc8d8ef62348e8e2e1abe4aa6d1153b48f232", "exchange": "Binance"},   # "Binance 158"
    {"address": "0xde1c31ef18a36e44125c641063544ed5d44bfe78", "exchange": "Binance"},   # "Binance 159"
    {"address": "0x559432e18b281731c054cd703d4b49872be4ed53", "exchange": "OKX"},       # "OKX: Hot Wallet 5"
    {"address": "0xccdcfc4598f539408fc0393b42905c1e0d24a91e", "exchange": "OKX"},       # "OKX: Cold Wallet 2"
    {"address": "0x9c22a4039f269e72de6b029b273be059cdbb831c", "exchange": "OKX"},       # "OKX 221"
    # Retired from the watchlist 2026-11-14 as dormant, kept for counterparty classification:
    {"address": "0x631fc1ea2270e98fbd9d92658ece0f5a269aa161", "exchange": "Binance"},
    {"address": "0x71660c4005ba85c37ccec55d0c4493e66fe775d3", "exchange": "Coinbase"},
    {"address": "0x4b4e14a3773ee558b6597070797fd51eb48606e5", "exchange": "OKX"},
    {"address": "0x4e7b110335511f662fdbb01bf958a7844118c0d4", "exchange": "OKX"},
    # Verified 2026-11-14 (Etherscan title) but not polled -- see the note below:
    {"address": "0xdfd5293d8e347dfe59e90efd55b2956a1343963d", "exchange": "Binance"},   # "Binance 16" (deposit address)
    {"address": "0x5a52e96bacdabb82fd05763e25335261b270efcb", "exchange": "Binance"},   # "Binance: Cold Wallet 28"
    {"address": "0x503828976d22510aad0201ac7ec88293211d23da", "exchange": "Coinbase"},  # "Coinbase 12" (fiat gateway)
    {"address": "0x267be1c1d684f78cb4f6a176c4911b741e4ffdc0", "exchange": "Kraken"},    # "Kraken 4"
    {"address": "0x6cc5f688a315f3dc28a7781717a9a798a59fda7b", "exchange": "OKX"},       # "OKX" (derivatives)
    {"address": "0xa9d1e08c7793af67e9d92fe308d5697fb81d3e43", "exchange": "Coinbase"},  # Coinbase 10 -- the live bug that prompted this fix
    {"address": "0xa7a93fd0a276fc1c0197a5b5623ed117786eed06", "exchange": "Bybit"},
    {"address": "0xf89d7b9c864f589bbf53a82105107622b35eaa40", "exchange": "Bybit"},
    {"address": "0x7793cd85c11a924478d358d49b05b37e91b5810f", "exchange": "Gate.io"},
    {"address": "0xfdb16996831753d5331ff813c29a93c76834a0ad", "exchange": "HTX"},
    {"address": "0xeee28d484628d41a82d01e21d12e2e78d69920da", "exchange": "HTX"},
    {"address": "0x53f78a071d04224b8e254e243fffc6d9f2f3fa23", "exchange": "KuCoin"},
    {"address": "0x2b5634c42055806a59e9107ed44d43c426e58258", "exchange": "KuCoin"},
    {"address": "0x46340b20830761efd32832a74d7169b29feb9758", "exchange": "Crypto.com"},
]
# NOT added to the watchlist, on evidence (2026-11-14, last-100-tx pages, >= $2M moves):
#   Binance Cold Wallet 28 (0x5a52...): the busiest candidate (23 notable moves in 7 days) and all
#   but one were against unlabeled, ~194,000-transaction counterparties -- Binance moving funds
#   between its own infrastructure, the "institutional-ish" class the operator accepts 4 of 86 times.
#   Volume, not signal. (The existing Binance Cold Wallet 20 likely behaves the same: Binance is the
#   exchange with the lowest accept rate, 5/83 -- left in place, revisit with a week of data.)
#   Binance 16 (deposit address), Coinbase 12 (fiat gateway), Kraken 4, OKX 0x6cc5, Gate.io, HTX,
#   KuCoin, Crypto.com, Bybit: live-checked, no >= $2M move in the last 7 days -- cost API calls
#   every cycle for nothing yet. Cheap to promote if one wakes up: move it into WATCHLIST.
KNOWN_EXCHANGE_BY_ADDRESS = {w["address"]: w for w in KNOWN_EXCHANGE_ADDRESSES}

# Self-maintaining fallback (operator direction 2026-09-10): an address with
# enormous transaction volume is very unlikely to be a retail whale even if
# it's unlabeled. Calibrated against real data: confirmed exchange-linked
# counterparties we've seen have sent_tx_count in the millions (2.7M, 18.2M);
# genuine external-looking wallets had 1-1,331. 10,000 sits comfortably below
# the former and above plausible high-activity retail use.
INSTITUTIONAL_SENT_TX_THRESHOLD = 10_000

# Price-confidence gate (operator direction 2026-09-10, after live-verifying
# two real prices against CoinGecko and finding both correct at confidence
# 0.99): DefiLlama exposes its own reliability score per price point — a
# long-tail/thin-liquidity token is exactly the case where a low-confidence
# or stale cached price could silently misprice a routine transfer as a
# false whale move. See _get_token_price_usd for how these are applied.
MIN_PRICE_CONFIDENCE = 0.8
MAX_PRICE_AGE_HOURS = 24

DEFAULT_MIN_USD = 2_000_000  # fallback if category_config.collect_min_usd is unset

# Live bug, 2026-09-10: fetching "the most recent 100 transactions" from
# Etherscan has NO implicit recency guarantee for a low-activity address — a
# wallet with under 100 total (or under-100-since) transactions can have that
# window reach back YEARS. Confirmed live: two OKX withdrawals from
# 2023-06-21 got collected today as if they'd just happened (the wallet's
# real recent activity was almost entirely dust/spam-token noise, so its
# actual top-100 by index still reached back three years for the last
# "real" transfer). 24h is generous over the 4h collection cadence — a
# single missed/delayed cycle still won't lose anything — while still
# enforcing genuine freshness for what's meant to be a live monitor, not a
# historical archive.
WHALE_MAX_AGE_HOURS = 24


def _etherscan_get(params: dict) -> dict:
    api_key = os.environ.get("ETHERSCAN_API_KEY")
    if not api_key:
        raise RuntimeError("ETHERSCAN_API_KEY is not set")
    time.sleep(ETHERSCAN_CALL_DELAY_SECONDS)
    body = get_json(ETHERSCAN_URL, params={**params, "chainid": ETHERSCAN_CHAIN_ID, "apikey": api_key})
    if params.get("module") == "proxy":
        # Live bug, 2026-09-10: proxy-module calls (eth_getTransactionCount
        # etc.) are plain JSON-RPC responses ({"jsonrpc":...,"result":...}) —
        # no "status"/"message" fields at all. The account-module check below
        # was flagging every single one as a false-alarm "non-OK response:
        # None", pure log noise (the actual result was always fine — verified
        # by cross-checking real counterparty_sent_tx_count values landed
        # correctly in stored payloads despite the spurious warnings).
        if "error" in body:
            logger.warning("Etherscan proxy error for action=%s: %s", params.get("action"), body["error"])
        return body
    # Etherscan (account module) returns status="0" for BOTH real errors and
    # "no results" — message is what actually distinguishes them.
    if body.get("status") not in ("1", 1) and body.get("message") != "No transactions found":
        logger.warning("Etherscan non-OK response for action=%s: %s", params.get("action"), body.get("message"))
    return body


def _get_eth_price_usd() -> float:
    resp = get_json(f"{DEFILLAMA_PRICE_URL}coingecko:ethereum")
    return resp["coins"]["coingecko:ethereum"]["price"]


def _get_token_price_usd(contract_address: str) -> float | None:
    """None means 'don't trust this enough to publish a dollar figure' — either
    no price at all, or DefiLlama's own reliability signals say not to.
    Operator direction 2026-09-10, after live-verifying two real prices
    (PROM, SPK) against CoinGecko and finding both correct: DefiLlama's
    /prices/current/ response carries `confidence` (0-1, DefiLlama's own
    reliability score) and `timestamp` (when that price point was actually
    recorded) — neither was being checked before. A long-tail token with thin
    liquidity is exactly the case where a cached/stale/low-confidence price
    could silently turn a routine transfer into a false $2M+ 'whale move'.
    Skipping here (at collection time) means the item is never even stored,
    same class of decision as the existing 'can't value it -- skip rather
    than guess' handling in collect()."""
    key = f"ethereum:{contract_address.lower()}"
    resp = get_json(f"{DEFILLAMA_PRICE_URL}{key}")
    coin = resp.get("coins", {}).get(key)
    if not coin or coin.get("price") is None:
        return None

    confidence = coin.get("confidence")
    if confidence is not None and confidence < MIN_PRICE_CONFIDENCE:
        logger.info("Skipping %s -- low DefiLlama price confidence (%.2f < %.2f)",
                    contract_address, confidence, MIN_PRICE_CONFIDENCE)
        return None

    price_ts = coin.get("timestamp")
    if price_ts is not None and (time.time() - price_ts) > MAX_PRICE_AGE_HOURS * 3600:
        age_h = (time.time() - price_ts) / 3600
        logger.info("Skipping %s -- stale DefiLlama price (%.1fh old > %dh)",
                    contract_address, age_h, MAX_PRICE_AGE_HOURS)
        return None

    return coin["price"]


# TIME-WINDOWED FETCH (2026-11-14, Phase 2). Found while refreshing the watchlist: "the most recent
# 100 transactions" is a count, not a time span, and for a busy exchange wallet 100 transactions is
# minutes. Measured live: Coinbase 44's last 100 native txs spanned 0.2 hours and Kraken Hot Wallet 2's
# 0.3 hours, against a 4-hour collect cycle -- so most of a busy wallet's large native-ETH moves
# between cycles were never even looked at (24h check: Coinbase 44 had 2 moves >= $2M, the old page
# saw 1; Kraken Hot Wallet 2 had 1, the old page saw 0). Now each call asks Etherscan for everything
# since a block ~FETCH_WINDOW_HOURS ago (one getblocknobytime call per cycle, shared by every wallet),
# up to Etherscan's 10,000-row page. 12h = the 4h cycle plus room for a missed or late cycle
# (re-seen transactions are free: raw_items is UNIQUE on external_id).
# 2026-12-12: Etherscan now returns at most 1,000 rows per call, whatever `offset` asks for. The old
# single call with offset=10,000 was silently cut (Kraken Hot Wallet 2: 1,000 rows = 4.5h of the 12h)
# and the "full page" error could never fire. The window is now read block by block downwards until a
# short page; if MAX_WINDOW_PAGES is not enough the truncation is logged as an error.
FETCH_WINDOW_HOURS = 12
ETHERSCAN_MAX_PAGE = 1000
MAX_WINDOW_PAGES = 30


def _start_block(now_ts: int) -> int:
    body = _etherscan_get({
        "module": "block", "action": "getblocknobytime",
        "timestamp": now_ts - FETCH_WINDOW_HOURS * 3600, "closest": "before",
    })
    return int(body["result"])


def _fetch_window(action: str, address: str, start_block: int) -> list[dict]:
    """Every `action` row for the wallet since start_block, newest first. Pages by block number: a full page may
    cut its oldest block in half, so that block is dropped and read again as the top of the next call."""
    rows: list[dict] = []
    end_block = 99999999
    for page in range(MAX_WINDOW_PAGES):
        result = _etherscan_get({
            "module": "account", "action": action, "address": address,
            "startblock": start_block, "endblock": end_block,
            "page": 1, "offset": ETHERSCAN_MAX_PAGE, "sort": "desc",
        }).get("result")
        if not isinstance(result, list):
            if page:    # an error part-way down: what we have is newer than what is missing, keep it and say so
                logger.error("whale_movements: %s %s failed after %d rows -- the %dh window is truncated",
                             action, address, len(rows), FETCH_WINDOW_HOURS)
            return rows  # "No transactions found" arrives as a string/empty
        if len(result) < ETHERSCAN_MAX_PAGE:
            return rows + result
        oldest = int(result[-1]["blockNumber"])
        newer = [r for r in result if int(r["blockNumber"]) > oldest]
        if newer:
            rows += newer
            end_block = oldest
        else:    # one block alone fills a page: take what came and step past it
            logger.error("whale_movements: %s %s has over %d rows in block %d -- the rest of that block is skipped",
                         action, address, ETHERSCAN_MAX_PAGE, oldest)
            rows += result
            end_block = oldest - 1
    logger.error("whale_movements: %s %s still had more after %d pages -- the %dh window is truncated for this wallet",
                 action, address, MAX_WINDOW_PAGES, FETCH_WINDOW_HOURS)
    return rows


def _fetch_native_txs(address: str, start_block: int) -> list[dict]:
    return _fetch_window("txlist", address, start_block)


def _fetch_token_txs(address: str, start_block: int) -> list[dict]:
    return _fetch_window("tokentx", address, start_block)


# DORMANT-WALLET DETECTION (2026-11-15, same idea as the news collector's stale-feed check). Four of
# the eight original watchlist wallets were dead for 80-1,986 days before anyone noticed -- a dead
# wallet answers the API with an empty list, which looks exactly like a quiet one. A wallet with no
# transaction of ANY kind (native or token, any size) for DORMANT_WALLET_DAYS is dead, not quiet.
# Measured 2026-11-15: every live watchlist wallet's longest observed gap was ~1.8 days, and the four
# retired wallets' most recent activity (native or token) was 17, 63, 63 and 220 days ago -- 7 days
# separates them with margin on both sides. It is a floor on "any activity", deliberately not "any
# $2M move": a wallet that is alive but never moves $2M is a yield problem, not a dormancy one. Known
# limit: dust/spam token transfers into a dead wallet count as activity and will mask it.
DORMANT_WALLET_DAYS = 7
DORMANT_REALERT_MINUTES = 7 * 24 * 60  # re-alert at most weekly per wallet


def _last_activity_ts(address: str) -> int | None:
    """Unix timestamp of the wallet's newest native or token transaction (one row each, newest
    first), or None if it has never had one."""
    newest = []
    for action in ("txlist", "tokentx"):
        body = _etherscan_get({
            "module": "account", "action": action, "address": address,
            "startblock": 0, "endblock": 99999999, "page": 1, "offset": 1, "sort": "desc",
        })
        rows = body.get("result")
        if isinstance(rows, list) and rows:
            newest.append(int(rows[0]["timeStamp"]))
    return max(newest) if newest else None


def find_dormant_wallets(entries: list[dict], now_ts: int, fetch_last_ts=_last_activity_ts) -> dict[str, float | None]:
    """{address: days since last activity (None = never active)} for every entry silent for at least
    DORMANT_WALLET_DAYS. A wallet whose lookup fails is skipped, not flagged -- an API error says
    nothing about the wallet."""
    dormant: dict[str, float | None] = {}
    for entry in entries:
        address = entry["address"]
        try:
            last_ts = fetch_last_ts(address)
        except Exception as exc:
            logger.warning("whale_movements: dormancy lookup failed for %s %s, skipping: %s",
                           entry["exchange"], address, exc)
            continue
        if last_ts is None:
            dormant[address] = None
        elif (now_ts - last_ts) >= DORMANT_WALLET_DAYS * 86400:
            dormant[address] = round((now_ts - last_ts) / 86400, 1)
    return dormant


def alert_dormant_wallets(conn, dormant: dict[str, float | None], now: datetime) -> None:
    for address, days in dormant.items():
        exchange = WATCHLIST_BY_ADDRESS.get(address, {}).get("exchange", "?")
        since = "no activity on record" if days is None else f"no activity for {days:g} days"
        logger.error("whale_movements: watchlist wallet %s %s is DORMANT -- %s", exchange, address, since)
        llm_usage._send_anomaly_alert(
            conn, "wallet_dormant", address,
            f"🐋 <b>Whale watchlist wallet gone quiet: {exchange}</b>\n<code>{address}</code>\n"
            f"{since.capitalize()} (alert at {DORMANT_WALLET_DAYS}). An empty response looks the same as a "
            f"quiet wallet, so nothing else would flag it -- replace it in collectors/whale_movements.py "
            f"WATCHLIST (move it to KNOWN_EXCHANGE_ADDRESSES).",
            now, DORMANT_REALERT_MINUTES)


def _counterparty_establishment(address: str) -> dict:
    """First-tx age + sent-tx count (nonce) — a cheap 'is this wallet real and
    established' signal, only fetched for transfers that already cleared
    collect_min_usd (keeps call volume low). Feeds the credibility score
    (Section 7) — deliberately about the COUNTERPARTY side, not the exchange
    side (operator direction 2026-09-10: "every watchlist address is curated"
    would make exchange-side credibility a near-constant that doesn't
    discriminate between items; the counterparty genuinely varies per transfer).
    """
    first_tx_resp = _etherscan_get({
        "module": "account", "action": "txlist", "address": address,
        "page": 1, "offset": 1, "sort": "asc",
    })
    results = first_tx_resp.get("result") or []
    first_tx_ts = int(results[0]["timeStamp"]) if results else None

    nonce_resp = _etherscan_get({
        "module": "proxy", "action": "eth_getTransactionCount", "address": address, "tag": "latest",
    })
    nonce_hex = nonce_resp.get("result")
    sent_tx_count = int(nonce_hex, 16) if nonce_hex else None

    return {"first_tx_ts": first_tx_ts, "sent_tx_count": sent_tx_count}


def _is_recent(tx: dict, now_ts: int) -> bool:
    try:
        tx_ts = int(tx.get("timeStamp", 0))
    except (TypeError, ValueError):
        return False
    return (now_ts - tx_ts) <= WHALE_MAX_AGE_HOURS * 3600


def _title(exchange: str, direction: str, amount: float, symbol: str, value_usd: float) -> str:
    verb = "withdrawn from" if direction == "outflow" else "deposited to"
    return f"${value_usd:,.0f} ({amount:,.2f} {symbol}) {verb} {exchange}"


def _build_item(tx: dict, watched_address: str, exchange: str, symbol: str,
                 value_usd: float, amount: float, is_token: bool, stored: set[str] = frozenset()) -> tuple[str, dict] | None:
    from_addr = (tx.get("from") or "").lower()
    to_addr = (tx.get("to") or "").lower()

    if from_addr == watched_address:
        direction = "outflow"   # watched exchange wallet SENDING -- e.g. a customer withdrawal
        counterparty = to_addr
    elif to_addr == watched_address:
        direction = "inflow"    # watched exchange wallet RECEIVING -- e.g. a customer deposit
        counterparty = from_addr
    else:
        return None  # shouldn't happen given how we fetched this tx, but don't guess if it does
    if not counterparty:
        return None

    tx_hash = tx.get("hash")
    if not tx_hash:
        return None
    # (tx_hash, watched_address, direction) rather than tx_hash alone: an
    # exchange<->exchange transfer touches two watchlist entries, and each is
    # collected from that wallet's own txlist/tokentx call — this keeps both
    # perspectives distinct rather than colliding on the UNIQUE constraint.
    external_id = f"{tx_hash}:{watched_address}:{direction}"
    if external_id in stored:
        return None  # an earlier cycle stored it: do not look the counterparty up again (the 12h window overlaps every cycle)

    # Classify against the BROADER known-exchange set, not just WATCHLIST —
    # see the block comment above WATCHLIST for the live bug this fixes.
    counterparty_entry = KNOWN_EXCHANGE_BY_ADDRESS.get(counterparty)
    establishment = _counterparty_establishment(counterparty)

    sent_count = establishment["sent_tx_count"]
    # Unlabeled but clearly not-retail (self-maintaining fallback — see
    # INSTITUTIONAL_SENT_TX_THRESHOLD comment): don't claim we know WHO it is,
    # but don't describe it as a plain external/retail wallet either.
    likely_institutional = (
        counterparty_entry is None and sent_count is not None and sent_count >= INSTITUTIONAL_SENT_TX_THRESHOLD
    )

    payload = {
        "title": _title(exchange, direction, amount, symbol, value_usd),
        "topic_key": watched_address,   # groups THIS wallet's own flagged-move history
        "tx_hash": tx_hash,
        "watched_address": watched_address,
        "exchange": exchange,
        "direction": direction,   # 'inflow' | 'outflow', relative to the watched exchange wallet
        "counterparty": counterparty,
        "counterparty_is_exchange": counterparty_entry is not None,
        "counterparty_exchange_name": counterparty_entry["exchange"] if counterparty_entry else None,
        "counterparty_likely_institutional": likely_institutional,
        "counterparty_first_tx_ts": establishment["first_tx_ts"],
        "counterparty_sent_tx_count": sent_count,
        "symbol": symbol,
        "amount": amount,
        "value_usd": value_usd,
        "is_token": is_token,
        "timestamp": int(tx["timeStamp"]),
    }
    return (external_id, payload)


def collect() -> int:
    load_dotenv()  # no-op in CI (no .env there); picks up local .env when run directly
    conn = get_conn()
    try:
        with run_log(conn, "collect_whale_movements") as state:
            cfg = load_category_config(conn, CATEGORY)
            min_usd = float(cfg.get("collect_min_usd") or DEFAULT_MIN_USD)

            source_id = get_or_create_source(
                conn, CATEGORY, SOURCE_NAME, "api", {"watchlist_size": len(WATCHLIST)}
            )

            with dict_cursor(conn) as cur:
                cur.execute("SELECT external_id FROM raw_items WHERE category = %s AND collected_at > now() - interval '3 days'", (CATEGORY,))
                stored = {r["external_id"] for r in cur.fetchall()}
            conn.commit()  # no transaction left open across the minutes of HTTP below
            eth_price = _get_eth_price_usd()
            token_price_cache: dict[str, float | None] = {}

            items = []
            fetched_count = 0
            stale_skipped = 0
            address_errors: list[str] = []
            window_active: set[str] = set()  # wallets that returned any tx in the fetch window
            per_wallet: dict[str, int] = {}  # rows fetched per wallet, so a wallet going quiet shows in run_logs before the 7-day alert
            now_ts = int(time.time())
            start_block = _start_block(now_ts)

            for entry in WATCHLIST:
                address = entry["address"]
                exchange = entry["exchange"]
                label = f"{exchange} {address[:8]}"
                rows_before = fetched_count

                # PER-ADDRESS ISOLATION (2026-11-14, Phase 2): one wallet's Etherscan call timing out
                # must not discard the other seven (the 2026-11-03 incident took the whole cycle). Items
                # already gathered from this wallet are kept; the failure is counted and logged, and only
                # if EVERY wallet failed does the collector itself fail (below).
                try:
                    for tx in _fetch_native_txs(address, start_block):
                        window_active.add(address)
                        fetched_count += 1
                        if not _is_recent(tx, now_ts):
                            stale_skipped += 1
                            continue
                        try:
                            value_eth = int(tx["value"]) / 1e18
                        except (KeyError, ValueError):
                            continue
                        value_usd = value_eth * eth_price
                        if value_usd < min_usd:
                            continue
                        item = _build_item(tx, address, exchange, "ETH", value_usd, value_eth, is_token=False, stored=stored)
                        if item:
                            items.append(item)

                    for tx in _fetch_token_txs(address, start_block):
                        window_active.add(address)
                        fetched_count += 1
                        if not _is_recent(tx, now_ts):
                            stale_skipped += 1
                            continue
                        try:
                            decimals = int(tx.get("tokenDecimal") or 18)
                            raw_value = int(tx["value"])
                        except (KeyError, ValueError):
                            continue
                        token_amount = raw_value / (10 ** decimals)
                        contract = tx.get("contractAddress")
                        if not contract:
                            continue
                        if contract not in token_price_cache:
                            token_price_cache[contract] = _get_token_price_usd(contract)
                        price = token_price_cache[contract]
                        if price is None:
                            continue  # can't value it reliably -- skip rather than guess
                        value_usd = token_amount * price
                        if value_usd < min_usd:
                            continue
                        item = _build_item(tx, address, exchange, tx.get("tokenSymbol") or "?",
                                            value_usd, token_amount, is_token=True, stored=stored)
                        if item:
                            items.append(item)
                except Exception as exc:
                    address_errors.append(address)
                    logger.warning("whale_movements: %s (%s) failed, continuing with the other wallets: %s",
                                   exchange, address, exc)
                per_wallet[label] = fetched_count - rows_before

            state["details"]["address_errors"] = len(address_errors)
            state["details"]["per_wallet_rows"] = per_wallet
            if len(address_errors) == len(WATCHLIST):
                raise RuntimeError(f"all {len(WATCHLIST)} watchlist wallets failed (Etherscan down or key problem)")
            # Dormancy check: a wallet that returned nothing in the window is the only one that needs
            # a lookup (busy wallets prove they are alive for free), so this is usually zero API
            # calls. It can never fail the collection -- it is monitoring, not collecting.
            try:
                suspects = [e for e in WATCHLIST if e["address"] not in window_active
                            and e["address"] not in address_errors]
                dormant = find_dormant_wallets(suspects, now_ts)
                state["details"]["dormant_wallets"] = dormant
                alert_dormant_wallets(conn, dormant, datetime.fromtimestamp(now_ts, timezone.utc))
            except Exception:
                logger.exception("whale_movements: dormancy check failed (collection unaffected)")
            state["details"]["fetched"] = fetched_count
            state["details"]["stale_skipped"] = stale_skipped
            state["details"]["notable"] = len(items)

            # A transaction is ONE event however many sources report it: drop any move whose hash the Whale Alert channel collector
            # (collectors/whale_alert.py) already stored. That collector skips hashes Etherscan stored, so the dedupe holds in both directions.
            with dict_cursor(conn) as cur:
                cur.execute("SELECT DISTINCT lower(payload->>'tx_hash') h FROM raw_items WHERE category = %s AND payload->>'source' = 'whale_alert' AND collected_at > now() - interval '3 days'", (CATEGORY,))
                wa_hashes = {r["h"] for r in cur.fetchall()}
            before = len(items)
            items = [it for it in items if (it[1].get("tx_hash") or "").lower() not in wa_hashes]
            state["details"]["dropped_already_from_whale_alert"] = before - len(items)

            inserted = insert_raw_items_batch(conn, source_id, CATEGORY, items, held=HOLD_ALL_CANDIDATES)
            state["details"]["inserted"] = inserted
            logger.info("whale_movements: fetched=%d notable=%d inserted=%d",
                        fetched_count, len(items), inserted)
        return inserted
    finally:
        conn.close()


if __name__ == "__main__":
    n = collect()
    logger.info("Done. %d new raw_items inserted.", n)
    sys.exit(0)
