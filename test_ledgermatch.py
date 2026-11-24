import os
import unittest
from datetime import date

import gen
import ingest
import packet
from gen import make_month
from ledgermatch import Rules, Txn, _transposed, fee_for, load_csv, reconcile, text_sim, to_cents

HERE = os.path.dirname(os.path.abspath(__file__))


def T(i, day, dollars, text, ref=""):
    return Txn(i, date(2026, 9, day), round(dollars * 100), text, ref)


def pairs(res):
    return {m["bank"]: m["ledger"] for m in res.matches}


class Basics(unittest.TestCase):
    def test_to_cents(self):
        self.assertEqual(to_cents("1,368.40"), 136840)
        self.assertEqual(to_cents("-45"), -4500)
        self.assertEqual(to_cents("($12.5)"), -1250)

    def test_truncated_memo_still_matches_payee(self):
        self.assertEqual(text_sim("Slack Technologies", "ACH DEBIT SLACK TECHN 4411"), 1.0)
        self.assertEqual(text_sim("Figma", "CARD LINEAR ORBIT 7730"), 0.0)

    def test_transposition(self):
        self.assertTrue(_transposed(-136840, -138640))
        self.assertFalse(_transposed(-136840, -136940))


class Matching(unittest.TestCase):
    def test_simple_match_with_posting_lag(self):
        r = reconcile([T("B1", 5, -87.5, "ACH SLACK 11")], [T("L1", 2, -87.5, "Slack Technologies")])
        self.assertEqual(pairs(r), {"B1": ["L1"]})

    def test_outside_window_is_not_matched(self):
        r = reconcile([T("B1", 25, -87.5, "ACH SLACK 11")], [T("L1", 2, -87.5, "Slack Technologies")])
        self.assertEqual(r.matches, [])
        self.assertEqual(r.unmatched_bank, ["B1"])
        self.assertEqual(r.unmatched_ledger, ["L1"])

    def test_same_amount_different_payees_use_the_memo(self):
        bank = [T("B1", 4, -45, "CARD FIGMA 0921"), T("B2", 4, -45, "CARD LINEAR ORBIT 77")]
        led = [T("L1", 3, -45, "Linear Orbit"), T("L2", 3, -45, "Figma")]
        self.assertEqual(pairs(reconcile(bank, led)), {"B1": ["L2"], "B2": ["L1"]})

    def test_identical_charges_go_to_review(self):
        bank = [T("B1", 18, -99, "NOTION 1"), T("B2", 19, -99, "NOTION 2")]
        led = [T("L1", 17, -99, "Notion Labs"), T("L2", 17, -99, "Notion Labs")]
        r = reconcile(bank, led)
        self.assertEqual(r.matches, [])
        self.assertEqual([x["bank"] for x in r.review], ["B1", "B2"])
        self.assertEqual(r.review[0]["candidates"], ["L1", "L2"])

    def test_check_number_beats_everything(self):
        bank = [T("B1", 12, -1200, "CHECK 1042")]
        led = [T("L1", 11, -1200, "Globex refund", "1041"), T("L2", 5, -1200, "Acme refund", "1042")]
        r = reconcile(bank, led)
        self.assertEqual(pairs(r), {"B1": ["L2"]})
        self.assertEqual(r.matches[0]["method"], "ref")

    def test_resolving_one_pair_unblocks_another(self):
        # L1 fits both bank lines, but B2 names its check, which leaves L1 for B1.
        bank = [T("B1", 6, -500, "ACME 1"), T("B2", 6, -500, "CHECK 2001")]
        led = [T("L1", 5, -500, "Acme Robotics"), T("L2", 5, -500, "Acme Robotics", "2001")]
        self.assertEqual(pairs(reconcile(bank, led)), {"B1": ["L1"], "B2": ["L2"]})

    def test_same_amount_wrong_payee_is_review_not_match(self):
        r = reconcile([T("B1", 9, -300, "UBER TRIP 22")], [T("L1", 2, -300, "Staples")])
        self.assertEqual(r.matches, [])
        self.assertEqual(r.review[0]["reason"], "same amount but the description does not match")

    def test_batched_deposit(self):
        bank = [T("B1", 10, 647, "STRIPE TRANSFER ST-1")]
        led = [T("L1", 8, 49, "Card sale A", "stripe"), T("L2", 8, 199, "Card sale B", "stripe"),
               T("L3", 9, 399, "Card sale C", "stripe"), T("L4", 9, 120, "Card sale D", "stripe")]
        r = reconcile(bank, led)
        self.assertEqual(pairs(r), {"B1": ["L1", "L2", "L3"]})
        self.assertEqual(r.unmatched_ledger, ["L4"])

    def test_batch_with_two_explanations_goes_to_review(self):
        bank = [T("B1", 10, 300, "STRIPE TRANSFER ST-1")]
        led = [T("L%d" % i, 9, a, "Card sale", "stripe") for i, a in enumerate([100, 200, 150, 150])]
        r = reconcile(bank, led)
        self.assertEqual(r.matches, [])
        self.assertIn("more than one group", r.review[0]["reason"])

    def test_batch_needs_the_memo_to_name_the_entries(self):
        bank = [T("B1", 10, -150, "AMAZON WEB SERVICES 1")]
        led = [T("L1", 9, -100, "Figma"), T("L2", 9, -50, "Staples")]
        self.assertEqual(reconcile(bank, led).matches, [])

    def test_digit_swap_is_flagged(self):
        r = reconcile([T("B1", 21, -1368.40, "GUSTO PAYR 9")], [T("L1", 20, -1386.40, "Gusto Payroll")])
        self.assertEqual(r.matches, [])
        self.assertEqual(r.review[0]["reason"], "amount differs by a digit swap")
        self.assertEqual(r.review[0]["candidates"], ["L1"])

    def test_no_id_is_used_twice(self):
        for seed in range(5):
            bank, led, _ = make_month(seed)
            r = reconcile(bank, led)
            b = [m["bank"] for m in r.matches] + [x["bank"] for x in r.review] + r.unmatched_bank
            ls = [x for m in r.matches for x in m["ledger"]]
            self.assertEqual(sorted(b), sorted(t.id for t in bank))
            self.assertEqual(len(ls), len(set(ls)))
            self.assertFalse(set(ls) & set(r.unmatched_ledger))

    def test_order_of_input_does_not_matter(self):
        bank, led, _ = make_month(3)
        a = reconcile(bank, led).to_json()
        self.assertEqual(a, reconcile(bank[::-1], led[::-1]).to_json())

    def test_sample_files(self):
        r = reconcile(load_csv(os.path.join(HERE, "sample_bank.csv")),
                      load_csv(os.path.join(HERE, "sample_ledger.csv")))
        self.assertEqual(pairs(r), {"B1": ["L1"], "B2": ["L3"], "B3": ["L2"], "B4": ["L4"],
                                    "B5": ["L5", "L6", "L7"]})
        self.assertEqual({x["bank"]: x["reason"] for x in r.review},
                         {"B7": "several entries fit equally well", "B8": "several entries fit equally well",
                          "B9": "amount differs by a digit swap"})
        self.assertEqual(r.unmatched_bank, ["B6"])
        self.assertEqual(r.unmatched_ledger, ["L11"])



# ---- added with the fee rule, identical-charge pairing, ingest and the workpaper ----

STRIPE = Rules(channel_fees={"stripe": (290, 30)})
PAIR = Rules(pair_interchangeable=True)


class MoneyParsing(unittest.TestCase):
    def test_rejects_what_it_cannot_read(self):
        for bad in ("", "abc", "12.345", "1e3", "12..5", "--", "."):
            with self.assertRaises(ValueError, msg=bad):
                to_cents(bad)

    def test_trailing_minus_and_spaces(self):
        self.assertEqual(to_cents(" 1,250.00- "), -125000)
        self.assertEqual(to_cents("$ 0.07"), 7)


class IdenticalCharges(unittest.TestCase):
    def setUp(self):
        self.bank = [T("B1", 18, -99, "NOTION 1"), T("B2", 19, -99, "NOTION 2")]
        self.led = [T("L1", 16, -99, "Notion Labs"), T("L2", 17, -99, "Notion Labs")]

    def test_off_by_default(self):
        self.assertEqual(reconcile(self.bank, self.led).matches, [])

    def test_paired_oldest_to_oldest_when_enabled(self):
        r = reconcile(self.bank, self.led, PAIR)
        self.assertEqual(pairs(r), {"B1": ["L1"], "B2": ["L2"]})
        self.assertEqual({m["method"] for m in r.matches}, {"interchangeable"})

    def test_unequal_counts_stay_in_review(self):
        r = reconcile(self.bank[:1], self.led, PAIR)
        self.assertEqual(r.matches, [])
        self.assertEqual(r.review[0]["candidates"], ["L1", "L2"])

    def test_entries_with_references_are_not_interchangeable(self):
        led = [T("L1", 16, -99, "Notion Labs", "2001"), T("L2", 17, -99, "Notion Labs", "2002")]
        self.assertEqual(reconcile(self.bank, led, PAIR).matches, [])

    def test_different_payees_are_not_pooled(self):
        bank = [T("B1", 18, -99, "CARD 1"), T("B2", 19, -99, "CARD 2")]
        led = [T("L1", 17, -99, "Notion Labs"), T("L2", 17, -99, "Datadog")]
        self.assertEqual(reconcile(bank, led, PAIR).matches, [])


class ProcessorFees(unittest.TestCase):
    def sales(self):
        return [T("L1", 8, 490, "Card sale A", "stripe"), T("L2", 8, 1250, "Card sale B", "stripe"),
                T("L3", 9, 99, "Card sale C", "stripe"), T("L4", 9, 310, "Card sale D", "stripe")]

    def test_fee_is_per_sale_and_rounded(self):
        self.assertEqual(fee_for(9900, 290, 30), 317)      # 287.1 rounds to 287, plus 30
        self.assertEqual(fee_for(49000, 290, 30), 1451)

    def test_payout_net_of_fee(self):
        r = reconcile([T("B1", 10, 1784.77, "STRIPE TRANSFER ST-1")], self.sales(), STRIPE)
        self.assertEqual(pairs(r), {"B1": ["L1", "L2", "L3"]})
        self.assertEqual(r.matches[0]["method"], "batch_net_of_fee")
        self.assertEqual(r.matches[0]["fee"], 5423)
        self.assertEqual(r.unmatched_ledger, ["L4"])

    def test_one_cent_off_does_not_match(self):
        r = reconcile([T("B1", 10, 1784.78, "STRIPE TRANSFER ST-1")], self.sales(), STRIPE)
        self.assertEqual(r.matches, [])
        self.assertEqual(r.unmatched_bank, ["B1"])

    def test_no_rule_no_match(self):
        self.assertEqual(reconcile([T("B1", 10, 1784.77, "STRIPE TRANSFER ST-1")], self.sales()).matches, [])

    def test_channel_without_a_rule_is_left_alone(self):
        led = [Txn(t.id, t.date, t.amount, t.text, "shopify") for t in self.sales()]
        r = reconcile([T("B1", 10, 1784.77, "SHOPIFY TRANSFER 1")], led, STRIPE)
        self.assertEqual(r.matches, [])

    def test_single_sale_payout(self):
        r = reconcile([T("B1", 10, 95.83, "STRIPE TRANSFER ST-1")], self.sales(), STRIPE)
        self.assertEqual(pairs(r), {"B1": ["L3"]})
        self.assertEqual(r.matches[0]["fee"], 317)

    def test_two_groups_net_to_the_same_amount_go_to_review(self):
        led = [T("L%d" % i, 9, 49, "Card sale", "stripe") for i in range(3)]
        net = 2 * (4900 - fee_for(4900, 290, 30)) / 100
        r = reconcile([T("B1", 10, net, "STRIPE TRANSFER ST-1")], led, STRIPE)
        self.assertEqual(r.matches, [])
        self.assertEqual(r.review[0]["code"], "AMBIGUOUS_GROUP")

    def test_gross_group_still_preferred_when_it_is_the_only_one(self):
        r = reconcile([T("B1", 10, 1839, "STRIPE TRANSFER ST-1")], self.sales(), STRIPE)
        self.assertEqual(pairs(r), {"B1": ["L1", "L2", "L3"]})
        self.assertNotIn("fee", r.matches[0])


class LateChecks(unittest.TestCase):
    def test_numbered_check_clears_a_month_late(self):
        led = [Txn("L1", date(2026, 8, 20), -64000, "Vandelay refund", "1038")]
        r = reconcile([T("B1", 18, -640, "CHECK 1038")], led)
        self.assertEqual(pairs(r), {"B1": ["L1"]})

    def test_check_number_in_its_own_field(self):
        led = [Txn("L1", date(2026, 8, 20), -64000, "Vandelay refund", "1038")]
        bank = [Txn("B1", date(2026, 9, 18), -64000, "CHECK PAID", "1038")]
        self.assertEqual(reconcile(bank, led).matches[0]["method"], "ref")

    def test_no_number_no_long_window(self):
        led = [Txn("L1", date(2026, 8, 20), -64000, "Vandelay refund", "1038")]
        self.assertEqual(reconcile([T("B1", 18, -640, "VANDELAY")], led).matches, [])

    def test_too_late_even_with_number(self):
        led = [Txn("L1", date(2026, 6, 1), -64000, "Vandelay refund", "1038")]
        self.assertEqual(reconcile([T("B1", 18, -640, "CHECK 1038")], led).matches, [])


class Inputs(unittest.TestCase):
    def test_duplicate_ids_are_refused(self):
        with self.assertRaises(ValueError):
            reconcile([T("B1", 1, 5, "a"), T("B1", 2, 6, "b")], [])

    def test_holdout_profile_no_id_used_twice_and_order_independent(self):
        rules = Rules(pair_interchangeable=True, channel_fees={"stripe": (290, 30)})
        for seed in (10000, 10001):
            bank, led, _ = make_month(seed, profile=gen.HOLDOUT)
            r = reconcile(bank, led, rules)
            ls = [x for m in r.matches for x in m["ledger"]]
            self.assertEqual(len(ls), len(set(ls)))
            b = [m["bank"] for m in r.matches] + [x["bank"] for x in r.review] + r.unmatched_bank
            self.assertEqual(sorted(b), sorted(t.id for t in bank))
            self.assertEqual(r.to_json(), reconcile(bank[::-1], led[::-1], rules).to_json())


OFX_XML = """<?xml version="1.0"?><?OFX OFXHEADER="200" VERSION="211"?>
<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><ACCTID>X-1</ACCTID></BANKACCTFROM>
<BANKTRANLIST><DTSTART>20260901</DTSTART><DTEND>20260930</DTEND>
<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260905120000.000[-5:EST]</DTPOSTED><TRNAMT>-12,50</TRNAMT>
<FITID>a1</FITID><NAME>AT&amp;T WIRELESS</NAME><MEMO>BILL</MEMO></STMTTRN>
<STMTTRN><TRNTYPE>CHECK</TRNTYPE><DTPOSTED>20260907</DTPOSTED><TRNAMT>-100.00</TRNAMT>
<FITID>a2</FITID><CHECKNUM>0001042</CHECKNUM><NAME>CHECK</NAME></STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>887.50</BALAMT><DTASOF>20260930</DTASOF></LEDGERBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"""


class OfxReading(unittest.TestCase):
    def test_sgml_sample(self):
        st = ingest.read_ofx(os.path.join(HERE, "sample_statement.ofx"))
        self.assertEqual(len(st.lines), 15)
        self.assertEqual(st.closing, 5376892)
        self.assertEqual((st.start, st.end), (date(2026, 9, 1), date(2026, 9, 30)))
        self.assertEqual(st.lines[0].ref, "1038")
        self.assertEqual(st.lines[6].text, "WIRE TYRELL SYSTEMS INV 3317")
        self.assertEqual(st.lines[6].src, "sample_statement.ofx#FITID F2007")
        self.assertEqual(len(st.issues), 1)
        self.assertIn("duplicate FITID F2007", st.issues[0])

    def test_xml_form_entities_and_comma_decimal(self):
        st = ingest.parse_ofx(OFX_XML, "x.ofx")
        self.assertEqual([(t.id, t.amount, t.text, t.ref) for t in st.lines],
                         [("a1", -1250, "AT&T WIRELESS BILL", ""), ("a2", -10000, "CHECK", "1042")])
        self.assertEqual(st.closing, 88750)
        self.assertEqual(st.issues, [])

    def test_failures_name_the_record(self):
        with self.assertRaisesRegex(ValueError, "not an OFX"):
            ingest.parse_ofx("date,amount\n2026-09-01,5", "x.csv")
        with self.assertRaisesRegex(ValueError, "transaction 1 has no FITID"):
            ingest.parse_ofx(OFX_XML.replace("<FITID>a1</FITID>", ""))
        with self.assertRaisesRegex(ValueError, "a2 TRNAMT"):
            ingest.parse_ofx(OFX_XML.replace("-100.00", "one hundred"))
        with self.assertRaisesRegex(ValueError, "a1 DTPOSTED"):
            ingest.parse_ofx(OFX_XML.replace("20260905120000.000[-5:EST]", "Sept 5"))

    def test_issues_that_do_not_stop_the_read(self):
        st = ingest.parse_ofx(OFX_XML.replace("<DTPOSTED>20260907", "<DTPOSTED>20261007"))
        self.assertIn("outside the statement period", st.issues[0])
        st = ingest.parse_ofx(OFX_XML.replace("<BALAMT>887.50</BALAMT>", ""))
        self.assertIsNone(st.closing)
        self.assertIn("closing balance", st.issues[0])


BANK_CSV = """Account,SYNTHETIC-0001
Statement period,09/01/2026 - 09/30/2026

Posting Date,Description,Check Number,Debit,Credit,Balance
09/02/2026,"WEB PMT REGUS, SUITE 4",,"3,200.00",,"45,010.55"
09/03/2026,CHECK PAID,1038,640.00,,"44,370.55"
09/09/2026,WIRE TYRELL SYSTEMS,,,"12,000.00","56,370.55"
"""


class CsvReading(unittest.TestCase):
    def test_bank_export_with_preamble_and_debit_credit_columns(self):
        st = ingest.parse_bank_csv(BANK_CSV)
        self.assertEqual([(t.date.day, t.amount, t.ref) for t in st.lines],
                         [(2, -320000, ""), (3, -64000, "1038"), (9, 1200000, "")])
        self.assertEqual(st.lines[0].text, "WEB PMT REGUS, SUITE 4")
        self.assertEqual(st.lines[0].src, "bank.csv:row 5")
        self.assertEqual((st.opening, st.closing), (4821055, 5637055))
        self.assertEqual(st.issues, [])

    def test_newest_first_export(self):
        head, rows = BANK_CSV.split("Balance\n")
        st = ingest.parse_bank_csv(head + "Balance\n" + "\n".join(rows.strip().split("\n")[::-1]) + "\n")
        self.assertEqual((st.opening, st.closing), (4821055, 5637055))

    def test_missing_row_breaks_the_running_balance(self):
        lines = BANK_CSV.split("\n")
        del lines[5]
        st = ingest.parse_bank_csv("\n".join(lines))
        self.assertIsNone(st.closing)
        self.assertIn("running balance breaks at row 6", st.issues[0])

    def test_errors_name_the_row(self):
        with self.assertRaisesRegex(ValueError, "row 6: unrecognised date"):
            ingest.parse_bank_csv(BANK_CSV.replace("09/03/2026", "the third"))
        with self.assertRaisesRegex(ValueError, "row 6: both debit and credit"):
            ingest.parse_bank_csv(BANK_CSV.replace("1038,640.00,,", "1038,640.00,5.00,"))
        with self.assertRaisesRegex(ValueError, "row 7: not a money amount"):
            ingest.parse_bank_csv(BANK_CSV.replace('"12,000.00"', "12k"))
        with self.assertRaisesRegex(ValueError, "no header row"):
            ingest.parse_bank_csv("a,b\n1,2\n")
        with self.assertRaisesRegex(ValueError, "no text column"):
            ingest.parse_bank_csv("Date,Amount\n2026-09-01,5\n")

    def test_ledger_debit_is_money_in_bank_debit_is_money_out(self):
        text = "Date,Description,Debit,Credit\n2026-09-01,x,10.00,\n2026-09-02,y,,4.00\n"
        self.assertEqual([t.amount for t in ingest.parse_ledger_csv(text)], [1000, -400])
        self.assertEqual([t.amount for t in ingest.parse_bank_csv(text).lines], [-1000, 400])

    def test_sample_ledger_export(self):
        led = ingest.read_ledger_csv(os.path.join(HERE, "sample_gl.csv"))
        self.assertEqual(len(led), 17)
        self.assertEqual((led[0].id, led[0].date, led[0].amount, led[0].ref),
                         ("G101", date(2026, 8, 24), -64000, "1038"))
        self.assertEqual(led[6].ref, "stripe")


CLIENT = Rules(pair_interchangeable=True, channel_fees={"stripe": (290, 30)})
SEPT = date(2026, 9, 1)


class Workpaper(unittest.TestCase):
    def setUp(self):
        self.st = ingest.read_ofx(os.path.join(HERE, "sample_statement.ofx"))
        self.led = ingest.read_ledger_csv(os.path.join(HERE, "sample_gl.csv"))
        self.res = reconcile(self.st.lines, self.led, CLIENT)
        self.rep = packet.build(self.st.lines, self.led, self.res, self.st.closing, 4642055, SEPT,
                                prepared_at="t0")

    def test_sample_matches(self):
        self.assertEqual(pairs(self.res), {
            "F2001": ["G101"], "F2002": ["G103"], "F2003": ["G104"], "F2004": ["G105"], "F2005": ["G106"],
            "F2006": ["G107", "G108", "G109"], "F2007": ["G110"], "F2008": ["G111"], "F2009": ["G112"],
            "F2014": ["G116"]})
        self.assertEqual({x["bank"]: x["code"] for x in self.res.review},
                         {"F2011": "TRANSPOSITION", "F2012": "AMBIGUOUS"})

    def test_tie_out_difference_is_exactly_the_review_items(self):
        t = self.rep["tie_out"]
        self.assertEqual(t["adjusted_bank"], 5376892 - 115000 + 230000)
        self.assertEqual(t["difference"], -484500)
        self.assertEqual(t["in_review"], -484500)
        self.assertEqual(t["unlocated"], 0)
        self.assertEqual(self.rep["status"], "open_items")

    def test_drafted_entries_are_prepared_never_posted(self):
        e = {x["memo"]: x for x in self.rep["proposed_entries"]}
        self.assertEqual(e["stripe fee on payout F2006"]["amount"], 5423)
        self.assertEqual(e["stripe fee on payout F2006"]["debit"], "6020 Merchant processing fees")
        self.assertEqual(e["INTEREST PAID"]["credit"], "7010 Interest income")
        self.assertEqual({x["approval_state"] for x in self.rep["proposed_entries"]}, {"prepared"})
        self.assertNotIn("posted", str(self.rep["audit"]) + str(self.rep["packets"]))

    def test_routing_by_size(self):
        who = {p["bank"]["id"]: p["reviewer"] for p in self.rep["packets"]}
        self.assertEqual(who, {"F2011": "controller", "F2012": "staff accountant", "F2013": "staff accountant"})
        policy = dict(packet.DEFAULT_POLICY, controller_threshold=100)
        rep = packet.build(self.st.lines, self.led, self.res, self.st.closing, 4642055, SEPT, policy, "t0")
        self.assertEqual({p["reviewer"] for p in rep["packets"]}, {"controller"})

    def test_every_bank_line_has_one_audit_record_with_the_required_fields(self):
        self.assertEqual(sorted(a["bank"] for a in self.rep["audit"]), sorted(t.id for t in self.st.lines))
        for a in self.rep["audit"]:
            for k in ("source_refs", "extracted_facts", "rule_basis", "suggested_action", "reviewer",
                      "approval_state", "prepared_at"):
                self.assertIn(k, a)
            self.assertTrue(a["source_refs"] and a["rule_basis"])

    def test_reviewer_decisions_close_the_difference(self):
        res2 = packet.apply_decisions(self.st.lines, self.led, self.res, [
            {"bank": "F2011", "ledger": ["G113"], "by": "kim"}, {"bank": "F2012", "ledger": ["G114"], "by": "kim"}])
        rep = packet.build(self.st.lines, self.led, res2, self.st.closing, 4642055, SEPT, prepared_at="t1")
        self.assertEqual(rep["tie_out"]["difference"], 0)
        self.assertEqual(rep["tie_out"]["deposits_in_transit"], 230000 + 480000)   # G115 is now in transit
        fix = [e for e in rep["proposed_entries"] if "correct G113" in e["memo"]]
        self.assertEqual(fix[0]["amount"], 4500)
        self.assertEqual([p["code"] for p in rep["packets"]], ["NOT_IN_BOOKS"])
        self.assertEqual(len(self.res.review), 2, "the original result must not be changed")
        done = [a for a in rep["audit"] if a["bank"] == "F2011"][0]
        self.assertEqual((done["reviewer"], done["approval_state"]), ("kim", "approved"))

    def test_decision_none_of_these(self):
        res2 = packet.apply_decisions(self.st.lines, self.led, self.res,
                                      [{"bank": "F2012", "ledger": [], "by": "kim"}])
        self.assertIn("F2012", res2.unmatched_bank)
        self.assertTrue({"G114", "G115"} <= set(res2.unmatched_ledger))
        rep = packet.build(self.st.lines, self.led, res2, self.st.closing, 4642055, SEPT, prepared_at="t1")
        self.assertEqual(rep["tie_out"]["unlocated"], 0)

    def test_bad_decisions_are_refused(self):
        for bad, msg in (({"bank": "F2001", "ledger": ["G101"], "by": "kim"}, "not in review"),
                         ({"bank": "F2012", "ledger": ["G110"], "by": "kim"}, "not a candidate"),
                         ({"bank": "F2012", "ledger": ["G114"], "by": ""}, "no reviewer")):
            with self.assertRaisesRegex(ValueError, msg):
                packet.apply_decisions(self.st.lines, self.led, self.res, [bad])

    def test_one_entry_cannot_be_cleared_twice(self):
        bank = [T("B1", 20, 4800, "WIRE STERLING"), T("B2", 21, 4800, "WIRE STERLING"), T("B3", 21, 4800, "WIRE STERLING")]
        led = [T("L1", 19, 4800, "Invoice Sterling Draper"), T("L2", 19, 4800, "Invoice Sterling Draper")]
        res = reconcile(bank, led)
        with self.assertRaisesRegex(ValueError, "already cleared"):
            packet.apply_decisions(bank, led, res, [{"bank": "B1", "ledger": ["L1"], "by": "kim"},
                                                    {"bank": "B2", "ledger": ["L1"], "by": "kim"}])
        res2 = packet.apply_decisions(bank, led, res, [{"bank": "B1", "ledger": ["L1"], "by": "kim"},
                                                       {"bank": "B2", "ledger": ["L2"], "by": "kim"}])
        self.assertEqual(res2.review, [])
        self.assertEqual(res2.unmatched_bank, ["B3"])

    def test_missing_statement_line_blocks_the_workpaper(self):
        for gone in ("F2003", "F2010", "F2012"):       # a matched line, a bank-only line, a review line
            cut = [t for t in self.st.lines if t.id != gone]
            amount = next(t.amount for t in self.st.lines if t.id == gone)
            rep = packet.build(cut, self.led, reconcile(cut, self.led, CLIENT), self.st.closing, 4642055, SEPT)
            self.assertEqual(rep["status"], "blocked", gone)
            self.assertEqual(rep["tie_out"]["unlocated"], amount, gone)
            self.assertEqual(rep["packets"][0]["code"], "UNLOCATED_DIFFERENCE")
            self.assertEqual(rep["packets"][0]["reviewer"], "controller")

    def test_wrong_opening_balance_blocks_the_workpaper(self):
        rep = packet.build(self.st.lines, self.led, self.res, self.st.closing, 4642055 + 1, SEPT)
        self.assertEqual((rep["status"], rep["tie_out"]["unlocated"]), ("blocked", -1))

    def test_generated_months_tie_out_on_both_profiles(self):
        for prof, seeds in ((gen.TUNE, range(4)), (gen.HOLDOUT, range(10000, 10004))):
            for seed in seeds:
                bk = gen.make_books(seed, prof)
                r = reconcile(bk["bank"], bk["ledger"], CLIENT)
                rep = packet.build(bk["bank"], bk["ledger"], r, bk["bank_closing"], bk["book_opening"],
                                   bk["period_start"])
                self.assertEqual(rep["tie_out"]["unlocated"], 0, (prof["name"], seed))
                self.assertEqual(rep["tie_out"]["difference"], rep["tie_out"]["in_review"])

    def test_render_and_demo_run(self):
        text = packet.render(self.rep)
        self.assertIn("Adjusted bank balance                             54,918.92", text)
        self.assertIn("[TRANSPOSITION] F2011", text)
        import contextlib
        import io
        import demo
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            demo.main()
        self.assertIn("status: blocked, unlocated difference: -149.90", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
