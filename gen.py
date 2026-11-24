"""Synthetic months of bank and ledger activity with known answers.

Everything here is made up. No real company, bank or customer data is used.

make_month(seed) returns (bank, ledger, truth) where truth maps a bank id to
the frozenset of ledger ids that really explain it (empty for bank-only lines).

Two profiles exist. TUNE is the generator the matcher's thresholds were picked
on. HOLDOUT was written afterwards with different payees, memo styles, volumes,
lags and error rates, plus cases TUNE never produces (payouts net of processor
fees, a channel with no fee rule, checks carried from the prior month, invoices
paid in two parts). Benchmark seeds for HOLDOUT start at 10000.
"""
import random
from datetime import date, timedelta

from ledgermatch import Txn, fee_for

VENDORS = [("Gusto Payroll", None), ("Amazon Web Services", None), ("Brex Card", None),
           ("Rippling", 3500), ("Slack Technologies", 8750), ("Notion Labs", 9600),
           ("WeWork Office", 450000), ("Comcast Business", 18999), ("Figma", 4500),
           ("Linear Orbit", 4500), ("Google Workspace", 7200), ("Mercury Insurance", None),
           ("Delta Air Lines", None), ("Uber Trip", None), ("Staples", None),
           ("Pacific Gas Electric", None), ("Datadog", 9600), ("Vercel", 2000)]
CUSTOMERS = ["Acme Robotics", "Northwind Traders", "Globex", "Initech", "Hooli",
             "Stark Fabrication", "Wayne Logistics", "Umbrella Health", "Soylent Foods"]
PREFIX = ["ACH DEBIT", "POS PURCHASE", "ONLINE PMT", "CARD", ""]

H_VENDORS = [("ADP Workforce", None), ("Microsoft Azure", None), ("Ramp Corporate", None),
             ("Zoom Video", 14990), ("Atlassian Cloud", 6000), ("Airtable", 6000),
             ("Regus Suites", 320000), ("Verizon Wireless", 21450), ("Canva", 1299),
             ("Calendly", 1299), ("Dropbox Business", 7500), ("Hartford Insurance", None),
             ("United Airlines", None), ("Lyft Ride", None), ("Office Depot", None),
             ("Con Edison", None), ("Sentry Monitoring", 2900), ("Netlify", 1900),
             ("FedEx Shipping", None), ("Costco Wholesale", None), ("HubSpot", 80000),
             ("Twilio", None)]
H_CUSTOMERS = ["Bluth Homes", "Vandelay Imports", "Dunder Paper", "Pied Piper", "Oscorp Labs",
               "Tyrell Systems", "Cyberdyne Service", "Sterling Draper", "Prestige Worldwide",
               "Wonka Confections", "Gringotts Holdings", "Monarch Solutions"]
H_PREFIX = ["DBT CRD", "PPD ID", "WEB PMT", "RECURRING", "ACH", ""]
H_CITY = ["SAN FRANCISCO CA", "NEW YORK NY", "AUSTIN TX", ""]

TUNE = dict(name="tune", vendors=VENDORS, customers=CUSTOMERS, prefix=PREFIX,
            n_bills=120, n_invoices=30, n_payouts=8, n_checks=12, dup=0.2, max_dup=2,
            trunc=0.5, trunc_len=(4, 7), drop_last=0.25, p_uncleared=0.03, p_unrecorded=0.03,
            p_swap=0.03, lag=3, check_lag=(2, 9), fees=None, extras=False)
HOLDOUT = dict(name="holdout", vendors=H_VENDORS, customers=H_CUSTOMERS, prefix=H_PREFIX,
               n_bills=200, n_invoices=45, n_payouts=14, n_checks=18, dup=0.35, max_dup=3,
               trunc=0.7, trunc_len=(3, 6), drop_last=0.35, p_uncleared=0.04, p_unrecorded=0.05,
               p_swap=0.04, lag=5, check_lag=(3, 30), fees={"stripe": (290, 30)}, extras=True)
HOLDOUT_SEED0 = 10000


def memo(rng, name, prof=TUNE):
    words = name.upper().split()
    if rng.random() < prof["trunc"]:            # banks cut long words short
        words = [w[:rng.randint(*prof["trunc_len"])] for w in words]
    if rng.random() < prof["drop_last"] and len(words) > 1:  # or drop the last word
        words = words[:-1]
    if prof["extras"]:                          # card memos carry a date and sometimes a city
        tail = "%02d/%02d %s" % (9, rng.randint(1, 28), rng.choice(H_CITY))
        return ("%s %s %s" % (rng.choice(prof["prefix"]), " ".join(words), tail)).strip()
    return ("%s %s %04d" % (rng.choice(prof["prefix"]), " ".join(words), rng.randint(0, 9999))).strip()


def swap_digits(rng, cents):
    s = list(str(cents))
    spots = [i for i in range(len(s) - 1) if s[i] != s[i + 1]]
    if not spots:
        return cents
    i = rng.choice(spots)
    s[i], s[i + 1] = s[i + 1], s[i]
    return int("".join(s))


def make_month(seed, n_bills=None, n_invoices=None, n_payouts=None, n_checks=None, profile=None):
    prof = dict(profile or TUNE)
    for k, v in (("n_bills", n_bills), ("n_invoices", n_invoices), ("n_payouts", n_payouts), ("n_checks", n_checks)):
        if v is not None:
            prof[k] = v
    rng = random.Random(seed)
    start = date(2026, 9, 1)
    bank, ledger, truth = [], [], {}
    nb = nl = 0
    vendors, customers = prof["vendors"], prof["customers"]

    def add_ledger(d, amt, text, ref=""):
        nonlocal nl
        nl += 1
        ledger.append(Txn("L%04d" % nl, d, amt, text, ref))
        return ledger[-1]

    def add_bank(d, amt, text, explains, ref=""):
        nonlocal nb
        nb += 1
        bank.append(Txn("B%04d" % nb, d, amt, text, ref))
        truth[bank[-1].id] = frozenset(explains)

    plan = []                                   # subscriptions bill once, sometimes more
    for name, fixed in vendors:
        if fixed:
            times = 1
            while times < prof["max_dup"] and rng.random() < prof["dup"]:
                times += 1
            plan += [(name, fixed)] * times
    loose = [v for v in vendors if not v[1]]
    while len(plan) < prof["n_bills"]:
        plan.append((rng.choice(loose)[0], rng.choice([rng.randint(500, 90000), rng.randint(5, 400) * 100])))
    a, b_, c = prof["p_uncleared"], prof["p_unrecorded"], prof["p_swap"]
    for name, cents in plan:                    # money out, one bank line each
        amt = -cents
        d = start + timedelta(days=rng.randint(0, 27))
        r = rng.random()
        if r < a:                               # entered in the books, never cleared
            add_ledger(d, amt, name)
        elif r < a + b_:                        # cleared, never entered
            add_bank(d + timedelta(days=rng.randint(0, prof["lag"])), amt, memo(rng, name, prof), [])
        elif r < a + b_ + c and swap_digits(rng, -amt) != -amt:   # entered with two digits swapped
            add_ledger(d, -swap_digits(rng, -amt), name)
            add_bank(d + timedelta(days=rng.randint(0, prof["lag"])), amt, memo(rng, name, prof), [])
        else:
            l = add_ledger(d, amt, name)
            add_bank(d + timedelta(days=rng.randint(0, prof["lag"])), amt, memo(rng, name, prof), [l.id])

    for i in range(prof["n_checks"]):           # paper checks clear late, memo has only the number
        num = str(1040 + i)
        d = start + timedelta(days=rng.randint(0, 20))
        if prof["extras"] and i < 5:            # written last month, still outstanding at month start
            d = start - timedelta(days=rng.randint(3, 25))
        l = add_ledger(d, -rng.randint(20, 300) * 100, rng.choice(customers) + " refund", num)
        if rng.random() < 0.85:
            cleared = d + timedelta(days=rng.randint(*prof["check_lag"]))
            if cleared < start:
                cleared = start + timedelta(days=rng.randint(0, 6))
            if prof["extras"] and rng.random() < 0.5:   # OFX style: number in its own field
                add_bank(cleared, l.amount, "CHECK PAID", [l.id], ref=num)
            else:
                add_bank(cleared, l.amount, "CHECK " + num, [l.id])

    for _ in range(prof["n_invoices"]):         # customers paying by wire or ACH
        name = rng.choice(customers)
        amt = rng.choice([120000, 250000, 480000, rng.randint(50000, 900000)])
        d = start + timedelta(days=rng.randint(0, 27))
        l = add_ledger(d, amt, "Invoice " + name)
        if prof["extras"] and rng.random() < 0.04:   # paid in two parts: the matcher has no rule for this
            first = amt * rng.randint(3, 7) // 10
            add_bank(d + timedelta(days=rng.randint(0, 2)), first, "WIRE " + memo(rng, name, prof), [l.id])
            add_bank(d + timedelta(days=rng.randint(3, 6)), amt - first, "WIRE " + memo(rng, name, prof), [l.id])
        else:
            add_bank(d + timedelta(days=rng.randint(0, 2)), amt, "WIRE " + memo(rng, name, prof), [l.id])

    for _ in range(prof["n_payouts"]):          # card processor pays several sales as one deposit
        d = start + timedelta(days=rng.randint(2, 27))
        chan = "stripe"
        if prof["extras"] and rng.random() < 0.2:
            chan = "shopify"                    # a channel the client has no fee rule for
        lo = 1 if prof["extras"] else 2
        parts = [add_ledger(d - timedelta(days=rng.randint(1, 3)),
                            rng.choice([4900, 9900, rng.randint(1000, 60000), rng.randint(1000, 60000)]),
                            "Card sale " + rng.choice(customers), chan)
                 for _ in range(rng.randint(lo, 5))]
        if rng.random() < 0.15 and len(parts) > 1:   # one sale missing from the books
            ledger.remove(parts.pop())
            missing = True
        else:
            missing = False
        if prof["fees"]:
            bps, fixed = prof["fees"]["stripe"] if chan == "stripe" else (260, 10)
            total = sum(p.amount - fee_for(p.amount, bps, fixed) for p in parts)
            if missing:
                total += rng.randint(1000, 60000)
            add_bank(d, total, "%s TRANSFER ST-%05d" % (chan.upper(), rng.randint(0, 99999)),
                     [] if missing else [p.id for p in parts])
        else:
            add_bank(d, sum(p.amount for p in parts) if len(parts) > 1 else parts[0].amount + 1,
                     "STRIPE TRANSFER ST-%05d" % rng.randint(0, 99999),
                     [p.id for p in parts] if len(parts) > 1 else [])

    for _ in range(rng.randint(2, 5)):          # fees and interest only the bank knows about
        add_bank(start + timedelta(days=rng.randint(0, 29)), -rng.choice([1500, 2500, 3000]),
                 "MONTHLY SERVICE FEE", [])
    if prof["extras"]:
        add_bank(start + timedelta(days=29), rng.randint(50, 900), "INTEREST PAID", [])
        for _ in range(rng.randint(0, 3)):
            add_bank(start + timedelta(days=rng.randint(0, 29)), -rng.choice([1500, 3000]), "WIRE FEE", [])
    rng.shuffle(bank)
    rng.shuffle(ledger)
    return bank, ledger, truth


def make_books(seed, profile=None):
    """A month plus the balances a reconciliation needs. The prior month is
    assumed to have reconciled cleanly, so the bank and book opening balances
    differ only by ledger entries written before the period that had not
    cleared yet."""
    bank, ledger, truth = make_month(seed, profile=profile)
    start = date(2026, 9, 1)
    late = {t.id for t in bank if t.date > date(2026, 9, 30)}   # clears after the statement ends
    bank = [t for t in bank if t.id not in late]
    truth = {k: v for k, v in truth.items() if k not in late}
    bank_opening = random.Random(seed * 7919 + 13).randint(2000000, 90000000)
    book_opening = bank_opening + sum(t.amount for t in ledger if t.date < start)
    return dict(bank=bank, ledger=ledger, truth=truth, period_start=start, bank_opening=bank_opening,
                bank_closing=bank_opening + sum(t.amount for t in bank), book_opening=book_opening)
