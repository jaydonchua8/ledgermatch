"""Benchmark on synthetic months: the tune profile and a held-out profile.

Three matchers run on each profile:
  nearest date  same amount, closest date, first come first served
  v1 rules      this matcher as first written (no fee rule, no pairing of
                identical charges, 10 day window for checks)
  client rules  identical charges paired, long check window, stripe fee rule

Every number is produced by this script. All data is synthetic (see gen.py).
Usage: python bench.py [months per profile, default 200]
"""
import random
import sys
import time

import gen
import packet
from ledgermatch import Rules, V1_RULES, reconcile, tokens

CLIENT_RULES = dict(pair_interchangeable=True, channel_fees={"stripe": (290, 30)})


def naive(bank, ledger):
    """What a first attempt usually looks like: same amount, closest date, first come."""
    used, out = set(), {}
    for b in sorted(bank, key=lambda t: (t.date, t.id)):
        c = [l for l in ledger if l.id not in used and l.amount == b.amount
             and abs((b.date - l.date).days) <= 10]
        if c:
            l = min(c, key=lambda l: (abs((b.date - l.date).days), l.id))
            used.add(l.id)
            out[b.id] = frozenset([l.id])
    return out


def _key(ids, led):
    return sorted((led[i].amount, tuple(sorted(tokens(led[i].text))), led[i].ref) for i in ids)


def tally(pred, review, truth, ledger):
    """exact: the very entries that explain the line. equivalent: different
    entries with the same amounts, payee words and references, which clears the
    same cash against indistinguishable entries. wrong: anything else."""
    led = {t.id: t for t in ledger}
    t = dict(lines=len(truth), has_answer=0, exact=0, equivalent=0, wrong=0, review=0, left=0)
    for b, want in truth.items():
        t["has_answer"] += bool(want)
        if b in pred:
            if pred[b] == want and want:
                t["exact"] += 1
            elif want and _key(pred[b], led) == _key(want, led):
                t["equivalent"] += 1
            else:
                t["wrong"] += 1
        elif b in review:
            t["review"] += 1
        else:
            t["left"] += 1
    return t


def run(profile, seeds):
    names = ["nearest date", "v1 rules", "client rules"]
    tot = {n: {} for n in names}
    batch = {n: dict(deposits=0, correct=0, wrong=0) for n in names[1:]}
    methods, secs, lines = {}, 0.0, 0
    for seed in seeds:
        bank, ledger, truth = gen.make_month(seed, profile=profile)
        out = {"nearest date": (naive(bank, ledger), set())}
        for name, kw in (("v1 rules", V1_RULES), ("client rules", CLIENT_RULES)):
            t0 = time.perf_counter()
            r = reconcile(bank, ledger, Rules(**kw))
            if name == "client rules":
                secs += time.perf_counter() - t0
                lines += len(bank)
                for m in r.matches:
                    methods[m["method"]] = methods.get(m["method"], 0) + 1
                for x in r.review:
                    methods["review: " + x["code"]] = methods.get("review: " + x["code"], 0) + 1
            mine = {m["bank"]: frozenset(m["ledger"]) for m in r.matches}
            out[name] = (mine, {x["bank"] for x in r.review})
            for b, want in truth.items():
                if len(want) > 1 or (profile.get("fees") and want and b in truth and "TRANSFER" in
                                     next(t.text for t in bank if t.id == b)):
                    batch[name]["deposits"] += 1
                    batch[name]["correct"] += mine.get(b) == want
                    batch[name]["wrong"] += b in mine and mine[b] != want
        for name, (pred, review) in out.items():
            for k, v in tally(pred, review, truth, ledger).items():
                tot[name][k] = tot[name].get(k, 0) + v
    return dict(tot=tot, batch=batch, methods=methods, ms=1000 * secs / len(seeds), lines=lines)


def show(title, res, months):
    n = res["tot"]["nearest date"]["lines"]
    print("\n%s: %d synthetic months, %d bank lines, %d have a ledger answer" % (
        title, months, n, res["tot"]["nearest date"]["has_answer"]))
    print("| matcher | exact | equivalent | wrong | sent to review | left unmatched |")
    print("|---|---|---|---|---|---|")
    for name, t in res["tot"].items():
        print("| %s | %d (%.1f%%) | %d (%.1f%%) | %d (%.2f%%) | %d (%.1f%%) | %d (%.1f%%) |" % (
            name, t["exact"], 100 * t["exact"] / n, t["equivalent"], 100 * t["equivalent"] / n,
            t["wrong"], 100 * t["wrong"] / n, t["review"], 100 * t["review"] / n, t["left"], 100 * t["left"] / n))
    for name, b in res["batch"].items():
        print("processor payouts, %s: %d, grouped correctly %d, grouped wrongly %d" % (
            name, b["deposits"], b["correct"], b["wrong"]))
    print("client rules outcomes: " + ", ".join("%s %d" % kv for kv in sorted(res["methods"].items())))
    print("client rules time: %.1f ms per month (%.0f bank lines per month)" % (res["ms"], res["lines"] / months))


def tie_out_check(profile, seeds):
    """Build the workpaper for each month. It must tie out with nothing
    unlocated. Then delete one bank line from the export while keeping the
    stated closing balance, and count how often that is reported."""
    rules = Rules(**CLIENT_RULES)
    clean = caught = total = 0
    for seed in seeds:
        bk = gen.make_books(seed, profile)
        r = reconcile(bk["bank"], bk["ledger"], rules)
        rep = packet.build(bk["bank"], bk["ledger"], r, bk["bank_closing"], bk["book_opening"],
                           bk["period_start"], prepared_at="bench")
        clean += rep["tie_out"]["unlocated"] == 0
        cut = list(bk["bank"])
        cut.pop(random.Random(seed).randrange(len(cut)))
        r = reconcile(cut, bk["ledger"], rules)
        rep = packet.build(cut, bk["ledger"], r, bk["bank_closing"], bk["book_opening"],
                           bk["period_start"], prepared_at="bench")
        caught += rep["status"] == "blocked"
        total += 1
    print("tie-out: %d of %d months tied with nothing unlocated; a deleted bank line was reported in %d of %d" % (
        clean, total, caught, total))


def main(months=200):
    show("TUNE profile", run(gen.TUNE, range(months)), months)
    tie_out_check(gen.TUNE, range(min(months, 50)))
    hold = range(gen.HOLDOUT_SEED0, gen.HOLDOUT_SEED0 + months)
    show("HOLDOUT profile", run(gen.HOLDOUT, hold), months)
    tie_out_check(gen.HOLDOUT, list(hold)[:50])


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 200)
