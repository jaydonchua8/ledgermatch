"""ledgermatch: match bank statement lines to ledger entries, and refuse when unsure.

Amounts are integer cents. Positive is money in, negative is money out.
Standard library only.
"""
import csv
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date

WINDOW_DAYS = 10      # a bank line may post up to this many days after the ledger date
EARLY_DAYS = 1        # or this many days before it
REF_WINDOW_DAYS = 45  # a paper check that names its number may clear this late
MIN_SCORE = 0.30      # below this a pair is never matched automatically
MIN_MARGIN = 0.15     # the best pair must beat every competing pair by this much
BATCH_DAYS = 4        # entries in a batched deposit are at most this many days older than it
MAX_BATCH = 6         # largest group of ledger entries that may explain one deposit
BATCH_POOL = 40       # give up on a deposit if more candidates than this are open
STOP = {"ach", "debit", "credit", "pos", "purchase", "payment", "pmt", "online",
        "inc", "llc", "co", "corp", "the", "ref", "id", "card", "check", "deposit",
        "transfer", "payout", "wire"}

# Stable codes for the review list, so a caller can route on them.
AMBIGUOUS = "several entries fit equally well"
PAYEE_MISMATCH = "same amount but the description does not match"
AMBIGUOUS_GROUP = "more than one group of entries adds up to this amount"
TRANSPOSITION = "amount differs by a digit swap"
CODES = {AMBIGUOUS: "AMBIGUOUS", PAYEE_MISMATCH: "PAYEE_MISMATCH",
         AMBIGUOUS_GROUP: "AMBIGUOUS_GROUP", TRANSPOSITION: "TRANSPOSITION"}


@dataclass
class Txn:
    id: str
    date: date
    amount: int
    text: str
    ref: str = ""
    src: str = ""     # where the record came from, for example "stmt.ofx#FITID 2041"


@dataclass
class Rules:
    """Per-client settings. The defaults are conservative: identical charges go to
    review and no processor fees are assumed.

    channel_fees maps a payout channel named in ledger refs and bank memos to
    (basis points, fixed cents) charged per sale, for example {"stripe": (290, 30)}.
    These are client configuration, not facts about any processor's pricing.
    """
    window_days: int = WINDOW_DAYS
    early_days: int = EARLY_DAYS
    ref_window_days: int = REF_WINDOW_DAYS
    min_score: float = MIN_SCORE
    min_margin: float = MIN_MARGIN
    batch_days: int = BATCH_DAYS
    max_batch: int = MAX_BATCH
    batch_pool: int = BATCH_POOL
    pair_interchangeable: bool = False   # opt in per client, see _interchangeable
    channel_fees: dict = field(default_factory=dict)


# The first version's behaviour, kept so the benchmark can show what each rule adds.
V1_RULES = dict(ref_window_days=WINDOW_DAYS, pair_interchangeable=False, channel_fees={})


@dataclass
class Result:
    matches: list = field(default_factory=list)   # dicts: bank, ledger (list of ids), method, score
    review: list = field(default_factory=list)    # dicts: bank, reason, code, candidates
    unmatched_bank: list = field(default_factory=list)
    unmatched_ledger: list = field(default_factory=list)

    def to_json(self):
        return json.dumps(self.__dict__, indent=1)


def tokens(s):
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in STOP and len(t) > 1]


def text_sim(ledger_text, bank_text):
    """Share of ledger payee words found in the bank memo. Banks truncate words,
    so a memo word that is a prefix (3+ letters) of a payee word counts."""
    lt = [t for t in tokens(ledger_text) if not t.isdigit()]
    bt = tokens(bank_text)
    if not lt:
        return 0.0
    hit = 0
    for a in lt:
        for b in bt:
            if a == b or (len(b) >= 3 and a.startswith(b)) or (len(a) >= 3 and b.startswith(a)):
                hit += 1
                break
    return hit / len(lt)


def ref_in_memo(ref, memo):
    return bool(ref) and ref.lower() in re.findall(r"[a-z0-9]+", memo.lower())


def ref_hit(bank, led):
    """The ledger reference appears in the memo, or equals the bank's own
    structured reference (the CHECKNUM field of an OFX statement)."""
    if not led.ref:
        return False
    return ref_in_memo(led.ref, bank.text) or (bool(bank.ref) and bank.ref.lower() == led.ref.lower())


def in_window(bank, led, rules=None):
    rules = rules or Rules()
    gap = (bank.date - led.date).days
    late = rules.window_days
    if led.ref.isdigit() and ref_hit(bank, led):
        late = max(late, rules.ref_window_days)
    return -rules.early_days <= gap <= late


def score(bank, led, rules=None):
    """0..1 for a same-amount pair inside the date window."""
    rules = rules or Rules()
    if ref_hit(bank, led):
        return 1.0
    gap = abs((bank.date - led.date).days)
    return 0.7 * text_sim(led.text, bank.text) + 0.3 * max(0.0, 1 - gap / rules.window_days)


def _one_to_one(bank, ledger, res, free_b, free_l, rules):
    by_amt = {}
    for l in ledger:
        by_amt.setdefault(l.amount, []).append(l)
    pairs = {}
    led = {t.id: t for t in ledger}
    bnk = {t.id: t for t in bank}
    for b in bank:
        for l in by_amt.get(b.amount, []):
            if in_window(b, l, rules):
                pairs[(b.id, l.id)] = score(b, l, rules)
    changed = True
    while changed:
        # Accept a pair only if it clears the bar and no other open pair that
        # shares its bank line or its ledger entry is close to it. Repeat, since
        # each accepted pair can remove the ambiguity around another one.
        changed = False
        live = sorted(((s, b, l) for (b, l), s in pairs.items() if b in free_b and l in free_l),
                      key=lambda x: (-x[0], x[1], x[2]))
        best_b, best_l = {}, {}
        for s, b, l in live:
            best_b.setdefault(b, []).append(s)
            best_l.setdefault(l, []).append(s)
        for s, b, l in live:
            if b not in free_b or l not in free_l or s < rules.min_score:
                continue
            rival = max((best_b[b] + [0.0])[1] if best_b[b][0] == s else best_b[b][0],
                        (best_l[l] + [0.0])[1] if best_l[l][0] == s else best_l[l][0])
            if s - rival < rules.min_margin:
                continue
            free_b.discard(b)
            free_l.discard(l)
            res.matches.append({"bank": b, "ledger": [l],
                                "method": "ref" if ref_hit(bnk[b], led[l]) else "amount", "score": round(s, 3)})
            changed = True
            break
    return pairs


def _interchangeable(bank, ledger, res, free_b, free_l, pairs, rules):
    """Pair identical charges in date order.

    When k open bank lines and k open ledger entries all share one amount, the
    ledger entries have the same payee words and no reference, and every bank
    line fits every entry, any pairing clears the same entries for the same
    cash. Sending those to a person asks a question with no wrong answer, so
    they are paired oldest to oldest and marked "interchangeable". Groups of
    unequal size stay in review, because there the choice decides which entry
    is left outstanding.
    """
    led = {t.id: t for t in ledger}
    bnk = {t.id: t for t in bank}
    adj = {}
    for (b, l), s in pairs.items():
        if b in free_b and l in free_l and s >= rules.min_score and text_sim(led[l].text, bnk[b].text) > 0:
            adj.setdefault(("b", b), set()).add(("l", l))
            adj.setdefault(("l", l), set()).add(("b", b))
    seen = set()
    for start in sorted(adj):
        if start in seen:
            continue
        comp, stack = set(), [start]
        while stack:
            n = stack.pop()
            if n not in comp:
                comp.add(n)
                stack.extend(adj[n] - comp)
        seen |= comp
        bs = sorted((bnk[i] for k, i in comp if k == "b"), key=lambda t: (t.date, t.id))
        ls = sorted((led[i] for k, i in comp if k == "l"), key=lambda t: (t.date, t.id))
        if len(bs) != len(ls) or len(bs) < 2:
            continue
        if any(l.ref for l in ls) or len({tuple(sorted(tokens(l.text))) for l in ls}) != 1:
            continue
        if any(len(adj[("b", b.id)]) != len(ls) for b in bs):
            continue
        if any((b.id, l.id) not in pairs for b, l in zip(bs, ls)):
            continue
        for b, l in zip(bs, ls):
            free_b.discard(b.id)
            free_l.discard(l.id)
            res.matches.append({"bank": b.id, "ledger": [l.id], "method": "interchangeable",
                                "score": round(pairs[(b.id, l.id)], 3)})


def _subsets(items, target, max_size, limit=2, value=None, min_size=2):
    """Up to `limit` subsets of min_size..max_size items whose values sum to target.
    All values share the sign of target, so the search can prune on the sum.
    `value` maps an item to the cents it contributes (default: its amount)."""
    value = value or (lambda t: t.amount)
    items = sorted(items, key=lambda t: (-abs(value(t)), t.id))
    vals = [abs(value(t)) for t in items]
    target = abs(target)
    suffix = [0] * (len(items) + 1)
    for i in range(len(items) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + vals[i]
    found = []

    def walk(i, left, chosen):
        if len(found) >= limit:
            return
        if left == 0:
            if len(chosen) >= min_size:
                found.append([t.id for t in chosen])
            return
        if i == len(items) or len(chosen) == max_size or suffix[i] < left:
            return
        if vals[i] <= left:
            walk(i + 1, left - vals[i], chosen + [items[i]])
        walk(i + 1, left, chosen)

    walk(0, target, [])
    return found


def fee_for(amount, bps, fixed):
    """Processor fee in cents on one sale, rounded half up per sale."""
    return (abs(amount) * bps + 5000) // 10000 + fixed


def _batches(bank, ledger, res, free_b, free_l, rules):
    """Explain one bank line with several ledger entries. Entries qualify only
    if the memo names their channel (ref) or their payee, and a group is taken
    only when it is the single group that adds up. Deposits are retried until
    nothing changes, because each resolved one shrinks the pool for the rest.

    If the memo names a channel with a configured fee, a group may also add up
    net of that fee. The fee is computed per sale from the rule, never fitted to
    the gap, so a deposit that is off by any other amount still does not match.
    """
    todo = sorted((b for b in bank if b.id in free_b), key=lambda t: (t.date, t.id))
    led = {t.id: t for t in ledger}
    stuck = {}
    changed = True
    while changed:
        changed = False
        for b in todo:
            if b.id not in free_b:
                continue
            pool = [l for l in ledger if l.id in free_l and 0 <= (b.date - l.date).days <= rules.batch_days
                    and (l.amount > 0) == (b.amount > 0)
                    and ((l.ref and not l.ref.isdigit() and ref_in_memo(l.ref, b.text))
                         or text_sim(l.text, b.text) > 0)]
            stuck.pop(b.id, None)
            gross = [l for l in pool if abs(l.amount) < abs(b.amount)]
            found = []
            if 2 <= len(gross) <= rules.batch_pool:
                found = [(g, 0) for g in _subsets(gross, b.amount, rules.max_batch)]
            chan = next((c for c in sorted(rules.channel_fees) if ref_in_memo(c, b.text)), None)
            if chan and b.amount > 0 and len(found) < 2:
                bps, fixed = rules.channel_fees[chan]
                net_pool = [l for l in pool if l.ref.lower() == chan]
                if 1 <= len(net_pool) <= rules.batch_pool:
                    net = lambda t: t.amount - fee_for(t.amount, bps, fixed)
                    for g in _subsets(net_pool, b.amount, rules.max_batch, value=net, min_size=1):
                        found.append((g, sum(led[i].amount for i in g) - b.amount))
            if len(found) == 1:
                group, fee = found[0]
                for lid in group:
                    free_l.discard(lid)
                free_b.discard(b.id)
                m = {"bank": b.id, "ledger": sorted(group), "method": "batch", "score": 1.0}
                if fee:
                    m["method"], m["fee"], m["channel"] = "batch_net_of_fee", fee, chan
                res.matches.append(m)
                changed = True
            elif found:
                stuck[b.id] = sorted(set(found[0][0]) | set(found[1][0]))
    for bid, cands in stuck.items():
        free_b.discard(bid)
        res.review.append({"bank": bid, "reason": AMBIGUOUS_GROUP, "code": CODES[AMBIGUOUS_GROUP],
                           "candidates": cands})


def _transposed(a, b):
    """True when two amounts look like the same number with two digits swapped."""
    if a == b or (a > 0) != (b > 0):
        return False
    x, y = str(abs(a)), str(abs(b))
    if len(x) != len(y) or (abs(a) - abs(b)) % 9:
        return False
    d = [i for i in range(len(x)) if x[i] != y[i]]
    return len(d) == 2 and d[1] - d[0] == 1 and x[d[0]] == y[d[1]] and x[d[1]] == y[d[0]]


def reconcile(bank, ledger, rules=None):
    """bank and ledger are lists of Txn. Returns a Result."""
    rules = rules or Rules()
    for name, txns in (("bank", bank), ("ledger", ledger)):
        ids = [t.id for t in txns]
        if len(ids) != len(set(ids)):
            dup = sorted({i for i in ids if ids.count(i) > 1})
            raise ValueError("duplicate %s ids: %s" % (name, ", ".join(dup[:5])))
    res = Result()
    free_b = {t.id for t in bank}
    free_l = {t.id for t in ledger}
    pairs = _one_to_one(bank, ledger, res, free_b, free_l, rules)
    if rules.pair_interchangeable:
        _interchangeable(bank, ledger, res, free_b, free_l, pairs, rules)
    _batches(bank, ledger, res, free_b, free_l, rules)
    led = {t.id: t for t in ledger}
    for b in bank:
        if b.id not in free_b:
            continue
        cands = sorted(l for (bid, l) in pairs if bid == b.id and l in free_l)
        if cands:
            top = max(pairs[(b.id, l)] for l in cands)
            reason = PAYEE_MISMATCH if top < rules.min_score else AMBIGUOUS
            res.review.append({"bank": b.id, "reason": reason, "code": CODES[reason], "candidates": cands})
            free_b.discard(b.id)
            continue
        swap = sorted(l for l in free_l if in_window(b, led[l], rules) and _transposed(b.amount, led[l].amount)
                      and text_sim(led[l].text, b.text) > 0)
        if swap:
            res.review.append({"bank": b.id, "reason": TRANSPOSITION, "code": CODES[TRANSPOSITION],
                               "candidates": swap})
            free_b.discard(b.id)
    held = {l for r in res.review for l in r["candidates"]}
    res.unmatched_bank = sorted(free_b)
    res.unmatched_ledger = sorted(free_l - held)
    res.matches.sort(key=lambda m: m["bank"])
    res.review.sort(key=lambda m: m["bank"])
    return res


_MONEY = re.compile(r"^\d*(\.\d{0,2})?$")


def to_cents(s):
    """Parse a money string to integer cents. Raises ValueError on anything that
    is not plainly a number with at most two decimals, instead of guessing."""
    raw = s
    s = s.strip().replace(",", "").replace("$", "").replace(" ", "")
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")")) or s.endswith("-")
    s = s.strip("-()+")
    if not s or s == "." or not _MONEY.match(s):
        raise ValueError("not a money amount: %r" % raw)
    whole, _, frac = s.partition(".")
    cents = int(whole or "0") * 100 + int((frac + "00")[:2])
    return -cents if neg else cents


def load_csv(path):
    """Columns: id, date (YYYY-MM-DD), amount, text, and optionally ref."""
    with open(path, newline="") as f:
        return [Txn(r["id"], date.fromisoformat(r["date"]), to_cents(r["amount"]),
                    r["text"], r.get("ref") or "", "%s:row %d" % (path.replace("\\", "/").split("/")[-1], n))
                for n, r in enumerate(csv.DictReader(f), start=2)]


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python ledgermatch.py bank.csv ledger.csv")
    r = reconcile(load_csv(sys.argv[1]), load_csv(sys.argv[2]))
    print(r.to_json())
    print("matched %d, review %d, unmatched bank %d, unmatched ledger %d" % (
        len(r.matches), len(r.review), len(r.unmatched_bank), len(r.unmatched_ledger)), file=sys.stderr)
