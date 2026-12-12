-- Multi-Channel Intelligence & Content Bot — schema
-- Run once against the Supabase Postgres instance (see README for how).
-- Every table here is config-driven: adding a category or channel is a row insert,
-- never a schema change.

CREATE TABLE IF NOT EXISTS sources (
    id SERIAL PRIMARY KEY,
    category TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,          -- 'api', 'rss', 'scrape'
    config JSONB NOT NULL,
    enabled BOOLEAN DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS raw_items (
    id SERIAL PRIMARY KEY,
    source_id INT REFERENCES sources(id),
    category TEXT NOT NULL,
    external_id TEXT NOT NULL,
    payload JSONB NOT NULL,
    collected_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (source_id, external_id)
);

-- Category-level config: thresholds, weights, cooldowns, model choice — all tunable, no hardcoding
CREATE TABLE IF NOT EXISTS category_config (
    category TEXT PRIMARY KEY,
    score_weights JSONB NOT NULL,        -- impact/novelty/credibility/actionability weights
    review_threshold NUMERIC DEFAULT 50, -- filters what enters the digest AND what reaches an LLM at all
    cooldown_hours NUMERIC DEFAULT 6,    -- suppress same-topic repeats within this window
    soft_daily_cap INT,                   -- optional pacing cap, NULL = no cap
    triage_model TEXT DEFAULT 'deepseek-v4-flash',  -- or 'gemini-2.5-flash-lite', or 'template' for zero-LLM categories
    write_model TEXT DEFAULT 'deepseek-v4-flash',
    label TEXT,                                    -- notification eyebrow / routing header, e.g. "🌾 DEFI YIELDS"
    voice TEXT,                                     -- e.g. 'educational', 'market_summary', 'opportunity_framed'
    prompt_notes TEXT,                               -- freeform voice/framing notes fed into the write prompt (Section 8)
    -- Subscriber-facing post template fields (2026-09-10 delivery/formatting
    -- overhaul). emoji is the single leading emoji on every post's title line
    -- (Section 8's one-emoji budget). display_label/hashtags are config, not
    -- hardcoded, so wording can change without a redeploy — display_label is
    -- metadata (may differ from the internal `category` key, which stays
    -- unchanged so scoring/dedup/history are unaffected) rather than rendered
    -- in the post body itself, since post titles must be item-specific, never
    -- a category label.
    emoji TEXT,
    display_label TEXT,
    hashtags TEXT[],
    -- Raw-collection noise floor in USD, DB-tunable (2026-09-10, Phase 2 whale
    -- movements) — unlike defi_yields' MIN_TVL_USD (a hardcoded module
    -- constant), this lives in config specifically so it can be tuned without
    -- a redeploy ("tune down if daily volume turns out too thin" — operator
    -- direction). NULL for categories that don't need a dollar-value floor.
    collect_min_usd NUMERIC
);

-- Channel-level config
CREATE TABLE IF NOT EXISTS channel_config (
    channel TEXT PRIMARY KEY,
    categories TEXT[] NOT NULL,
    region_profile TEXT DEFAULT 'default',
    soft_daily_cap INT,
    -- Kept for potential future reactivation of direct publishing, but unused
    -- as of 2026-09-10: the bot never posts to channels directly anymore (see
    -- pipeline/publish.py) — the operator forwards the labeled text themselves.
    chat_id TEXT,
    display_name TEXT   -- human-readable name for the label header, e.g. "Crypto Notebook"
);

-- Migration for a DB that already has the old column name from an earlier apply
-- of this schema (harmless no-op on a fresh database).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'channel_config' AND column_name = 'telegram_chat_id'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'channel_config' AND column_name = 'chat_id'
    ) THEN
        ALTER TABLE channel_config RENAME COLUMN telegram_chat_id TO chat_id;
    END IF;
END $$;

-- Migration for a DB from before display_name existed (CREATE TABLE IF NOT
-- EXISTS is a no-op on an existing table, so new columns need an explicit
-- ALTER — harmless no-op on a fresh database via IF NOT EXISTS on the column).
ALTER TABLE channel_config ADD COLUMN IF NOT EXISTS display_name TEXT;

-- Migration for a DB from before the post-template fields existed on
-- category_config (same reasoning as display_name above).
ALTER TABLE category_config ADD COLUMN IF NOT EXISTS emoji TEXT;
ALTER TABLE category_config ADD COLUMN IF NOT EXISTS display_label TEXT;
ALTER TABLE category_config ADD COLUMN IF NOT EXISTS hashtags TEXT[];

-- Migration for a DB from before the header/content message split existed.
ALTER TABLE post_previews ADD COLUMN IF NOT EXISTS content_message_id BIGINT;

-- Migration for a DB from before collect_min_usd existed.
ALTER TABLE category_config ADD COLUMN IF NOT EXISTS collect_min_usd NUMERIC;

-- Extension 2026-09-11: lets an operator explicitly hold specific candidates
-- back from notification -- e.g. "send me 3-4 first so I can gauge write
-- quality before releasing the rest" -- in a way that actually survives a
-- real collect/notify cycle. A prior attempt at this pacing used a one-off
-- local monkeypatch of get_new_candidates scoped to a single manual script
-- invocation; the very next real notify() run (via a normal Collect
-- workflow trigger) knew nothing about it and released everything at once.
-- Lesson: anything that only exists in a manual invocation isn't real,
-- since production only ever sees the DB. `held` is checked by
-- select_candidates.get_new_candidates alongside the existing
-- already-notified/cooldown/soft-cap gates; nothing in collect/score ever
-- sets it automatically -- it's operator-only, toggled via
-- scripts/hold_candidates.py (or directly in Supabase).
ALTER TABLE raw_items ADD COLUMN IF NOT EXISTS held BOOLEAN NOT NULL DEFAULT FALSE;

-- Extension 2026-09-11 (gems_security category + defi_yields retrofit): shared
-- cache for GoPlus Token Security API results, keyed by the actual contract
-- (not by pool or raw_item) so the same token appearing in many pools -- or the
-- same pool reappearing across cycles -- costs one real API call, ever, not one
-- per sighting. Live-measured, keyless GoPlus rate limit: ~10 requests per
-- ~30-45s window per IP (pipeline/goplus.py has the full measurement writeup).
-- With ~3,400 unique (chain, token) pairs above defi_yields' own $100k TVL
-- floor and a conservative per-run screening budget, this cache is what makes
-- the ramp-up to full coverage converge over days instead of restarting from
-- zero every 4-hour cycle.
CREATE TABLE IF NOT EXISTS token_security_cache (
    chain_id INT NOT NULL,
    contract_address TEXT NOT NULL,
    result JSONB,              -- NULL means "checked, GoPlus had no data" (still cached -- distinct from never-checked)
    checked_at TIMESTAMPTZ DEFAULT now(),
    PRIMARY KEY (chain_id, contract_address)
);

-- Score per item, per its OWN category — never cross-category
CREATE TABLE IF NOT EXISTS scores (
    id SERIAL PRIMARY KEY,
    raw_item_id INT REFERENCES raw_items(id),
    category TEXT NOT NULL,
    score NUMERIC NOT NULL,
    score_breakdown JSONB,
    scored_at TIMESTAMPTZ DEFAULT now()
);

-- One notification batch, sent whenever a collection cycle finds new candidates
CREATE TABLE IF NOT EXISTS notifications (
    id SERIAL PRIMARY KEY,
    channel TEXT NOT NULL,
    sent_at TIMESTAMPTZ DEFAULT now(),
    candidate_raw_item_ids INT[] NOT NULL,
    telegram_message_id BIGINT
);

-- 2026-11-16: 'candidate' (a normal card) or 'below_line' (the daily Earn Stack digest). Every pacing / cap query counts only 'candidate', so the digest never
-- eats the daily cap; both kinds still count as "already notified".
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'candidate';

CREATE TABLE IF NOT EXISTS approvals (
    id SERIAL PRIMARY KEY,
    notification_id INT REFERENCES notifications(id),
    raw_item_id INT REFERENCES raw_items(id),
    decision TEXT NOT NULL,          -- 'pending', 'approved', 'edited', 'rejected', 'expired' (orphaned when its channel was retired; never judged, so NOT 'rejected' -- keeps calibration stats clean)
    edited_text TEXT,
    -- Extension beyond spec Section 6: message id of the "reply with corrected text"
    -- prompt sent after an Edit tap, so approval_poller.py can match an incoming
    -- text message back to the right approval via Telegram's reply_to_message.
    prompt_message_id BIGINT,
    decided_at TIMESTAMPTZ DEFAULT now()
);

-- Write-failure tracking (2026-10-06). An approval stuck at 'approved' with no
-- preview was retried by bot/approval_poller.py's recovery sweep on EVERY poll
-- cycle, forever -- real incident: a config error (hacks_exploits set to
-- a dual-model trial mode with a missing API key, since removed) made 3 approvals
-- fail ~19,000 times over 6 days, each retry a paid DeepSeek call, with the
-- operator never told. These columns bound the retries and record why.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS write_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS write_last_attempt_at TIMESTAMPTZ;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS write_failed_at TIMESTAMPTZ;  -- set once retries are exhausted AND the operator was told
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS write_last_error TEXT;

-- Extension beyond spec Section 6: holds the generated post text between "Approve"
-- and the final Publish/Cancel confirm (Section 9 step 4). The variant_a_* names are a
-- leftover from the removed A/B trial mode (2026-10-07): there is only ever one variant now,
-- variant_a_model/variant_a_text are simply the model used and the post text.
CREATE TABLE IF NOT EXISTS post_previews (
    id SERIAL PRIMARY KEY,
    approval_id INT REFERENCES approvals(id) UNIQUE,
    channel TEXT NOT NULL,
    category TEXT NOT NULL,
    variant_a_model TEXT NOT NULL,
    variant_a_text TEXT NOT NULL,
    -- Split into two Telegram messages (2026-09-10, delivery/formatting
    -- overhaul): telegram_message_id is the operator-only routing header
    -- (category/channel/score + Mark as sent/Discard buttons); content_*
    -- is the clean, button-free post the operator forwards unedited.
    telegram_message_id BIGINT,
    content_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'pending',  -- 'pending', 'published', 'cancelled'
    created_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS posts (
    id SERIAL PRIMARY KEY,
    approval_id INT REFERENCES approvals(id),
    channel TEXT NOT NULL,
    category TEXT NOT NULL,
    final_text TEXT NOT NULL,
    -- As of 2026-09-10: set when the operator taps "Mark as sent" (manual
    -- forward), not when the bot posts anything — there is no bot-side send.
    -- Column kept as published_at rather than renamed, since it's still "when
    -- this became a real post" from the reader's perspective; see
    -- pipeline/publish.py for the full rationale.
    published_at TIMESTAMPTZ,
    telegram_message_id BIGINT   -- always NULL now; kept for schema stability / future reactivation
);

CREATE TABLE IF NOT EXISTS run_logs (
    id SERIAL PRIMARY KEY,
    job_name TEXT NOT NULL,
    status TEXT NOT NULL,
    details JSONB,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

-- Tracks which of the two shared channels (Alpha Edge Crypto / Earn Stack) got the
-- last item for each alternating category, so assignment stays a simple round-robin.
CREATE TABLE IF NOT EXISTS channel_alternation (
    category TEXT PRIMARY KEY,
    last_channel TEXT NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- Extension beyond spec Section 6: getUpdates offset survives between poller runs.
-- Each approval-poll.yml run is a fresh, stateless GitHub Actions job, so this one-
-- row table is the only place "which updates have I already processed" can live.
CREATE TABLE IF NOT EXISTS telegram_poll_state (
    id INT PRIMARY KEY DEFAULT 1,
    last_update_id BIGINT,
    CHECK (id = 1)
);

CREATE INDEX IF NOT EXISTS idx_raw_items_category ON raw_items(category);
CREATE INDEX IF NOT EXISTS idx_raw_items_collected_at ON raw_items(collected_at);
CREATE INDEX IF NOT EXISTS idx_scores_raw_item_id ON scores(raw_item_id);
CREATE INDEX IF NOT EXISTS idx_scores_category ON scores(category);
CREATE INDEX IF NOT EXISTS idx_approvals_raw_item_id ON approvals(raw_item_id);

-- LLM spend tracking + cost guard (2026-10-06, see pipeline/llm_usage.py). One row
-- per LLM call, successful or not (a failed call still counts toward the daily
-- call-count guard). est_cost_usd is an ESTIMATE from published per-token rates.
CREATE TABLE IF NOT EXISTS llm_usage (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    category TEXT,
    prompt_tokens INT,
    cache_hit_tokens INT,
    completion_tokens INT,
    est_cost_usd NUMERIC(10, 6),
    ok BOOLEAN NOT NULL DEFAULT TRUE
);
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS prompt_hash TEXT;  -- sha1[:12] of the prompt; lets the repeat guard spot an identical prompt being re-sent
CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts);
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS error TEXT;   -- 2026-12-12: why a FAILED call failed (http_402, timeout, ...); NULL for ok calls and for failures recorded before this column

-- 2026-12-12: the DeepSeek balance at every collect cycle (pipeline/llm_usage.py::run_checks), with the ESTIMATED spend since the previous
-- reading, so the estimate and the account's own number can be compared. DeepSeek reports the balance to the cent.
CREATE TABLE IF NOT EXISTS llm_balance_log (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    balance_usd NUMERIC(10, 4) NOT NULL,
    is_available BOOLEAN,
    est_spend_since_prev NUMERIC(10, 6),
    prev_balance_usd NUMERIC(10, 4)
);
CREATE INDEX IF NOT EXISTS idx_llm_balance_log_ts ON llm_balance_log(ts);

-- Near-real-time anomaly alerts (pipeline/llm_usage.py): one row per (kind, key), re-alerted
-- every LLM_REALERT_MINUTES while the condition persists -- NOT once per day like llm_spend_alerts.
CREATE TABLE IF NOT EXISTS llm_anomaly_alerts (
    kind TEXT NOT NULL,           -- 'rate' | 'repeat' | 'failures'
    key TEXT NOT NULL,            -- 'all' for rate, the prompt hash for repeat
    last_alerted_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (kind, key)
);

-- At most one alert per UTC day per kind ('spend' | 'calls' | 'balance_out' | 'balance_1.00' | 'balance_0.50' | 'balance_0.20').
CREATE TABLE IF NOT EXISTS llm_spend_alerts (
    day DATE NOT NULL,
    kind TEXT NOT NULL,
    alerted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (day, kind)
);

-- Removal of the A/B "benchmark trial" machinery and the Anthropic provider (2026-10-07).
-- Verified unused first: write_benchmark had 0 rows, 0 of 111 post_previews ever had a
-- variant B, and no view/FK/trigger referenced any of it. Idempotent; safe on a fresh DB.
-- Run only AFTER the code that no longer reads/writes these is deployed.
DROP TABLE IF EXISTS write_benchmark;
ALTER TABLE category_config DROP COLUMN IF EXISTS write_benchmark_status;
ALTER TABLE post_previews DROP COLUMN IF EXISTS variant_b_model;
ALTER TABLE post_previews DROP COLUMN IF EXISTS variant_b_text;
ALTER TABLE post_previews DROP COLUMN IF EXISTS content_b_message_id;
ALTER TABLE post_previews DROP COLUMN IF EXISTS chosen_variant;

-- 2026-11-14 (operator-directed queue cleanup): a raw_item that was held and never
-- released, and is now past any useful life, is marked expired rather than deleted --
-- the row must stay (UNIQUE(source_id, external_id) is what stops a collector from
-- re-inserting it as "new"). Not a decision: raw_items never had approvals rows, so
-- nothing here touches calibration. get_new_candidates and hold_candidates.release
-- both skip expired rows.
ALTER TABLE raw_items ADD COLUMN IF NOT EXISTS expired_at TIMESTAMPTZ;

-- 2026-11-14: tag LLM calls made by deliberate dev/test scripts (scripts/voice_compare.py,
-- ad-hoc generation runs) so the near-real-time anomaly guards don't cry wolf during a
-- generation-heavy build session. NULL = production traffic (collect cycle, poller) and is
-- what every guard watches; a non-NULL value is excluded from the rate and repeated-prompt
-- alerts and from the daily call-COUNT alert, but still counts toward the spend guard (it is
-- real money) and has its own, 10x-higher runaway ceiling. See pipeline/llm_usage.py.
ALTER TABLE llm_usage ADD COLUMN IF NOT EXISTS source TEXT;

-- 2026-11-14: channel-level voice. The CHANNEL owns voice (who is talking, post shape, length,
-- person, hashtags, whether history/context lines appear); the category supplies only facts and
-- guardrails (pipeline/post_facts.py). NULL = no profile -> the legacy category voice is used
-- (Earn Stack until its Phase 5 profile). Source of truth: config/channel_voices.yaml, applied by
-- scripts/seed_config.py. Read by pipeline/channel_voice.py::load_profile.
ALTER TABLE channel_config ADD COLUMN IF NOT EXISTS voice_profile JSONB;

-- 2026-11-14: WHY an approval was expired, so calibration can tell "retired without ever being
-- judged" from "past its freshness window and never acted on". The 2026-11-14 queue cleanup marked
-- 1,078 never-actioned cards 'expired' (correctly NOT 'rejected'), but calibration's negatives are
-- exactly the never-actioned cards, so every time-sensitive category lost them (whale_movements went
-- to 17 accepted / 0 negatives). 'stale_unactioned' rows are counted as IGNORED by
-- scripts/calibration_report.py -- the same observation as before the cleanup. Other reasons stay
-- excluded: 'channel_retired' (never judged), 'write_failed_stale' (the operator DID approve it).
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS expired_reason TEXT;

-- 2026-11-15 (Phase 5, earning_opportunities): RDAP domain-age cache. created_on NULL = looked up, no registration
-- date available (unsupported TLD / privacy). Re-checked after 30 days.
CREATE TABLE IF NOT EXISTS domain_checks (
    domain TEXT PRIMARY KEY,
    created_on DATE,
    checked_at TIMESTAMPTZ NOT NULL
);

-- 2026-11-20: a finished draft written BEFORE the operator's tap (channels in bot/notify.py DRAFT_FIRST_CHANNELS: Crypto Notebook). NULL = the usual flow (the post is written on Approve).
-- On Approve the poller sends this text as the preview instead of calling the model again.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS draft_text TEXT;

-- 2026-11-20: Row-Level Security on EVERY table in the public schema, with NO policies.
-- Supabase exposes the public schema through PostgREST, so anyone holding the project URL and
-- the anon key could otherwise read, edit or delete these tables over the REST API. RLS enabled
-- + no policies = the anon and authenticated roles can do nothing at all.
-- The bot is unaffected: DATABASE_URL connects as the `postgres` role (owner of every table,
-- BYPASSRLS), and table owners skip RLS unless FORCE is set. Do NOT add FORCE ROW LEVEL SECURITY
-- and do not switch DATABASE_URL to the anon or service-role API keys.
-- This block is deliberately LAST and loops over pg_class instead of naming tables, so any
-- table added anywhere above is covered the next time scripts/apply_schema.py runs.
-- Keep it at the end of the file. Idempotent.
DO $$
DECLARE
    t RECORD;
BEGIN
    FOR t IN
        SELECT n.nspname AS schema_name, c.relname AS table_name
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relkind IN ('r', 'p')
          AND NOT c.relrowsecurity
    LOOP
        EXECUTE format('ALTER TABLE %I.%I ENABLE ROW LEVEL SECURITY', t.schema_name, t.table_name);
    END LOOP;
END
$$;
