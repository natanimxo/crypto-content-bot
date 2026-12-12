"""Re-read Earn Stack offers whose stored read is a FAILED read (2026-12-12).

During the 2026-12-11 DeepSeek outage (no balance) the pre-read stored version-2 results with `read.landing.reader == "failed"` and no `api_errors` marker, because the reader of that time cached every result for
good. Those cards would come out thin ("terms unverified") at the tap. This lists the pending Earn Stack candidates whose stored read has no landing-page steps and whose landing read failed, and with --apply reads
them again (`offer_reader.enrich_offer(force=True)`, calls tagged `earn_stack_reread`: essential, never stopped by the daily ceiling). It refuses to run while the DeepSeek balance is not positive.

    python scripts/reread_failed_offers.py                  # list
    python scripts/reread_failed_offers.py --apply          # re-read them
    python scripts/reread_failed_offers.py --ids 3999605 4032014 --apply     # only these raw_item ids

The list without --ids also holds every read the reader itself marked unsettled (`api_errors`). Run it where the live key is: `railway run --service crypto-content-bot python scripts/reread_failed_offers.py`.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from pipeline import llm_usage, offer_reader  # noqa: E402
from pipeline.db import dict_cursor, get_conn  # noqa: E402

SINCE = "2026-12-11 10:03:00+00"      # the last reads that worked (balance was still positive at the 10:03 UTC check)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--ids", nargs="*", type=int)
    args = ap.parse_args()
    conn = get_conn()
    with dict_cursor(conn) as cur:
        cur.execute(
            """SELECT r.id AS raw_item_id, r.payload, r.collected_at, r.payload->>'title' AS title, a.decision
               FROM raw_items r JOIN approvals a ON a.raw_item_id = r.id
               WHERE r.category = 'earning_opportunities' AND a.decision = 'pending' AND (r.payload->'enriched'->>'version')::int >= 2
                 AND r.id = ANY(%s)""" if args.ids else
            """SELECT r.id AS raw_item_id, r.payload, r.collected_at, r.payload->>'title' AS title, a.decision
               FROM raw_items r JOIN approvals a ON a.raw_item_id = r.id
               WHERE r.category = 'earning_opportunities' AND a.decision = 'pending' AND (r.payload->'enriched'->>'version')::int >= 2
                 AND (r.payload->'enriched' ? 'api_errors' OR (COALESCE(r.payload->'enriched'->'read'->'landing'->>'reader', '') = 'failed'
                 AND COALESCE(r.payload->'enriched'->>'steps_from', '') <> 'landing_page' AND r.collected_at >= %s))""", (args.ids,) if args.ids else (SINCE,))
        rows = [dict(r) for r in cur.fetchall()]
    print(f"{len(rows)} pending offer(s) with a failed landing read:")
    for r in rows:
        e = r["payload"].get("enriched") or {}
        print(f"  {r['raw_item_id']}  {ascii(str(r['title'])[:60])}  from={e.get('from')} read.landing={e.get('read', {}).get('landing')}")
    if not args.apply:
        return 0
    bal = llm_usage.fetch_deepseek_balance()
    if not bal or bal["balance"] <= 0 or bal["available"] is False:
        print(f"REFUSED: the DeepSeek balance is {bal}. Top up first (every call would fail).")
        return 1
    done = 0
    for r in rows:
        raw_item = {"raw_item_id": r["raw_item_id"], "payload": r["payload"], "collected_at": r["collected_at"]}
        with llm_usage.tagged("earn_stack_reread"):
            e = offer_reader.enrich_offer(conn, raw_item, force=True)
        print(f"  {r['raw_item_id']}: from={e.get('from')} steps={len(e.get('steps') or [])} landing={e.get('read', {}).get('landing')} api_errors={e.get('api_errors')}")
        done += 1
    print(f"re-read {done}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
