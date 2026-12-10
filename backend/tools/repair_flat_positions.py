"""
One-off repair: ACTIVE positions with ZERO quantity.

On 2026-12-10 the paper scale-out path sold eleven positions down to zero
shares without closing their rows. An ACTIVE row at zero quantity is not a
position: the exit ladder re-fires on it forever (9,754 EXIT_STOP lines in one
session), it consumes a held slot, blocks re-entry in that name, and pollutes
the rebalance plan with sells that free no cash.

This tool prints every such row first and only writes with --apply.

  · PAPER rows are closed through control.position_lifecycle.close_position()
    on the EXACT row - never a symbol lookup, which could pick a healthy
    sibling tranche of the same name and close that instead.
  · LIVE rows are left alone unless --include-live is passed, and are then
    moved to CLOSING for reconcile to settle against the broker rather than
    being deleted from the book.

Usage (from backend/):
    python -m tools.repair_flat_positions                  # report only
    python -m tools.repair_flat_positions --apply          # close paper rows
    python -m tools.repair_flat_positions --apply --include-live
"""
from __future__ import annotations

import argparse

from loguru import logger

from config import DRY_RUN, get_supabase, today_ist


def _qty(r: dict) -> int:
    return int(r.get("current_qty") or r.get("actual_qty") or 0)


def _flat_rows(sb) -> list[dict]:
    rows = (sb.table("open_positions").select("*")
              .eq("status", "ACTIVE").execute().data) or []
    return [r for r in rows if _qty(r) <= 0]


def _describe(r: dict) -> str:
    return (f"{r.get('symbol'):<12} mode={str(r.get('mode') or 'LIVE'):<5} "
            f"fw={str(r.get('framework') or 'SWING'):<8} "
            f"qty={_qty(r):>4} booked={int(r.get('partial_booked_qty') or 0):>4}"
            f"@{r.get('partial_booked_price') or '-'} "
            f"entry={r.get('entry_price')} last={r.get('current_price')}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="write the repair (default: report only)")
    ap.add_argument("--include-live", action="store_true",
                    help="also move zero-qty LIVE rows to CLOSING")
    args = ap.parse_args()

    sb = get_supabase()
    rows = _flat_rows(sb)
    if not rows:
        print("No ACTIVE positions at zero quantity. Nothing to repair.")
        return 0

    print(f"{len(rows)} ACTIVE position(s) at zero quantity:")
    for r in rows:
        print("  " + _describe(r))

    if not args.apply:
        print("\nReport only. Re-run with --apply to close the PAPER rows.")
        return 0
    if DRY_RUN:
        print("\nDRY_RUN is on: close_position() would only log. "
              "Unset DRY_RUN to actually write.")
        return 1

    from control.position_lifecycle import close_position

    today = today_ist().isoformat()
    closed = moved = skipped = failed = 0
    for r in rows:
        sym = r.get("symbol")
        mode = (r.get("mode") or "LIVE").upper()
        if mode != "PAPER" and not args.include_live:
            print(f"  skip {sym}: LIVE row (pass --include-live to move it to CLOSING)")
            skipped += 1
            continue
        try:
            if mode == "PAPER":
                booked = int(r.get("partial_booked_qty") or 0)
                if booked and not r.get("partial_booked_price"):
                    print(f"  skip {sym}: {booked} booked share(s) with no "
                          f"partial_booked_price - closing would lose their P&L")
                    skipped += 1
                    continue
                px = float(r.get("current_price") or r.get("entry_price") or 0)
                if not px:
                    print(f"  skip {sym}: no price to close at")
                    skipped += 1
                    continue
                ok = close_position(
                    sb, r, px, "FLAT_ROW_REPAIR",
                    ("ACTIVE row with zero quantity left by a partial exit "
                     "that sold the remainder without closing the row"),
                    today, source="repair")
                if ok:
                    print(f"  closed {sym}")
                    closed += 1
                else:
                    print(f"  FAILED {sym}")
                    failed += 1
            else:
                (sb.table("open_positions")
                   .update({"status": "CLOSING",
                            "exit_signal": "FLAT_ROW_REPAIR"})
                   .eq("id", r["id"]).execute())
                print(f"  moved {sym} to CLOSING (reconcile will settle it)")
                moved += 1
        except Exception as e:
            logger.warning(f"  repair failed for {sym}: {e}")
            failed += 1

    print(f"\nclosed={closed} moved_to_closing={moved} "
          f"skipped={skipped} failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
