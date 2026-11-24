"""One synthetic month end to end, in a few seconds. Run: python demo.py

Reads an OFX bank statement and a ledger export (both synthetic), matches them
under one client's rules, prints the reconciliation workpaper, applies two
reviewer decisions, and then shows what happens when the export loses a line.
"""
import os
from datetime import date

import packet
from ingest import cents, read_bank, read_ledger_csv
from ledgermatch import Rules, reconcile, to_cents

HERE = os.path.dirname(os.path.abspath(__file__))
BOOK_OPENING = to_cents("46,420.55")       # cash account balance in the ledger on Sept 1
PERIOD_START = date(2026, 9, 1)
# Client rules: identical charges may be paired, stripe keeps 2.9% + 30c per sale.
RULES = Rules(pair_interchangeable=True, channel_fees={"stripe": (290, 30)})
STAMP = "2026-10-01T09:00:00Z"             # fixed so the output is the same on every run


def main():
    stmt = read_bank(os.path.join(HERE, "sample_statement.ofx"))
    ledger = read_ledger_csv(os.path.join(HERE, "sample_gl.csv"))
    print("Read %d bank lines from %s (closing balance %s) and %d ledger entries." % (
        len(stmt.lines), stmt.source, cents(stmt.closing), len(ledger)))
    for issue in stmt.issues:
        print("  statement issue: " + issue)

    res = reconcile(stmt.lines, ledger, RULES)
    print("\nHow each bank line was handled:")
    for m in res.matches:
        fee = "  (fee %s)" % cents(m["fee"]) if m.get("fee") else ""
        print("  %s -> %-18s %s%s" % (m["bank"], ", ".join(m["ledger"]), m["method"], fee))
    rep = packet.build(stmt.lines, ledger, res, stmt.closing, BOOK_OPENING, PERIOD_START, prepared_at=STAMP)
    print("\n=== 1. Workpaper as prepared ===\n" + packet.render(rep))

    decisions = [{"bank": "F2011", "ledger": ["G113"], "by": "reviewer (demo)"},
                 {"bank": "F2012", "ledger": ["G114"], "by": "reviewer (demo)"}]
    res2 = packet.apply_decisions(stmt.lines, ledger, res, decisions)
    rep2 = packet.build(stmt.lines, ledger, res2, stmt.closing, BOOK_OPENING, PERIOD_START, prepared_at=STAMP)
    print("\n=== 2. After the reviewer clears F2011 against G113 and F2012 against G114 ===")
    print(packet.render(rep2))

    cut = [t for t in stmt.lines if t.id != "F2003"]
    rep3 = packet.build(cut, ledger, reconcile(cut, ledger, RULES), stmt.closing, BOOK_OPENING,
                        PERIOD_START, prepared_at=STAMP)
    print("\n=== 3. Same statement with line F2003 missing from the export ===")
    print("status: %s, unlocated difference: %s" % (rep3["status"], cents(rep3["tie_out"]["unlocated"])))
    p = rep3["packets"][0]
    print("  [%s] -> %s\n      do: %s" % (p["code"], p["reviewer"], p["suggested_action"]))


if __name__ == "__main__":
    main()
