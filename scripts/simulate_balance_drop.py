"""Fire the balance-drop alert for real, on a simulated drop (2026-12-12, operator: "show me the alert firing in Telegram").

    python scripts/simulate_balance_drop.py                # sends ONE message to the operator chat, marked SIMULATION

It runs the production code path (llm_usage.record_balance) on two made-up readings. The balance log and both alert tables are shadowed by TEMPORARY tables of this session, so nothing real is written:
no fake reading in the history, no alert slot used up for today. Only the Telegram message is real.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from pipeline import llm_usage  # noqa: E402
from pipeline.db import dict_cursor, get_conn  # noqa: E402

BEFORE, AFTER = 5.00, 4.70


def main() -> int:
    conn = get_conn()
    with dict_cursor(conn) as cur:
        for table in ("llm_balance_log", "llm_spend_alerts", "llm_anomaly_alerts"):
            cur.execute(f"CREATE TEMPORARY TABLE {table} (LIKE public.{table} INCLUDING ALL)")          # this session sees these instead of the real ones
        cur.execute("INSERT INTO llm_balance_log (ts, balance_usd, is_available) VALUES (%s, %s, TRUE)", (datetime.now(timezone.utc) - timedelta(minutes=15), BEFORE))
    conn.commit()
    sent = []
    real_send = llm_usage.send_message

    def send(chat_id, text, *a, **k):
        result = real_send(chat_id, "🧪 <b>SIMULATION</b> (test readings, your balance is not affected)\n\n" + text, *a, **k)
        sent.append((result or {}).get("message_id"))
        return result

    llm_usage.send_message = send
    try:
        llm_usage.record_balance(conn, {"balance": AFTER, "available": True})
    finally:
        llm_usage.send_message = real_send
        conn.close()
    print(f"simulated ${BEFORE:.2f} -> ${AFTER:.2f}: {len(sent)} Telegram message(s) sent, message_id {sent}")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
