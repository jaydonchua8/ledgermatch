# ledgermatch

Bank reconciliation in plain Python: read a bank statement and a ledger export, match what can be justified, and hand a reviewer a workpaper that ties out, with one packet per exception.

This is an independent prototype that I wrote on my own. All data in this repository is synthetic. It is not affiliated with, reviewed by, or built with any input from Rational or any other company.

## The problem

A bank reconciliation is done when two numbers agree: the bank balance adjusted for items the books have and the bank does not (outstanding checks, deposits in transit), and the book balance adjusted for items the bank has and the books do not (fees, interest, unrecorded charges). Matching lines is only the middle of that job. The first version of this project stopped there. It printed a list of matches and a list of "review" ids, and it had four gaps I thought were serious:

1. It never proved anything tied out, so a truncated statement export produced a clean-looking result.
2. It only read its own CSV layout.
3. A card processor deposit had to equal the sum of the sales exactly. Real payouts arrive net of fees, so that rule matched none of them on my held-out data.
4. Its thresholds and its benchmark came from the same generator.

## Why this matters to Rational

I built this after reading what Rational publishes about its own product. These are the points I relied on, each from a page I read:

- Their reconciliation workflow map lists the steps as record comparison, exception explanation, sign-off routing, materiality rules, human sign-off and audit trail, with bank records and ledger records as inputs (https://rational.to/ai-accounting-workflow-maps.html).
- Their product page says the agents prepare matches and schedules for reconciliations and month-end close and "bring exceptions back for review" (https://rational.to/product.html).
- Their integrations page says work comes in through "inboxes, documents, exports, and available APIs" and that posting stays behind a human gate (https://rational.to/ai-accounting-integrations.html).
- Their post on controls says an audit trail should keep, at minimum, "source document references, extracted facts, rule basis, suggested action, reviewer, approval state, and timestamps" (https://rational.to/blog/ai-accounting-controls-audit-trails.html).

So the upgrade is aimed at those four things: exports as input, an explanation and an owner for every exception, a size rule for who signs, and an audit record with exactly those seven fields. I do not know how Rational implements any of this, and nothing here is a claim about their system.

## What it does

- `ingest.py` reads OFX/QFX bank statements (the 1.x SGML form with unclosed tags and the 2.x XML form) and bank CSV exports with a preamble, `Debit`/`Credit` or `Amount` columns, US dates and a running balance. It reads a ledger CSV for the cash account. It reports duplicate FITIDs, lines outside the statement period, a missing closing balance and a running balance that breaks, and it raises an error naming the row for anything it cannot parse.
- `ledgermatch.py` matches bank lines to ledger entries. One to one by amount, payee words, reference and date, accepted only when the best pair beats every rival by a margin. Many to one for processor payouts, gross or net of a configured per-sale fee. Optional pairing of identical charges. Everything else goes to review with a reason code.
- `packet.py` builds the workpaper: the tie-out, the outstanding items, drafted journal entries (processor fees, bank fees, interest, corrections), one exception packet per open item with its source records, facts, rule, suggested action and owner, and an audit record for every bank line. It applies reviewer decisions and rebuilds the tie-out. Nothing is ever posted. Entries are `prepared` and wait for a person.
- `demo.py` runs one synthetic month end to end in under a second.

## Architecture

```
sample_statement.ofx --> ingest.read_bank ----\
                                               +--> ledgermatch.reconcile(bank, ledger, Rules) --> Result
sample_gl.csv -------> ingest.read_ledger_csv -/                                                    |
                                                                                                    v
        reviewer decisions --> packet.apply_decisions --> packet.build(..., closing, book opening) --> workpaper (dict / JSON / text)
```

| file | role |
|---|---|
| `ledgermatch.py` | `Txn`, `Rules`, `reconcile`, the three matching passes |
| `ingest.py` | OFX and CSV readers, statement checks |
| `packet.py` | tie-out, exception packets, drafted entries, audit records, reviewer decisions, CLI |
| `gen.py` | two synthetic data profiles, `TUNE` and `HOLDOUT` |
| `bench.py` | benchmark on both profiles, with the first version's rules as a baseline |
| `demo.py` | the walkthrough below |
| `test_ledgermatch.py` | 61 tests |
| `sample_*` | synthetic sample inputs |

## Key decisions and tradeoffs

**The tie-out is the check, not the match rate.** `packet.build` computes adjusted bank minus adjusted books and compares it with the net of the items in review. Those must be equal. If they are not, the statement export is incomplete or the opening balances disagree, and the workpaper is marked `blocked` with a packet for the controller before any other exception. In the benchmark I deleted one random bank line from each of 100 months while keeping the stated closing balance, and all 100 were reported.

**Fees come from a rule, never from the gap.** For a payout whose memo names a channel with a configured fee (for example 2.9% plus 30 cents per sale), each sale's net value is computed and the group must add up exactly. I did not allow a tolerance, because a tolerance would also absorb a missing sale. A deposit one cent off does not match. The fee figures are client settings in `Rules`, not a statement about any processor's pricing.

**Identical charges are paired only when the choice cannot matter.** Two identical Canva charges and two identical Canva entries can be paired either way with the same result, so with `pair_interchangeable=True` they are paired oldest to oldest and labelled `interchangeable`. If the counts differ, the choice decides which entry stays outstanding, so those still go to review. This is off by default.

**Defaults stay conservative.** `Rules()` with no arguments assumes no fees and pairs nothing, so the original 17 tests pass unchanged.

**Integer cents everywhere, and parsers that refuse.** `to_cents("12.345")` raises instead of truncating. A bank `Debit` column is money out and a ledger `Debit` on a cash account is money in, and the readers treat them differently on purpose.

**What I gave up.** The one to one pass rescans all open pairs after each accepted match, which is simple and deterministic but quadratic. It takes about 220 ms for a 274 line month, which is fine for one account and would not be for a large one.

## Install and usage

Python 3.9 or newer. Nothing to install.

```
python demo.py
python test_ledgermatch.py
python bench.py            # about 3 minutes, or: python bench.py 20
python packet.py sample_statement.ofx sample_gl.csv 46420.55 2026-09-01 --interchangeable --fee stripe:290:30
python packet.py sample_statement.ofx sample_gl.csv 46420.55 2026-09-01 --json
python ledgermatch.py sample_bank.csv sample_ledger.csv
```

`packet.py` takes the statement, the ledger export, the cash account's book balance at the start of the period, and the period start date. Ledger entries dated before the period start are treated as the prior reconciliation's outstanding items.

## A real example

Output of `python demo.py`, shortened where marked. The inputs are `sample_statement.ofx` and `sample_gl.csv`, both synthetic.

```
Read 15 bank lines from sample_statement.ofx (closing balance 53,768.92) and 17 ledger entries.
  statement issue: duplicate FITID F2007 dropped (transaction 8 repeats 7)

How each bank line was handled:
  F2001 -> G101               ref
  F2002 -> G103               amount
  ...
  F2006 -> G107, G108, G109   batch_net_of_fee  (fee 54.23)
  F2007 -> G110               amount
  F2008 -> G111               interchangeable
  F2009 -> G112               interchangeable
  F2014 -> G116               ref

=== 1. Workpaper as prepared ===
BANK RECONCILIATION (prepared 2026-10-01T09:00:00Z, status: open items)

Balance per bank statement                        53,768.92
  less outstanding payments (1)                   -1,150.00
  add deposits in transit (1)                      2,300.00
Adjusted bank balance                             54,918.92

Balance per books                                 59,929.03
  bank items not in books (3)                       -110.88
  fees and corrections on matched items              -54.23
Adjusted book balance                             59,763.92

Difference                                        -4,845.00
  explained by 2 items in review                  -4,845.00
  unlocated                                            0.00

15 bank lines: 10 matched, 2 in review, 3 not in books. 3 entries drafted, none posted.

EXCEPTIONS (largest first)
  [TRANSPOSITION] F2011 -8,461.20 ACH ADP WORKFORCE PAYROLL -> controller
      why: amount differs by a digit swap
      do:  correct G113 from -8,416.20 to -8,461.20, then clear
      see: sample_statement.ofx#FITID F2011; sample_gl.csv:row 16
  [AMBIGUOUS] F2012 4,800.00 WIRE STERLING DRAPER -> staff accountant
      why: several entries fit equally well
      do:  choose one of G114, G115
      see: sample_statement.ofx#FITID F2012; sample_gl.csv:row 17; sample_gl.csv:row 18
  [NOT_IN_BOOKS] F2013 -89.00 DBT CRD TWILIO 09/21 -> staff accountant
      ...

DRAFTED ENTRIES (prepared, not posted)
  Dr 6020 Merchant processing fees      Cr 1000 Operating cash                       54.23  stripe fee on payout F2006
  Dr 6010 Bank fees                     Cr 1000 Operating cash                       25.00  MONTHLY SERVICE FEE
  Dr 1000 Operating cash                Cr 7010 Interest income                       3.12  INTEREST PAID

=== 2. After the reviewer clears F2011 against G113 and F2012 against G114 ===
...
Adjusted bank balance                             59,718.92
...
Adjusted book balance                             59,718.92

Difference                                             0.00
...
=== 3. Same statement with line F2003 missing from the export ===
status: blocked, unlocated difference: -149.90
  [UNLOCATED_DIFFERENCE] -> controller
      do: check that the statement export is complete and that the opening balances agree with the prior reconciliation before reviewing anything else
```

## Tests and verified results

`python test_ledgermatch.py` runs 61 tests (the original 17 unchanged, plus 44 for the fee rule, identical charges, late checks, OFX and CSV reading with malformed input, the tie-out, routing, reviewer decisions and missing statement lines). They also pass under `python -W error -m unittest`.

`python bench.py` runs 200 synthetic months from each of two profiles. `TUNE` is the generator the thresholds were hand-picked on. `HOLDOUT` was written afterwards with different payees, memo styles, volumes, lags and error rates, and with cases `TUNE` never produces: payouts net of fees, a channel with no fee rule, checks carried from the prior month, and invoices paid in two parts. I did not change any threshold after running `HOLDOUT`.

"Exact" means the matcher chose the very entries that explain the line. "Equivalent" means it chose different entries with the same amounts, payee words and references. "v1 rules" is this matcher configured as the first version behaved.

TUNE, 200 months, 33,605 bank lines, 31,427 with a ledger answer:

| matcher | exact | equivalent | wrong | sent to review | left unmatched |
|---|---|---|---|---|---|
| nearest date | 26415 (78.6%) | 417 (1.2%) | 2869 (8.54%) | 0 (0.0%) | 3904 (11.6%) |
| v1 rules | 29422 (87.6%) | 0 (0.0%) | 1 (0.00%) | 2668 (7.9%) | 1514 (4.5%) |
| client rules | 29923 (89.0%) | 116 (0.3%) | 1 (0.00%) | 2051 (6.1%) | 1514 (4.5%) |

HOLDOUT, 200 months, 54,776 bank lines, 49,589 with a ledger answer:

| matcher | exact | equivalent | wrong | sent to review | left unmatched |
|---|---|---|---|---|---|
| nearest date | 37453 (68.4%) | 785 (1.4%) | 5563 (10.16%) | 0 (0.0%) | 10975 (20.0%) |
| v1 rules | 42025 (76.7%) | 1 (0.0%) | 21 (0.04%) | 3663 (6.7%) | 9066 (16.6%) |
| client rules | 46060 (84.1%) | 254 (0.5%) | 17 (0.03%) | 3644 (6.7%) | 4801 (8.8%) |

What I take from the held-out run:

- The first version was worse off its own generator than its README implied: 76.7% exact instead of 87.6%, and 21 wrong matches instead of 1.
- Processor payouts with a ledger answer: 2,434. The first version grouped 0 correctly and 2 wrongly. With the fee rule it grouped 829 correctly and 0 wrongly. Another 1,124 went to review because two groups of sales net to the same amount, and 478 were on the channel with no fee rule and were left unmatched, which is the intended outcome.
- All 17 wrong matches are bank lines with no true ledger entry. 14 of them are an unrecorded charge that landed next to an identical entry for the same vendor that never cleared. I do not think the two files contain enough to tell those apart. The other 3 are one identical-charge pairing and two payout groups that added up by coincidence on a deposit that was really missing a sale.
- Of the 4,801 lines left unmatched, 3,643 have no ledger answer and should be left. 670 are halves of invoices paid in two parts, which the matcher has no rule for.
- Tie-out: 100 of 100 months (50 per profile) tied with nothing unlocated, and a deleted bank line was reported in 100 of 100.
- Time under client rules: 70 ms per month on `TUNE` (168 lines), 220 ms on `HOLDOUT` (274 lines).

## Limitations and next steps

- All data is synthetic and I wrote both generators, so `HOLDOUT` is held out from the thresholds but not from my own assumptions about what bank data looks like. I have not run this on a real statement or a real general ledger.
- The OFX reader was written from my understanding of the format and tested on files I produced. I have not tested it against exports from real banks.
- 57% of held-out payouts with a fee rule (1,124 of 1,956) still go to review. Reading the processor's payout report would settle most of them, and that is what I would build next.
- No rule for one ledger entry paid by several bank lines (partial payments), no multi-currency, one account at a time.
- The 14 wrong matches described above would need a signal from outside the two files, such as last month's reconciliation.
- Drafted entries use a small table of memo keywords for the account. Anything else is sent to a person to code.
- The size rule for routing is a single threshold. Rational's posts mention gates by vendor, entity, account and confidence as well, and I have not modelled those.
- There is no interface. The role I am interested in includes the screens accountants use, and this project is only the backend half.
