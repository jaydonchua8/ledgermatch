"""Turn a match result into a reconciliation workpaper a reviewer can sign.

Three things the matcher alone does not give:

1. A tie-out. Balance per bank, adjusted for items the books have and the bank
   does not, is compared with balance per books, adjusted for items the bank
   has and the books do not. Whatever is left must equal the items waiting in
   review. If it does not, records are missing or the opening balances
   disagree, and that is reported as its own blocker.
2. One exception packet per open item with the source records, the facts, the
   rule that fired, a suggested action, an owner and an approval state.
3. An audit record for every bank line, matched or not.

Nothing here posts anything. Entries are "prepared" and wait for a person.
"""
import copy
import json
import sys
from datetime import date, datetime, timezone

import ledgermatch as lm
from ingest import cents, read_bank, read_ledger_csv

DEFAULT_POLICY = {
    # Items at or above this size (cents) go to the controller, smaller ones to the accountant.
    "controller_threshold": 500000,
    "owners": {"accountant": "staff accountant", "controller": "controller"},
    "cash_account": "1000 Operating cash",
    "fee_account": "6020 Merchant processing fees",
    # Bank-only lines whose memo contains the key are drafted against the account.
    "bank_only_accounts": [("SERVICE FEE", "6010 Bank fees"), ("WIRE FEE", "6010 Bank fees"),
                           ("INTEREST", "7010 Interest income")],
}

RULE_BASIS = {
    "ref": "ledger reference found in the bank record, same amount",
    "amount": "same amount inside the date window, best pair beat every rival by the margin",
    "interchangeable": "identical charges: same amount and payee, equal counts, paired oldest to oldest",
    "batch": "the only group of channel entries that adds up to the deposit",
    "batch_net_of_fee": "the only group of channel entries that adds up net of the configured per-sale fee",
    "reviewer": "reviewer decision",
}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rec(t):
    return {"id": t.id, "date": t.date.isoformat(), "amount": t.amount, "text": t.text,
            "ref": t.ref, "source": t.src or t.id}


def _owner(amount, policy):
    role = "controller" if abs(amount) >= policy["controller_threshold"] else "accountant"
    return policy["owners"][role]


def _entry(amount, account, memo, basis, sources, policy):
    """A drafted journal entry for the cash account. amount is signed cash."""
    cash = policy["cash_account"]
    return {"debit": account if amount < 0 else cash, "credit": cash if amount < 0 else account,
            "amount": abs(amount), "memo": memo, "rule_basis": basis, "source_refs": sources,
            "approval_state": "prepared", "reviewer": _owner(amount, policy)}


def build(bank, ledger, result, bank_closing, book_opening, period_start, policy=None, prepared_at=None):
    """Assemble the workpaper.

    bank_closing: cents, the statement's closing balance.
    book_opening: cents, the cash account balance in the ledger at period_start.
    Ledger entries dated before period_start are treated as the prior period's
    outstanding items: they are already inside book_opening.
    """
    policy = policy or DEFAULT_POLICY
    ts = prepared_at or _now()
    bnk = {t.id: t for t in bank}
    led = {t.id: t for t in ledger}
    book_closing = book_opening + sum(t.amount for t in ledger if t.date >= period_start)

    outstanding = [led[i] for i in result.unmatched_ledger]
    out_pay = sorted((t for t in outstanding if t.amount < 0), key=lambda t: (t.date, t.id))
    in_transit = sorted((t for t in outstanding if t.amount >= 0), key=lambda t: (t.date, t.id))

    entries, packets, audit = [], [], []
    match_adj = 0
    for m in result.matches:
        b = bnk[m["bank"]]
        diff = b.amount - sum(led[i].amount for i in m["ledger"])
        match_adj += diff
        srcs = [b.src or b.id] + [led[i].src or i for i in m["ledger"]]
        action = "clear"
        if diff:
            if m.get("fee"):
                acct, memo = policy["fee_account"], "%s fee on payout %s" % (m["channel"], b.id)
            else:
                acct, memo = "(account of the corrected entry)", "correct %s to the amount that cleared" % ", ".join(m["ledger"])
            entries.append(_entry(diff, acct, memo, RULE_BASIS.get(m["method"], m["method"]), srcs, policy))
            action = "clear and draft entry for %s" % cents(diff)
        audit.append({"bank": b.id, "outcome": "matched", "ledger": m["ledger"], "source_refs": srcs,
                      "extracted_facts": {"bank_amount": b.amount, "ledger_total": b.amount - diff,
                                          "days_after_oldest_entry": (b.date - min(led[i].date for i in m["ledger"])).days},
                      "rule_basis": RULE_BASIS.get(m["method"], m["method"]), "suggested_action": action,
                      "reviewer": m.get("decided_by", ""), "approval_state": "approved" if m.get("decided_by") else "prepared",
                      "prepared_at": ts})

    bank_only = 0
    for bid in result.unmatched_bank:
        b = bnk[bid]
        bank_only += b.amount
        acct = next((a for key, a in policy["bank_only_accounts"] if key in b.text.upper()), None)
        if acct:
            basis = "bank-only line, memo matches a configured rule"
            entries.append(_entry(b.amount, acct, b.text, basis, [b.src or b.id], policy))
            action, state = "draft entry to %s" % acct, "prepared"
        else:
            basis = "bank-only line, no ledger entry of this amount in the window and no coding rule"
            action, state = "needs an entry and an account", "needs_review"
            packets.append({"id": "P-" + bid, "code": "NOT_IN_BOOKS", "bank": _rec(b), "candidates": [],
                            "source_refs": [b.src or b.id],
                            "extracted_facts": {"bank_amount": b.amount},
                            "rule_basis": basis, "suggested_action": action,
                            "amount_at_stake": abs(b.amount), "reviewer": _owner(b.amount, policy),
                            "approval_state": state, "prepared_at": ts})
        audit.append({"bank": bid, "outcome": "not_in_books", "ledger": [], "source_refs": [b.src or b.id],
                      "extracted_facts": {"bank_amount": b.amount}, "rule_basis": basis,
                      "suggested_action": action, "reviewer": _owner(b.amount, policy),
                      "approval_state": state, "prepared_at": ts})

    review_net, held = 0, set()
    for r in result.review:
        b = bnk[r["bank"]]
        review_net += b.amount
        held |= set(r["candidates"])
        cands = [led[i] for i in r["candidates"]]
        code = r.get("code") or lm.CODES.get(r["reason"], "REVIEW")
        facts = {"bank_amount": b.amount,
                 "candidates": [{"id": c.id, "amount": c.amount, "days_before_bank": (b.date - c.date).days,
                                 "payee_overlap": round(lm.text_sim(c.text, b.text), 2)} for c in cands]}
        if code == "TRANSPOSITION":
            c = cands[0]
            action = "correct %s from %s to %s, then clear" % (c.id, cents(c.amount), cents(b.amount))
        elif code == "AMBIGUOUS_GROUP":
            action = "pick the group using the processor's payout report"
        elif code == "PAYEE_MISMATCH":
            action = "confirm the payee before clearing against %s" % ", ".join(r["candidates"])
        else:
            action = "choose one of %s" % ", ".join(r["candidates"])
        p = {"id": "P-" + b.id, "code": code, "bank": _rec(b), "candidates": [_rec(c) for c in cands],
             "source_refs": [b.src or b.id] + [c.src or c.id for c in cands], "extracted_facts": facts,
             "rule_basis": r["reason"], "suggested_action": action, "amount_at_stake": abs(b.amount),
             "reviewer": _owner(b.amount, policy), "approval_state": "needs_review", "prepared_at": ts}
        packets.append(p)
        audit.append({k: p[k] for k in ("source_refs", "extracted_facts", "rule_basis", "suggested_action",
                                        "reviewer", "approval_state", "prepared_at")}
                     | {"bank": b.id, "outcome": "review", "ledger": r["candidates"]})
    review_net -= sum(led[i].amount for i in held)

    adjusted_bank = bank_closing + sum(t.amount for t in outstanding)
    adjusted_book = book_closing + bank_only + match_adj
    difference = adjusted_bank - adjusted_book
    unlocated = difference - review_net
    if unlocated:
        packets.insert(0, {
            "id": "P-UNLOCATED", "code": "UNLOCATED_DIFFERENCE", "bank": None, "candidates": [],
            "source_refs": [], "extracted_facts": {"difference": difference, "explained_by_review_items": review_net,
                                                   "unlocated": unlocated},
            "rule_basis": "adjusted bank minus adjusted books must equal the items in review",
            "suggested_action": "check that the statement export is complete and that the opening balances agree "
                                "with the prior reconciliation before reviewing anything else",
            "amount_at_stake": abs(unlocated), "reviewer": policy["owners"]["controller"],
            "approval_state": "blocked", "prepared_at": ts})
    packets.sort(key=lambda p: (p["code"] != "UNLOCATED_DIFFERENCE", -p["amount_at_stake"], p["id"]))
    audit.sort(key=lambda a: a["bank"])
    open_packets = [p for p in packets if p["approval_state"] in ("needs_review", "blocked")]
    status = ("blocked" if unlocated else "open_items" if open_packets
              else "ready_for_sign_off")
    return {
        "status": status, "prepared_at": ts, "period_start": period_start.isoformat(),
        "tie_out": {"bank_closing": bank_closing, "outstanding_payments": sum(t.amount for t in out_pay),
                    "deposits_in_transit": sum(t.amount for t in in_transit), "adjusted_bank": adjusted_bank,
                    "book_closing": book_closing, "bank_only_items": bank_only, "match_adjustments": match_adj,
                    "adjusted_book": adjusted_book, "difference": difference,
                    "in_review": review_net, "unlocated": unlocated},
        "counts": {"bank_lines": len(bank), "matched": len(result.matches), "review": len(result.review),
                   "not_in_books": len(result.unmatched_bank), "outstanding": len(outstanding)},
        "outstanding_payments": [_rec(t) for t in out_pay], "deposits_in_transit": [_rec(t) for t in in_transit],
        "proposed_entries": entries, "packets": packets, "audit": audit,
    }


def apply_decisions(bank, ledger, result, decisions):
    """Return a new Result with reviewer decisions applied.

    Each decision is {"bank": id, "ledger": [ids], "by": name}. The bank line
    must be in review and every ledger id must be one of its candidates. An
    empty ledger list means "none of these, it is not in the books". If the
    amounts differ (a digit swap), the difference becomes a correcting entry.
    """
    res = copy.deepcopy(result)
    by_bank = {r["bank"]: r for r in res.review}
    used = {i for m in res.matches for i in m["ledger"]}
    for d in decisions:
        r = by_bank.get(d["bank"])
        if r is None:
            raise ValueError("%s is not in review" % d["bank"])
        if not d.get("by"):
            raise ValueError("decision on %s has no reviewer" % d["bank"])
        bad = [i for i in d["ledger"] if i not in r["candidates"]]
        if bad:
            raise ValueError("%s: %s is not a candidate" % (d["bank"], ", ".join(bad)))
        taken = [i for i in d["ledger"] if i in used]
        if taken:
            raise ValueError("%s: %s was already cleared by another decision" % (d["bank"], ", ".join(taken)))
        res.review.remove(r)
        del by_bank[d["bank"]]
        if d["ledger"]:
            used |= set(d["ledger"])
            res.matches.append({"bank": d["bank"], "ledger": sorted(d["ledger"]), "method": "reviewer",
                                "score": 1.0, "decided_by": d["by"]})
        else:
            res.unmatched_bank.append(d["bank"])
    for r in list(res.review):
        r["candidates"] = [i for i in r["candidates"] if i not in used]
        if not r["candidates"]:            # every candidate went to another line
            res.review.remove(r)
            res.unmatched_bank.append(r["bank"])
    still_held = {i for r in res.review for i in r["candidates"]}
    res.unmatched_ledger = sorted({t.id for t in ledger} - used - still_held)
    res.unmatched_bank.sort()
    res.matches.sort(key=lambda m: m["bank"])
    return res


def render(rep, max_rows=8):
    t = rep["tie_out"]
    w = 44
    L = ["BANK RECONCILIATION (prepared %s, status: %s)" % (rep["prepared_at"], rep["status"].replace("_", " ")),
         "",
         "%-*s %14s" % (w, "Balance per bank statement", cents(t["bank_closing"])),
         "%-*s %14s" % (w, "  less outstanding payments (%d)" % len(rep["outstanding_payments"]), cents(t["outstanding_payments"])),
         "%-*s %14s" % (w, "  add deposits in transit (%d)" % len(rep["deposits_in_transit"]), cents(t["deposits_in_transit"])),
         "%-*s %14s" % (w, "Adjusted bank balance", cents(t["adjusted_bank"])),
         "",
         "%-*s %14s" % (w, "Balance per books", cents(t["book_closing"])),
         "%-*s %14s" % (w, "  bank items not in books (%d)" % rep["counts"]["not_in_books"], cents(t["bank_only_items"])),
         "%-*s %14s" % (w, "  fees and corrections on matched items", cents(t["match_adjustments"])),
         "%-*s %14s" % (w, "Adjusted book balance", cents(t["adjusted_book"])),
         "",
         "%-*s %14s" % (w, "Difference", cents(t["difference"])),
         "%-*s %14s" % (w, "  explained by %d items in review" % rep["counts"]["review"], cents(t["in_review"])),
         "%-*s %14s" % (w, "  unlocated", cents(t["unlocated"])),
         "",
         "%d bank lines: %d matched, %d in review, %d not in books. %d entries drafted, none posted." % (
             rep["counts"]["bank_lines"], rep["counts"]["matched"], rep["counts"]["review"],
             rep["counts"]["not_in_books"], len(rep["proposed_entries"]))]
    if rep["packets"]:
        L += ["", "EXCEPTIONS (largest first)"]
        for p in rep["packets"][:max_rows]:
            what = "%s %s %s" % (p["bank"]["id"], cents(p["bank"]["amount"]), p["bank"]["text"]) if p["bank"] else "whole statement"
            L += ["  [%s] %s -> %s" % (p["code"], what, p["reviewer"]),
                  "      why: %s" % p["rule_basis"],
                  "      do:  %s" % p["suggested_action"],
                  "      see: %s" % "; ".join(p["source_refs"][:4])] if p["source_refs"] else [
                  "  [%s] %s -> %s" % (p["code"], what, p["reviewer"]),
                  "      why: %s" % p["rule_basis"], "      do:  %s" % p["suggested_action"]]
        if len(rep["packets"]) > max_rows:
            L.append("  ... and %d more" % (len(rep["packets"]) - max_rows))
    if rep["proposed_entries"]:
        L += ["", "DRAFTED ENTRIES (prepared, not posted)"]
        for e in rep["proposed_entries"][:max_rows]:
            L.append("  Dr %-34s Cr %-34s %12s  %s" % (e["debit"], e["credit"], cents(e["amount"]), e["memo"]))
        if len(rep["proposed_entries"]) > max_rows:
            L.append("  ... and %d more" % (len(rep["proposed_entries"]) - max_rows))
    return "\n".join(L)


def main(argv):
    if len(argv) < 5:
        sys.exit("usage: python packet.py STATEMENT(.ofx|.qfx|.csv) LEDGER.csv BOOK_OPENING PERIOD_START "
                 "[--json] [--interchangeable] [--fee CHANNEL:BPS:FIXED_CENTS]")
    stmt = read_bank(argv[1])
    ledger = read_ledger_csv(argv[2])
    rules = lm.Rules(pair_interchangeable="--interchangeable" in argv)
    for i, a in enumerate(argv):
        if a == "--fee":
            ch, bps, fixed = argv[i + 1].split(":")
            rules.channel_fees[ch.lower()] = (int(bps), int(fixed))
    if stmt.closing is None:
        sys.exit("the statement does not state a closing balance, so it cannot be tied out")
    res = lm.reconcile(stmt.lines, ledger, rules)
    rep = build(stmt.lines, ledger, res, stmt.closing, lm.to_cents(argv[3]), date.fromisoformat(argv[4]))
    rep["statement_issues"] = stmt.issues
    print(json.dumps(rep, indent=1) if "--json" in argv else render(rep))
    for issue in stmt.issues:
        print("statement issue: " + issue, file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv)
