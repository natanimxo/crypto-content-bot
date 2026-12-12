"""No-network regression table for the whale_movements wallet fetch.

    python scripts/check_whale_movements.py        # exits 1 on any mismatch

Etherscan returns at most 1,000 rows per call (found 2026-12-12: the busiest wallets were silently cut), so the
window is read block by block downwards. These cases use a fake Etherscan with a tiny page size.
"""

import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collectors import whale_movements as W  # noqa: E402

FAILS: list[str] = []


def check(label: str, got, want):
    if got != want:
        FAILS.append(f"{label}: expected {want!r}, got {got!r}")


def fetch(blocks: list[int], page_size: int = 3, max_pages: int = 30) -> tuple[list[int], int]:
    """Runs _fetch_window over a wallet holding one row per entry of `blocks`; returns (row ids got, calls made)."""
    chain = sorted(({"id": i, "blockNumber": str(b)} for i, b in enumerate(blocks)), key=lambda r: -int(r["blockNumber"]))
    calls = []

    def fake(params):
        calls.append(params)
        hits = [r for r in chain if params["startblock"] <= int(r["blockNumber"]) <= params["endblock"]]
        return {"result": hits[:params["offset"]] if hits else "No transactions found"}
    saved = W._etherscan_get, W.ETHERSCAN_MAX_PAGE, W.MAX_WINDOW_PAGES
    W._etherscan_get, W.ETHERSCAN_MAX_PAGE, W.MAX_WINDOW_PAGES = fake, page_size, max_pages
    try:
        return sorted(r["id"] for r in W._fetch_window("txlist", "0xabc", 1)), len(calls)
    finally:
        W._etherscan_get, W.ETHERSCAN_MAX_PAGE, W.MAX_WINDOW_PAGES = saved


def main():
    logging.disable(logging.CRITICAL)
    check("nothing in the window", fetch([]), ([], 1))
    check("one short page is one call", fetch([10, 11]), ([0, 1], 1))
    check("every row across several pages, each exactly once", fetch([10, 11, 12, 13, 14, 15, 16])[0], list(range(7)))
    check("a block cut in half by a page edge is read again in full", fetch([10, 11, 11, 11, 12, 13])[0], list(range(6)))
    check("an exactly full window", fetch([10, 11, 12])[0], [0, 1, 2])
    got, _ = fetch([10, 11, 11, 11, 11, 12])
    check("a block bigger than a page: the rest of the window is still read", (0 in got, 5 in got, len(got)), (True, True, 5))
    check("the page limit stops the loop", fetch(list(range(10, 30)), max_pages=2)[1], 2)
    check("the page size is what Etherscan actually returns", W.ETHERSCAN_MAX_PAGE, 1000)
    addresses = [w["address"] for w in W.WATCHLIST]
    check("watchlist addresses are lower case and unique", (all(a == a.lower() for a in addresses), len(set(addresses))), (True, len(addresses)))
    for name, address in (("Binance 15", "0x21a31ee1afc51d94c2efccaa2092ad1028285549"), ("Binance 14", "0x28c6c06298d514db089934071355e5743bf21d60"),
                          ("OKX 7", "0x5041ed759dd4afc3a72b8192c143f72f4724081a"), ("OKX 3", "0xa7efae728d2936e78bda97dc267687568dd593f3")):
        check(f"the retired {name} is classification-only", (address in addresses, address in W.KNOWN_EXCHANGE_BY_ADDRESS), (False, True))
    known = [w["address"] for w in W.KNOWN_EXCHANGE_ADDRESSES]
    check("no address is listed twice as known", len(known), len(set(known)))
    check("every known address is a full lower-case address", [a for a in known if not (len(a) == 42 and a == a.lower())], [])

    # a move an earlier cycle stored is not looked up again
    looked = []
    real = W._counterparty_establishment
    W._counterparty_establishment = lambda a: looked.append(a) or {"first_tx_ts": 1, "sent_tx_count": 5}
    try:
        tx = {"from": "0xaaa", "to": "0xbbb", "hash": "0xh", "timeStamp": "1"}
        first = W._build_item(tx, "0xaaa", "OKX", "ETH", 3e6, 900.0, is_token=False)
        again = W._build_item(tx, "0xaaa", "OKX", "ETH", 3e6, 900.0, is_token=False, stored={first[0]})
        check("a stored move is skipped before its counterparty is looked up", (first[0], again, looked), ("0xh:0xaaa:outflow", None, ["0xbbb"]))
    finally:
        W._counterparty_establishment = real

    if FAILS:
        print(f"{len(FAILS)} MISMATCH(ES):")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print("all whale_movements cases behave as expected")


if __name__ == "__main__":
    main()
