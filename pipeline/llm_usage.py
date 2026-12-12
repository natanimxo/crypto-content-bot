"""LLM spend tracking + cost guard (2026-10-06).

Why this exists, real incident: a misconfigured category (hacks_exploits in
a dual-model trial mode, since removed, with a missing API key) made the approval poller's
recovery sweep re-run a paid DeepSeek write ~19,000 times over six days. Every
call succeeded on the DeepSeek half and then raised, so nothing was stored, the
operator saw nothing, and the DeepSeek balance went from $1.97 to $0.07.
Nothing recorded token usage -- the response's `usage` block was thrown away --
so the only way to reconstruct it was a manual estimate. (That estimate, from
measured per-call tokens, came to $1.91 against the observed $1.90.)

TWO KINDS OF GUARD, both alerting the operator on Telegram.

NEAR-REAL-TIME ANOMALY GUARDS (added 2026-10-07 -- the daily guards below
would have spoken a full day into the incident and then gone quiet while it
kept running). Evaluated on every LLM call, and they RE-ALERT every
LLM_REALERT_MINUTES for as long as the condition holds, so a runaway cannot
go quiet after one message:
  rate     more than LLM_RATE_ALERT_CALLS calls in the last
           LLM_RATE_WINDOW_MINUTES (failed calls count)
           (Both guards ignore calls tagged by tag_session() -- deliberate dev/test
           traffic -- which have their own 10x ceiling; see TAGGED_RATE_MULTIPLIER.)
  repeat   the SAME prompt sent LLM_REPEAT_ALERT_COUNT+ times within
           LLM_REPEAT_WINDOW_MINUTES. This is the retry loop's signature,
           independent of volume: every one of its ~19,000 calls was an
           identical prompt, and every one SUCCEEDED at the LLM -- the
           failure happened afterwards, in code this module never sees --
           so 'failed calls' can't be what detects it, but a repeated
           identical prompt can, whichever caller is looping.

DAILY BACKSTOP GUARDS, at most once per UTC day per kind (llm_spend_alerts
claims the slot BEFORE sending and releases it if the send fails, so an
alert is neither spammed nor silently lost):
  spend    today's estimated spend crossed LLM_DAILY_SPEND_ALERT_USD
  calls    today's call count crossed LLM_DAILY_CALLS_ALERT -- counts FAILED
           calls too, and doesn't depend on a price table being right, so it
           still catches a runaway loop if prices change or a call never
           returns usage
  balance  the DeepSeek balance (its own /user/balance endpoint) is under a tier
           of LLM_BALANCE_TIERS, or exhausted -- the failure the operator actually hit

Thresholds are env vars on the Railway service (defaults below are ~100x a
normal day, which is a handful of cheap writes, and below what the incident
burned: ~$0.32/day, ~3,200 calls/day).

record() runs on every LLM call; run_checks() adds the balance check and runs
once per collect cycle (scripts/collect_cycle.py).

2026-12-12 (the account ran out of balance and nothing warned in time -- see HANDOFF.md):
  * FAILED calls are recorded (ok=False, `error` = http_402 / timeout / ...) by record_failure(), from the offer
    reader and the writer alike; before, a reader call that failed was invisible. A `failures` alert fires when
    LLM_FAILURE_ALERT_COUNT (2, lowered from 3 on 2026-12-12: a run's pre-reads make about two calls) calls failed within LLM_FAILURE_WINDOW_MINUTES (60), whichever caller made them.
  * The balance is STORED at every collect cycle (llm_balance_log, with the estimated spend since the previous
    reading, so estimate and bill can be compared), and the alerts are tiered: LLM_BALANCE_TIERS (default
    "1.00,0.50,0.20"; the lowest tier crossed alerts, once per UTC day per tier), plus `balance_out` at zero or
    when DeepSeek says the account is unavailable. Every alert carries a runway estimate in days.
  * EVERY ATTEMPT is logged: pipeline.http.post_json retries 3x and a request that timed out client-side is still generated and billed by DeepSeek, so record_failure() stores one row per failed
    attempt (error = http_402 / timeout / ..., the earlier attempts as 'kind:retry'). A 4xx was never billed (cost 0); a timeout / connection error / 5xx has no usage block, so its prompt tokens are
    ESTIMATED from the prompt size (+ what a read_url / web_search tool adds) and costed as input -- a guess, flagged by ok=FALSE, so the spend alerts at least see it.
  * BALANCE WATCH (2026-12-12, after $1.17 left the account in one hour through a key somebody else held: none of it was a call of this bot): the poller reads the balance every 15 minutes
    (watch_balance), stores it, and alerts at once on a fall of more than LLM_BALANCE_DROP_ALERT_USD (0.20) between two readings, saying how much of it the bot's own log accounts for. A rejected key
    (401) alerts too. The collect cycle stores a reading only when the poller's last one is over 30 minutes old.
  * DAILY CEILING: once today's logged spend passes LLM_DAILY_CEILING_USD (0.30), or the balance itself has fallen that much since the start of the UTC day (the logged spend can miss what the account is
    billed), the NON-ESSENTIAL calls (NONESSENTIAL_SOURCES: Earn Stack pre-reads, library and joke checks) are refused until the next UTC day and an alert is sent. Taps (reads and writes) are never refused.
  * note_api_error()/read_errors(): a reader that FAILED (API error) is told apart from one that read the page
    and found nothing, so pipeline/offer_reader.py does not cache the former.

COST ESTIMATE is an estimate, not a bill: DeepSeek Flash rates from
api-docs.deepseek.com/quick_start/pricing as of 2026-10-06, with peak
(01-04 and 06-10 UTC, Mon-Fri) at 2x. The page also says Chinese public
holidays are off-peak; that isn't modelled, so on those days this slightly
OVER-estimates, which is the safe direction for a guard. A provider added
later needs its own rate in estimate_cost_usd (unknown providers cost 0 here,
so the call-count guard is the one that still protects it).
"""

import hashlib
from contextlib import contextmanager
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

from pipeline.db import dict_cursor
from pipeline.telegram_api import send_message

logger = logging.getLogger(__name__)

DEFAULT_DAILY_SPEND_ALERT_USD = 0.10
DEFAULT_DAILY_CALLS_ALERT = 150
DEFAULT_BALANCE_TIERS = "1.00,0.50,0.20"      # USD; env LLM_BALANCE_TIERS (the old single LLM_BALANCE_ALERT_USD is no longer read)
DEFAULT_FAILURE_WINDOW_MINUTES = 60
DEFAULT_FAILURE_ALERT_COUNT = 2
DEFAULT_FAILURE_REALERT_MINUTES = 180
DEFAULT_DAILY_CEILING_USD = 0.30     # env LLM_DAILY_CEILING_USD: past this much spend in a UTC day the NON-ESSENTIAL calls stop until the next day
NONESSENTIAL_SOURCES = {"earn_stack_preread", "earn_stack_backfill", "wtal_library_bulk", "wtal_jokes_bulk"}      # tagged() sources: Earn Stack pre-reads and the library / joke checks. A tap's write and its read are essential.
DEFAULT_BALANCE_WATCH_MINUTES = 15  # env LLM_BALANCE_WATCH_MINUTES: how often the always-on poller reads the balance (scripts/poller_daemon.py)
DEFAULT_DROP_ALERT_USD = 0.20       # env LLM_BALANCE_DROP_ALERT_USD: a fall of MORE than this between two readings alerts at once
CHARS_PER_TOKEN = 3.5                # prompt size -> tokens when DeepSeek never answered (a timeout): an ESTIMATE
ASSUMED_TOOL_TOKENS = {"deepseek_read_url": 12000, "deepseek_web_search": 3000}     # what a tool call adds to the context (measured 2026-12: page reads 7k-19k tokens, searches ~2-3k)

# USD per 1M tokens
_DEEPSEEK = {"off": {"hit": 0.003, "miss": 0.15, "out": 0.6}, "peak": {"hit": 0.006, "miss": 0.30, "out": 1.2}}


DEFAULT_RATE_WINDOW_MINUTES = 15
DEFAULT_RATE_ALERT_CALLS = 20
DEFAULT_REPEAT_WINDOW_MINUTES = 30
DEFAULT_REPEAT_ALERT_COUNT = 5
DEFAULT_REALERT_MINUTES = 60

# DELIBERATE TEST TRAFFIC (2026-11-14). A generation-heavy build session (scripts/
# voice_compare.py, a batch of retries while tuning a prompt) tripped the rate alert at
# 20 calls/15min -- correctly by the numbers, uselessly in practice. Raising the threshold
# is the wrong fix: the real incident ran ~3,200 calls/day, i.e. ~33 per 15 minutes, so any
# threshold high enough to stay quiet during a build session (say 60) would have missed it.
# Instead a script declares itself with tag_session(); its calls are stored with a non-NULL
# `source` and left out of the rate and repeated-prompt alerts and the daily call COUNT
# (production code never tags, so the poller/collect cycle are watched exactly as before).
# Tagged calls are NOT unwatched: they still count toward the spend guard (real money), and
# a tagged session making TAGGED_RATE_MULTIPLIER x the rate threshold in one window still
# alerts -- a bugged test script looping is a runaway like any other.
TAGGED_RATE_MULTIPLIER = 10
_SOURCE: str | None = os.environ.get("LLM_USAGE_SOURCE") or None


def tag_session(source: str | None) -> None:
    """Mark every LLM call made by this PROCESS from now on as deliberate test/dev
    traffic (see the comment above). Call once at the top of a script. Setting the env
    var LLM_USAGE_SOURCE=<name> does the same for an ad-hoc script with no code change.
    Never call this from the collect cycle or the poller."""
    global _SOURCE
    _SOURCE = source or None


@contextmanager
def tagged(source: str):
    """Mark the LLM calls made inside the `with` block (and only those) as deliberate BULK traffic, exactly like tag_session() does for a whole process. For a batch classification pass (a library
    collector sending a few hundred items to the model in groups) the rate alert's 20-calls-in-15-minutes is a false alarm by construction: such a pass makes one call per group by design. The calls still count toward the spend guard
    and a tagged burst of 10x the threshold still alerts. Production traffic outside the block stays watched exactly as before."""
    global _SOURCE
    prev = _SOURCE
    _SOURCE = source
    try:
        yield
    finally:
        _SOURCE = prev


# ------------------------------------------------------------------------------------------------ failed calls
ACCOUNT_ERRORS = {"http_401", "http_402"}      # the ACCOUNT refuses (no balance / bad key): every other call fails the same way, and the item is not at fault
_state = threading.local()


def classify_error(exc) -> str:
    """A short label for why a call failed: http_402 (insufficient balance), http_429, http_5xx, timeout, connection, error. pipeline.http.post_json raises a RuntimeError whose text carries the status."""
    msg = str(exc)
    m = re.search(r"\b([45]\d\d)\s+(?:Client|Server)\s+Error", msg) or re.search(r"\b([45]\d\d)\b", msg)
    if m:
        return f"http_{m.group(1)}"
    low = msg.lower()
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "connection" in low:
        return "connection"
    return "error"


def begin_read() -> None:
    """Start of one offer read: forget the errors of the previous one (this thread)."""
    _state.errors = []
    _state.blocked_at = None


def note_api_error(kind: str) -> None:
    errs = getattr(_state, "errors", None)
    if errs is None:
        errs = _state.errors = []
    errs.append(kind)
    del errs[:-50]
    if kind in ACCOUNT_ERRORS:
        _state.blocked_at = time.monotonic()


def read_errors() -> list[str]:
    """The API errors since begin_read() (e.g. ['http_402', 'http_402']); empty when every call got an answer."""
    return list(getattr(_state, "errors", None) or [])


def account_blocked() -> bool:
    """True for two minutes after the account refused a call (402/401): the remaining stages of a read skip the network instead of failing one by one."""
    t = getattr(_state, "blocked_at", None)
    return t is not None and time.monotonic() - t < 120


class CeilingReached(RuntimeError):
    """A non-essential call refused because the daily ceiling was reached (see nonessential_blocked)."""


NOT_THE_ITEMS_FAULT = ACCOUNT_ERRORS | {"blocked", "ceiling"}      # reasons a read failed that say nothing about the offer itself


def _attempt_kinds(exc) -> list[str]:
    msgs = getattr(exc, "attempt_errors", None) or [str(exc)]
    return [classify_error(m) for m in msgs]


def _billable(kind: str) -> bool:
    """A request that never got an answer MAY have been generated and billed (timeout, a dropped connection, a 5xx); a 4xx (no balance, bad key, bad request, rate limit) was refused first."""
    return kind in ("timeout", "connection", "error") or kind.startswith("http_5")


def record_failure(conn, *, provider: str, model: str, category: str | None, prompt_hash: str | None, exc, prompt_chars: int | None = None, tools: list | None = None) -> str:
    """A call that raised: remember the error kind for the reader and store EVERY failed attempt (one row each; earlier ones as 'kind:retry') with an estimated cost where it may have been billed. Returns the last kind."""
    kinds = _attempt_kinds(exc)
    est_tokens = None
    if prompt_chars is not None:
        est_tokens = int(prompt_chars / CHARS_PER_TOKEN) + sum(ASSUMED_TOOL_TOKENS.get((t or {}).get("type"), 0) for t in (tools or []))
    for i, kind in enumerate(kinds):
        note_api_error(kind)
        usage = {"prompt_tokens": est_tokens, "cache_hit_tokens": 0, "completion_tokens": 0} if (est_tokens and _billable(kind)) else None
        record(conn, provider=provider, model=model, category=category, usage=usage, ok=False, prompt_hash=prompt_hash, error=kind if i == len(kinds) - 1 else f"{kind}:retry")
    return kinds[-1]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _is_deepseek_peak(ts: datetime) -> bool:
    return ts.weekday() < 5 and ts.hour in (1, 2, 3, 6, 7, 8, 9)


def estimate_cost_usd(provider: str, usage: dict | None, now: datetime | None = None) -> float | None:
    if not usage:
        return None
    now = now or datetime.now(timezone.utc)
    if provider == "deepseek":
        r = _DEEPSEEK["peak" if _is_deepseek_peak(now) else "off"]
        hit = usage.get("cache_hit_tokens") or 0
        miss = (usage.get("prompt_tokens") or 0) - hit
        return (hit * r["hit"] + miss * r["miss"] + (usage.get("completion_tokens") or 0) * r["out"]) / 1e6
    return 0.0  # gemini free tier / any provider without a rate yet


def prompt_fingerprint(prompt: str) -> str:
    return hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]


def record(conn, *, provider: str, model: str, category: str | None, usage: dict | None, ok: bool,
           prompt_hash: str | None = None, error: str | None = None) -> None:
    """Log one LLM call (successful or not) and run the spend/call-count
    guards. Must never raise into the caller: a metering failure must not
    take a real write down with it -- but it logs loudly, never silently."""
    try:
        cost = estimate_cost_usd(provider, usage)
        u = usage or {}
        with dict_cursor(conn) as cur:
            cur.execute(
                """INSERT INTO llm_usage (provider, model, category, prompt_tokens, cache_hit_tokens,
                                          completion_tokens, est_cost_usd, ok, prompt_hash, source, error)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (provider, model, category, u.get("prompt_tokens"), u.get("cache_hit_tokens"),
                 u.get("completion_tokens"), cost, ok, prompt_hash, _SOURCE, error),
            )
        conn.commit()
        _check_anomaly(conn)
        _check_daily(conn)
        if not ok:
            _check_failures(conn)
    except Exception:
        logger.exception("llm_usage: could not record/check usage (call itself is unaffected)")
        try:
            conn.rollback()
        except Exception:
            pass


def today_totals(conn) -> dict:
    with dict_cursor(conn) as cur:
        cur.execute(
            """SELECT COUNT(*) FILTER (WHERE source IS NULL AND COALESCE(error, '') NOT LIKE '%:retry') AS calls,
                      COUNT(*) FILTER (WHERE source IS NOT NULL AND COALESCE(error, '') NOT LIKE '%:retry') AS tagged_calls,
                      COALESCE(SUM(est_cost_usd), 0)::float AS spend,
                      COALESCE(SUM(est_cost_usd) FILTER (WHERE source IS NULL), 0)::float AS untagged_spend,
                      COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                      COALESCE(SUM(completion_tokens), 0) AS completion_tokens
               FROM llm_usage WHERE (ts AT TIME ZONE 'UTC')::date = (now() AT TIME ZONE 'UTC')::date"""
        )
        return dict(cur.fetchone())


def _alert_once_per_day(conn, kind: str, text: str) -> bool:
    """Claim today's slot for this kind, send, and release the claim if the
    send fails so the next call retries instead of the alert being lost."""
    with dict_cursor(conn) as cur:
        cur.execute(
            """INSERT INTO llm_spend_alerts (day, kind) VALUES ((now() AT TIME ZONE 'UTC')::date, %s)
               ON CONFLICT DO NOTHING RETURNING kind""",
            (kind,),
        )
        claimed = cur.fetchone() is not None
    conn.commit()
    if not claimed:
        return False
    chat_id = os.environ.get("TELEGRAM_OPERATOR_CHAT_ID")
    try:
        if not chat_id:
            raise RuntimeError("TELEGRAM_OPERATOR_CHAT_ID is not set")
        send_message(chat_id, text)
        logger.error("llm_usage: ALERT sent (%s): %s", kind, text.replace("\n", " | "))
        return True
    except Exception:
        logger.exception("llm_usage: could not send %s alert -- releasing the slot so it retries", kind)
        with dict_cursor(conn) as cur:
            cur.execute("DELETE FROM llm_spend_alerts WHERE day = (now() AT TIME ZONE 'UTC')::date AND kind = %s", (kind,))
        conn.commit()
        return False


def _realert_claim(conn, kind: str, key: str, now: datetime, realert_minutes: float):
    """Atomically claim the right to alert for (kind, key): True if never
    alerted, or last alerted at least `realert_minutes` ago. Returns
    (claimed, previous_alerted_at) so a failed send can put things back."""
    with dict_cursor(conn) as cur:
        cur.execute("SELECT last_alerted_at FROM llm_anomaly_alerts WHERE kind = %s AND key = %s", (kind, key))
        row = cur.fetchone()
        prev = row["last_alerted_at"] if row else None
        cur.execute(
            """INSERT INTO llm_anomaly_alerts (kind, key, last_alerted_at) VALUES (%s, %s, %s)
               ON CONFLICT (kind, key) DO UPDATE SET last_alerted_at = EXCLUDED.last_alerted_at
                 WHERE llm_anomaly_alerts.last_alerted_at <= %s - make_interval(secs => %s)
               RETURNING key""",
            (kind, key, now, now, realert_minutes * 60.0),
        )
        claimed = cur.fetchone() is not None
    conn.commit()
    return claimed, prev


def _send_anomaly_alert(conn, kind: str, key: str, text: str, now: datetime, realert_minutes: float) -> bool:
    claimed, prev = _realert_claim(conn, kind, key, now, realert_minutes)
    if not claimed:
        return False
    chat_id = os.environ.get("TELEGRAM_OPERATOR_CHAT_ID")
    try:
        if not chat_id:
            raise RuntimeError("TELEGRAM_OPERATOR_CHAT_ID is not set")
        send_message(chat_id, text)
        logger.error("llm_usage: ANOMALY ALERT sent (%s/%s): %s", kind, key, text.replace("\n", " | "))
        return True
    except Exception:
        logger.exception("llm_usage: could not send %s anomaly alert -- restoring state so it retries", kind)
        with dict_cursor(conn) as cur:
            if prev is None:
                cur.execute("DELETE FROM llm_anomaly_alerts WHERE kind = %s AND key = %s", (kind, key))
            else:
                cur.execute("UPDATE llm_anomaly_alerts SET last_alerted_at = %s WHERE kind = %s AND key = %s",
                            (prev, kind, key))
        conn.commit()
        return False


def _check_anomaly(conn, now: datetime | None = None) -> None:
    """Near-real-time rate + repeated-prompt guards. `now` is injectable so the
    re-alert cadence can be tested by simulation instead of waiting hours."""
    now = now or datetime.now(timezone.utc)
    rate_win = _env_float("LLM_RATE_WINDOW_MINUTES", DEFAULT_RATE_WINDOW_MINUTES)
    rate_cap = int(_env_float("LLM_RATE_ALERT_CALLS", DEFAULT_RATE_ALERT_CALLS))
    rep_win = _env_float("LLM_REPEAT_WINDOW_MINUTES", DEFAULT_REPEAT_WINDOW_MINUTES)
    rep_cap = int(_env_float("LLM_REPEAT_ALERT_COUNT", DEFAULT_REPEAT_ALERT_COUNT))
    realert = _env_float("LLM_REALERT_MINUTES", DEFAULT_REALERT_MINUTES)

    with dict_cursor(conn) as cur:
        cur.execute(
            """SELECT COUNT(*) FILTER (WHERE source IS NULL AND COALESCE(error, '') NOT LIKE '%%:retry') AS calls,
                      COUNT(*) FILTER (WHERE source IS NOT NULL AND COALESCE(error, '') NOT LIKE '%%:retry') AS tagged_calls,
                      COALESCE(SUM(est_cost_usd) FILTER (WHERE source IS NULL), 0)::float AS spend,
                      COALESCE(SUM(est_cost_usd) FILTER (WHERE source IS NOT NULL), 0)::float AS tagged_spend
               FROM llm_usage WHERE ts > %s AND ts <= %s""",
            (now - timedelta(minutes=rate_win), now),
        )
        w = dict(cur.fetchone())
        cur.execute(
            """SELECT prompt_hash, COUNT(*) AS n, MAX(category) AS category,
                      COALESCE(SUM(est_cost_usd), 0)::float AS spend, MIN(ts) AS first_ts
               FROM llm_usage WHERE ts > %s AND ts <= %s AND prompt_hash IS NOT NULL AND source IS NULL AND COALESCE(error, '') NOT LIKE '%%:retry'
               GROUP BY prompt_hash HAVING COUNT(*) >= %s ORDER BY n DESC""",
            (now - timedelta(minutes=rep_win), now, rep_cap),
        )
        repeats = cur.fetchall()

    if w["calls"] >= rate_cap:
        _send_anomaly_alert(
            conn, "rate", "all",
            f"🚨 <b>LLM call-rate anomaly</b>\n{w['calls']} LLM calls in the last {rate_win:g} minutes "
            f"(alert at {rate_cap}; normal use is a few calls an hour). ~${w['spend']:.3f} in that window.\n"
            f"Something may be looping -- check the Railway poller logs now. "
            f"I'll repeat this every {realert:g} min while it continues.",
            now, realert,
        )
    tagged_cap = rate_cap * TAGGED_RATE_MULTIPLIER
    if w["tagged_calls"] >= tagged_cap:
        _send_anomaly_alert(
            conn, "rate", "tagged",
            f"🚨 <b>Tagged (dev/test) LLM session is running away</b>\n{w['tagged_calls']} tagged calls in the "
            f"last {rate_win:g} minutes (alert at {tagged_cap}). ~${w['tagged_spend']:.3f} in that window.\n"
            f"A script that called tag_session() is looping -- stop it. This is NOT the poller. "
            f"I'll repeat this every {realert:g} min while it continues.",
            now, realert,
        )
    for r in repeats:
        _send_anomaly_alert(
            conn, "repeat", r["prompt_hash"],
            f"🔁 <b>Same LLM prompt sent {r['n']}x in {rep_win:g} minutes</b>\n"
            f"Category: {r['category'] or '?'} · prompt {r['prompt_hash']} · ~${r['spend']:.4f} so far. "
            f"A normal write sends a given prompt once (a capped retry sends it up to 3x).\n"
            f"This is the shape of a retry loop -- check the Railway poller logs now. "
            f"I'll repeat this every {realert:g} min while it continues.",
            now, realert,
        )


def _check_failures(conn, now: datetime | None = None) -> None:
    """Failed calls (any caller, tagged or not): LLM_FAILURE_ALERT_COUNT within LLM_FAILURE_WINDOW_MINUTES alerts, and repeats every LLM_FAILURE_REALERT_MINUTES while it continues."""
    now = now or datetime.now(timezone.utc)
    win = _env_float("LLM_FAILURE_WINDOW_MINUTES", DEFAULT_FAILURE_WINDOW_MINUTES)
    cap = int(_env_float("LLM_FAILURE_ALERT_COUNT", DEFAULT_FAILURE_ALERT_COUNT))
    realert = _env_float("LLM_FAILURE_REALERT_MINUTES", DEFAULT_FAILURE_REALERT_MINUTES)
    with dict_cursor(conn) as cur:
        cur.execute(
            """SELECT COALESCE(error, 'unknown') AS error, COUNT(*) AS n, string_agg(DISTINCT COALESCE(category, '?'), ', ') AS categories
               FROM llm_usage WHERE ok = FALSE AND ts > %s AND ts <= %s AND COALESCE(error, '') NOT LIKE '%%:retry' GROUP BY 1 ORDER BY n DESC""",
            (now - timedelta(minutes=win), now),
        )
        rows = [dict(r) for r in cur.fetchall()]
    total = sum(r["n"] for r in rows)
    if total < cap:
        return
    by = ", ".join(f"{r['error']} x{r['n']}" for r in rows)
    cats = ", ".join(sorted({c for r in rows for c in (r["categories"] or "").split(", ") if c}))
    out_of_balance = any(r["error"] == "http_402" for r in rows)
    _send_anomaly_alert(
        conn, "failures", "all",
        f"⚠️ <b>LLM calls are failing</b>\n{total} failed calls in the last {win:g} minutes ({by}); categories: {cats}.\n"
        + ("HTTP 402 = DeepSeek says the balance is insufficient: top up at platform.deepseek.com. " if out_of_balance else "Check the Railway poller/cycle logs. ")
        + "Earn Stack offers read while this lasts are NOT cached as final: they are read again at the next pre-read or tap.\n"
        + f"I'll repeat this every {realert:g} min while it continues.",
        now, realert,
    )


_ceiling_cache: dict = {"at": 0.0, "hit": False}


def ceiling_usd() -> float:
    return _env_float("LLM_DAILY_CEILING_USD", DEFAULT_DAILY_CEILING_USD)


def ceiling_state(conn) -> dict:
    """{'spend': today's logged spend, 'balance_drop': how far the balance fell since the start of the UTC day (0 without readings or after a top-up), 'hit': either one at or past the ceiling}."""
    cap = ceiling_usd()
    with dict_cursor(conn) as cur:
        cur.execute("SELECT COALESCE(SUM(est_cost_usd), 0)::float AS s FROM llm_usage WHERE (ts AT TIME ZONE 'UTC')::date = (now() AT TIME ZONE 'UTC')::date")
        spend = cur.fetchone()["s"]
        cur.execute("""SELECT balance_usd::float AS b FROM llm_balance_log WHERE ts < date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' ORDER BY ts DESC LIMIT 1""")
        start = cur.fetchone()
        cur.execute("SELECT balance_usd::float AS b FROM llm_balance_log ORDER BY ts DESC LIMIT 1")
        last = cur.fetchone()
    drop = max(start["b"] - last["b"], 0.0) if (start and last) else 0.0
    return {"spend": spend, "balance_drop": drop, "hit": spend >= cap or drop >= cap}


def ceiling_hit(conn) -> bool:
    """Cached for 30 s per process: is the daily ceiling reached? On any error: False (a broken guard must not stop essential work), logged."""
    now = time.monotonic()
    if now - _ceiling_cache["at"] < 30:
        return _ceiling_cache["hit"]
    try:
        hit = ceiling_state(conn)["hit"]
    except Exception:
        logger.exception("llm_usage: could not evaluate the daily ceiling")
        try:
            conn.rollback()
        except Exception:
            pass
        hit = False
    _ceiling_cache.update(at=now, hit=hit)
    return hit


def nonessential_blocked(conn) -> bool:
    """True when the calls being made now are non-essential (tagged as an Earn Stack pre-read, a library / joke check) and the daily ceiling is reached."""
    return _SOURCE in NONESSENTIAL_SOURCES and ceiling_hit(conn)


def guard_nonessential(conn) -> None:
    if nonessential_blocked(conn):
        raise CeilingReached(f"daily LLM ceiling ${ceiling_usd():g} reached: non-essential call ({_SOURCE}) refused until the next UTC day")


def _check_daily(conn) -> None:
    spend_cap = _env_float("LLM_DAILY_SPEND_ALERT_USD", DEFAULT_DAILY_SPEND_ALERT_USD)
    calls_cap = int(_env_float("LLM_DAILY_CALLS_ALERT", DEFAULT_DAILY_CALLS_ALERT))
    t = today_totals(conn)
    if t["spend"] >= ceiling_usd():
        _ceiling_cache.update(at=time.monotonic(), hit=True)
        _alert_once_per_day(
            conn, "ceiling",
            f"⛔ <b>Daily LLM ceiling reached</b>\nLogged spend today (UTC): ${t['spend']:.3f} (ceiling ${ceiling_usd():g}). Non-essential calls are stopped until 00:00 UTC: Earn Stack pre-reads and the library / joke checks. "
            f"Taps (reads and writes for an approved card) still work.\nA normal day is about $0.015: look for a loop or a changed price.",
        )
    if t["spend"] >= spend_cap:
        _alert_once_per_day(
            conn, "spend",
            f"💸 <b>LLM spend alert</b>\nEstimated spend today (UTC): ${t['spend']:.3f} (threshold ${spend_cap:g}) -- "
            f"{t['calls']} production calls (${t['untagged_spend']:.4f}) + {t['tagged_calls']} tagged dev/test calls.\n"
            + ("Almost all of it is tagged dev/test traffic (build/test sessions), not a loop. "
               if t["untagged_spend"] < spend_cap / 2 else
               "Production calls alone are a large share of it -- something may be looping; check the Railway poller logs for repeated write failures. ")
            + "A normal production day is well under a cent.",
        )
    if t["calls"] >= calls_cap:
        _alert_once_per_day(
            conn, "calls",
            f"🔁 <b>LLM call-count alert</b>\n{t['calls']} LLM calls so far today (UTC), threshold {calls_cap}. "
            f"A normal day is single digits to low tens. Counts failed calls too.\n"
            f"Something may be looping -- check the Railway poller logs.",
        )


def fetch_deepseek_balance() -> dict | None:
    """{'balance': float (USD, 2 decimals as DeepSeek reports it), 'available': bool|None} from DeepSeek's /user/balance, or None without a key / USD entry."""
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        return None
    resp = requests.get("https://api.deepseek.com/user/balance",
                        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=20)
    resp.raise_for_status()
    body = resp.json()
    for info in body.get("balance_infos", []):
        if info.get("currency") == "USD":
            return {"balance": float(info["total_balance"]), "available": body.get("is_available")}
    return None


def fetch_deepseek_balance_usd() -> float | None:
    got = fetch_deepseek_balance()
    return got["balance"] if got else None


def log_balance(conn, balance: float, available: bool | None) -> dict | None:
    """Store this reading (llm_balance_log) with the estimated spend since the previous one: balance falling faster than the estimate says is the thing to catch. Returns the previous reading
    {'ts', 'balance', 'logged_spend' (estimated since it)} or None for the first."""
    with dict_cursor(conn) as cur:
        cur.execute("SELECT ts, balance_usd FROM llm_balance_log ORDER BY ts DESC LIMIT 1")
        prev = cur.fetchone()
        est = None
        if prev:
            cur.execute("SELECT COALESCE(SUM(est_cost_usd), 0)::float AS s FROM llm_usage WHERE ts > %s", (prev["ts"],))
            est = cur.fetchone()["s"]
        cur.execute("INSERT INTO llm_balance_log (balance_usd, is_available, est_spend_since_prev, prev_balance_usd) VALUES (%s, %s, %s, %s)",
                    (balance, available, est, prev["balance_usd"] if prev else None))
    conn.commit()
    return {"ts": prev["ts"], "balance": float(prev["balance_usd"]), "logged_spend": est} if prev else None


def _minutes_since_last_reading(conn) -> float | None:
    with dict_cursor(conn) as cur:
        cur.execute("SELECT EXTRACT(EPOCH FROM now() - MAX(ts))::float AS s FROM llm_balance_log")
        row = cur.fetchone()
    return row["s"] / 60.0 if row and row["s"] is not None else None


def _check_drop(conn, prev: dict | None, balance: float, now: datetime | None = None) -> None:
    """A fall of MORE than LLM_BALANCE_DROP_ALERT_USD between two readings: one alert per fall (keyed on the earlier reading)."""
    if not prev:
        return
    threshold = _env_float("LLM_BALANCE_DROP_ALERT_USD", DEFAULT_DROP_ALERT_USD)
    drop = round(prev["balance"] - balance, 4)
    if drop <= threshold:
        return
    now = now or datetime.now(timezone.utc)
    minutes = (now - prev["ts"]).total_seconds() / 60.0
    logged = prev.get("logged_spend") or 0.0
    verdict = ("My log accounts for almost none of it: something else is using the key. Delete it at platform.deepseek.com and set a new one in Railway."
               if logged < drop / 2 else "My log accounts for most of it: the bot itself is spending this (check the poller and cycle logs for a loop).")
    _send_anomaly_alert(
        conn, "balance_drop", prev["ts"].isoformat(),
        f"🚨 <b>DeepSeek balance dropped ${drop:.2f} in {minutes:.0f} minutes</b>\n${prev['balance']:.2f} → ${balance:.2f}. Calls I logged in that time: ${logged:.4f}.\n{verdict}",
        now, 10 ** 6,
    )


def _alert_balance_ceiling(conn) -> None:
    """The balance itself fell the daily ceiling since 00:00 UTC (the log may not show it): say so; ceiling_state() already refuses the non-essential calls."""
    _ceiling_cache["at"] = 0.0
    st = ceiling_state(conn)
    if st["balance_drop"] >= ceiling_usd():
        _ceiling_cache.update(at=time.monotonic(), hit=True)
        _alert_once_per_day(
            conn, "ceiling_balance",
            f"⛔ <b>The balance fell ${st['balance_drop']:.2f} today</b> (ceiling ${ceiling_usd():g}); the calls I logged add up to only ${st['spend']:.3f}. "
            "Non-essential calls (Earn Stack pre-reads, library / joke checks) are stopped until 00:00 UTC. Something is spending that the log does not see: compare the DeepSeek dashboard, and rotate the key if it is not this bot.",
        )


def record_balance(conn, got: dict) -> None:
    """One reading: store it, then the drop alert, the tier alerts and the balance-based ceiling."""
    prev = None
    try:
        prev = log_balance(conn, got["balance"], got["available"])
    except Exception:
        logger.exception("llm_usage: could not store the balance reading")
        try:
            conn.rollback()
        except Exception:
            pass
    _check_drop(conn, prev, got["balance"])
    _check_balance(conn, got["balance"], got["available"])
    try:
        _alert_balance_ceiling(conn)
    except Exception:
        logger.exception("llm_usage: could not evaluate the balance ceiling")
        conn.rollback()


def _read_balance(conn) -> dict | None:
    """fetch_deepseek_balance(); a rejected key (401) is alerted here, it would otherwise only be a line in a log."""
    try:
        return fetch_deepseek_balance()
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            _alert_once_per_day(
                conn, "key_rejected",
                "🔑 <b>DeepSeek rejects the API key</b> (HTTP 401). No pre-reads and no writes work until DEEPSEEK_API_KEY in Railway (all three services) holds a valid key.",
            )
        raise


def watch_balance(conn) -> float | None:
    """The poller's reading, every LLM_BALANCE_WATCH_MINUTES. Never raises. Returns the balance read."""
    try:
        got = _read_balance(conn)
        if got is None:
            return None
        record_balance(conn, got)
        return got["balance"]
    except Exception:
        logger.exception("llm_usage: balance watch failed")
        try:
            conn.rollback()
        except Exception:
            pass
        return None


def runway(conn, balance: float) -> dict:
    """Days the balance lasts at the current rate. Two rates: ESTIMATED (7 days of llm_usage / 7) and MEASURED (the balance's own drops in llm_balance_log over the last 14 days, top-ups ignored; needs >= 2 days
    and 3 readings, DeepSeek reports the balance to the cent so a shorter span is noise). The larger one is used, so a drain the estimate misses shortens the runway instead of hiding."""
    with dict_cursor(conn) as cur:
        cur.execute("SELECT COALESCE(SUM(est_cost_usd), 0)::float AS s FROM llm_usage WHERE ts > now() - interval '7 days'")
        est = cur.fetchone()["s"] / 7.0
        cur.execute("SELECT ts, balance_usd::float AS b FROM llm_balance_log WHERE ts > now() - interval '14 days' ORDER BY ts")
        rows = [dict(r) for r in cur.fetchall()]
    measured = None
    if len(rows) >= 3:
        span = (rows[-1]["ts"] - rows[0]["ts"]).total_seconds() / 86400.0
        if span >= 2:
            measured = sum(max(a["b"] - b["b"], 0.0) for a, b in zip(rows, rows[1:])) / span
    burn = max(est, measured or 0.0)
    days = (balance / burn) if burn >= 0.001 and balance > 0 else None
    return {"est_per_day": est, "measured_per_day": measured, "burn_per_day": burn, "days": days}


def runway_text(r: dict) -> str:
    if r["days"] is None:
        return "Runway: no measurable spend yet."
    t = f"Runway: about {r['days']:.0f} days at ${r['burn_per_day']:.3f}/day (estimated from calls ${r['est_per_day']:.3f}/day"
    t += f"; measured from the balance ${r['measured_per_day']:.3f}/day)." if r["measured_per_day"] is not None else "; no balance history long enough to measure yet)."
    if r["measured_per_day"] is not None and r["measured_per_day"] > 2 * r["est_per_day"] + 0.01:
        t += " The balance is falling faster than the recorded calls explain."
    return t


def _tiers() -> list[float]:
    out = []
    for part in os.environ.get("LLM_BALANCE_TIERS", DEFAULT_BALANCE_TIERS).split(","):
        try:
            out.append(float(part))
        except ValueError:
            pass
    return sorted(out) or [0.5]


def _check_balance(conn, balance: float, available: bool | None) -> None:
    """balance_out (zero, negative, or DeepSeek says unavailable), else the LOWEST tier the balance is under: $0.15 sends the $0.20 alert, not three. Each kind at most once per UTC day."""
    if balance <= 0 or available is False:
        _alert_once_per_day(
            conn, "balance_out",
            f"🛑 <b>DeepSeek balance is exhausted</b>\n${balance:.2f} left"
            + (" (DeepSeek reports the account unavailable)" if available is False else "") + ". Every call fails (HTTP 402) until it is topped up at platform.deepseek.com: "
            "no Earn Stack pre-reads, no writes. Offers read in the meantime are not cached as final, they are read again once it works.",
        )
        return
    crossed = [t for t in _tiers() if balance < t]
    if not crossed:
        return
    tier = crossed[0]
    _alert_once_per_day(
        conn, f"balance_{tier:.2f}",
        f"🪫 <b>DeepSeek balance low</b>\n${balance:.2f} left (alert tier ${tier:.2f}). " + runway_text(runway(conn, balance)) + "\nTop up at platform.deepseek.com.",
    )


def run_checks(conn) -> None:
    """Once per collect cycle: re-run the daily guards (covers a cycle with no LLM calls) and the balance alerts. The poller stores the readings every 15 minutes (watch_balance); the cycle stores one only
    when the last is more than 30 minutes old (the poller is down). Never raises."""
    try:
        _check_daily(conn)
        got = _read_balance(conn)
        if got is None:
            return
        age = _minutes_since_last_reading(conn)
        if age is None or age > 30:
            record_balance(conn, got)
        else:
            _check_balance(conn, got["balance"], got["available"])
            _alert_balance_ceiling(conn)
    except Exception:
        logger.exception("llm_usage: run_checks failed")
