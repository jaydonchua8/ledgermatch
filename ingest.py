"""Read bank statements and ledger exports into Txn lists, and check them.

Two bank inputs are supported: OFX/QFX statement files (the 1.x SGML form with
unclosed tags and the 2.x XML form) and CSV exports with the column layouts
banks commonly use. Readers fail loudly with the row or record at fault. A
reconciliation built on a silently misread export is worse than none.
"""
import csv
import html
import io
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from ledgermatch import Txn, to_cents


@dataclass
class Statement:
    lines: list                      # Txn, in file order
    closing: int = None              # cents, as stated by the bank, if the file states it
    opening: int = None              # cents, only when the file lets us derive it
    start: date = None
    end: date = None
    account: str = ""
    source: str = ""
    issues: list = field(default_factory=list)   # problems found while reading


def _tag(block, name):
    m = re.search(r"<%s>([^<\r\n]*)" % name, block, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def _ofx_date(s, what):
    m = re.match(r"(\d{4})(\d{2})(\d{2})", s)
    if not m:
        raise ValueError("OFX %s is not a date: %r" % (what, s))
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _ofx_amount(s, what):
    s = s.strip()
    if re.match(r"^[+-]?\d+,\d{1,2}$", s):       # OFX allows a comma as the decimal mark
        s = s.replace(",", ".")
    try:
        return to_cents(s)
    except ValueError:
        raise ValueError("OFX %s is not an amount: %r" % (what, s)) from None


def parse_ofx(text, source="ofx"):
    """Parse the first bank or card statement in an OFX document."""
    if not re.search(r"<OFX>", text, re.I):
        raise ValueError("%s: no <OFX> element, this is not an OFX statement" % source)
    st = Statement(lines=[], source=source, account=_tag(text, "ACCTID"))
    blocks = re.findall(r"<STMTTRN>(.*?)(?=<STMTTRN>|</STMTTRN>|</BANKTRANLIST>|\Z)", text, re.I | re.S)
    seen = {}
    for n, blk in enumerate(blocks, start=1):
        fitid = _tag(blk, "FITID")
        if not fitid:
            raise ValueError("%s: transaction %d has no FITID" % (source, n))
        what = "transaction %s" % fitid
        t = Txn(fitid, _ofx_date(_tag(blk, "DTPOSTED"), what + " DTPOSTED"),
                _ofx_amount(_tag(blk, "TRNAMT"), what + " TRNAMT"),
                " ".join(x for x in (_tag(blk, "NAME"), _tag(blk, "MEMO")) if x),
                _tag(blk, "CHECKNUM").lstrip("0"), "%s#FITID %s" % (source, fitid))
        if fitid in seen:
            # A FITID must be unique within an account. A repeat means the same
            # record was exported twice; keep the first and report the rest.
            st.issues.append("duplicate FITID %s dropped (transaction %d repeats %d)" % (fitid, n, seen[fitid]))
            continue
        seen[fitid] = n
        st.lines.append(t)
    lb = re.search(r"<LEDGERBAL>(.*?)(?=</LEDGERBAL>|<AVAILBAL>|</STMTRS>|</CCSTMTRS>|\Z)", text, re.I | re.S)
    if lb and _tag(lb.group(1), "BALAMT"):
        st.closing = _ofx_amount(_tag(lb.group(1), "BALAMT"), "LEDGERBAL BALAMT")
    else:
        st.issues.append("no LEDGERBAL, the statement does not state a closing balance")
    if _tag(text, "DTSTART"):
        st.start = _ofx_date(_tag(text, "DTSTART"), "DTSTART")
    if _tag(text, "DTEND"):
        st.end = _ofx_date(_tag(text, "DTEND"), "DTEND")
    for t in st.lines:
        if (st.start and t.date < st.start) or (st.end and t.date > st.end):
            st.issues.append("transaction %s dated %s is outside the statement period" % (t.id, t.date))
    return st


def read_ofx(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return parse_ofx(f.read(), os.path.basename(path))


ALIASES = {
    "date": ["date", "posting date", "posted date", "post date", "transaction date", "txn date"],
    "text": ["description", "memo", "details", "payee", "name", "text", "memo/description"],
    "amount": ["amount", "transaction amount", "amt"],
    "debit": ["debit", "debits", "withdrawal", "withdrawals", "money out", "debit amount"],
    "credit": ["credit", "credits", "deposit", "deposits", "money in", "credit amount"],
    "balance": ["balance", "running balance", "running bal.", "ledger balance"],
    "ref": ["ref", "check number", "check no", "check #", "check or slip #", "num", "reference", "no."],
    "id": ["id", "transaction id", "trans id", "entry id", "fitid"],
}
DATE_FORMATS = {False: ["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d-%b-%Y", "%b %d, %Y"],
                True: ["%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%b-%Y", "%d %b %Y"]}


def parse_date(s, dayfirst=False):
    s = s.strip()
    for fmt in DATE_FORMATS[dayfirst]:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError("unrecognised date %r" % s)


def _table(text, source, need):
    """Find the header row (exports often start with account details), map the
    columns we know, and yield (row number, dict)."""
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    for i, row in enumerate(rows):
        cols = {}
        for j, cell in enumerate(row):
            key = cell.strip().lower()
            for canon, names in ALIASES.items():
                if key in names and canon not in cols:
                    cols[canon] = j
        if "date" in cols and ("amount" in cols or "debit" in cols or "credit" in cols):
            missing = [c for c in need if c not in cols]
            if missing:
                raise ValueError("%s: header on row %d has no %s column" % (source, i + 1, " or ".join(missing)))
            out = []
            for n, r in enumerate(rows[i + 1:], start=i + 2):
                if not any(c.strip() for c in r):
                    continue
                out.append((n, {k: (r[j].strip() if j < len(r) else "") for k, j in cols.items()}))
            return cols, out
    raise ValueError("%s: no header row with a date column and an amount or debit/credit column" % source)


def _amount(rec, n, source, debit_sign):
    """One signed amount from either an Amount column or Debit/Credit columns.
    debit_sign is -1 for a bank export (a debit takes money out of the account)
    and +1 for a cash account in a ledger (a debit puts money in)."""
    try:
        if rec.get("amount"):
            return to_cents(rec["amount"])
        d, c = rec.get("debit", ""), rec.get("credit", "")
        if d and c and to_cents(d) and to_cents(c):
            raise ValueError("both debit and credit are filled")
        if d:
            return debit_sign * abs(to_cents(d))
        if c:
            return -debit_sign * abs(to_cents(c))
        raise ValueError("no amount")
    except ValueError as e:
        raise ValueError("%s row %d: %s" % (source, n, e)) from None


def parse_bank_csv(text, source="bank.csv", dayfirst=False):
    cols, rows = _table(text, source, ["text"])
    st = Statement(lines=[], source=source)
    bal = []
    for n, rec in rows:
        try:
            d = parse_date(rec["date"], dayfirst)
        except ValueError as e:
            raise ValueError("%s row %d: %s" % (source, n, e)) from None
        amt = _amount(rec, n, source, -1)
        tid = rec.get("id") or "R%04d" % n
        st.lines.append(Txn(tid, d, amt, rec["text"], rec.get("ref", "").lstrip("0"), "%s:row %d" % (source, n)))
        if rec.get("balance"):
            try:
                bal.append((n, amt, to_cents(rec["balance"])))
            except ValueError as e:
                raise ValueError("%s row %d: %s" % (source, n, e)) from None
    if st.lines:
        st.start, st.end = min(t.date for t in st.lines), max(t.date for t in st.lines)
    if bal and len(bal) == len(st.lines):
        # A running balance lets us prove no row is missing from the middle of
        # the export. Exports list rows oldest first or newest first; try both.
        for order in (bal, bal[::-1]):
            if all(order[i][2] == order[i - 1][2] + order[i][1] for i in range(1, len(order))):
                st.opening, st.closing = order[0][2] - order[0][1], order[-1][2]
                break
        else:
            order = bal if st.lines[0].date <= st.lines[-1].date else bal[::-1]
            bad = next(i for i in range(1, len(order)) if order[i][2] != order[i - 1][2] + order[i][1])
            st.issues.append("running balance breaks at row %d: expected %s, file says %s" % (
                order[bad][0], cents(order[bad - 1][2] + order[bad][1]), cents(order[bad][2])))
    ids = [t.id for t in st.lines]
    if len(ids) != len(set(ids)):
        raise ValueError("%s: duplicate transaction ids" % source)
    return st


def read_bank_csv(path, dayfirst=False):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return parse_bank_csv(f.read(), os.path.basename(path), dayfirst)


def parse_ledger_csv(text, source="ledger.csv", dayfirst=False):
    """A cash account's entries. With Debit/Credit columns a debit is money in."""
    cols, rows = _table(text, source, ["text"])
    out = []
    for n, rec in rows:
        try:
            d = parse_date(rec["date"], dayfirst)
        except ValueError as e:
            raise ValueError("%s row %d: %s" % (source, n, e)) from None
        out.append(Txn(rec.get("id") or "L%04d" % n, d, _amount(rec, n, source, +1), rec["text"],
                       rec.get("ref", ""), "%s:row %d" % (source, n)))
    ids = [t.id for t in out]
    if len(ids) != len(set(ids)):
        raise ValueError("%s: duplicate entry ids" % source)
    return out


def read_ledger_csv(path, dayfirst=False):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return parse_ledger_csv(f.read(), os.path.basename(path), dayfirst)


def read_bank(path):
    return read_ofx(path) if path.lower().endswith((".ofx", ".qfx")) else read_bank_csv(path)


def cents(n):
    return "%s%s.%02d" % ("-" if n < 0 else "", format(abs(n) // 100, ","), abs(n) % 100)
