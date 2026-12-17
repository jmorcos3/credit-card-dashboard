import json
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import sync_points as sp

SINCE = date(2026, 12, 15)


def at(day):
    return int(datetime(2026, 12, day, 15, tzinfo=timezone.utc).timestamp())


def txn(amount, text, day=18, **extra):
    return {"id": f"{text}{day}{amount}", "amount": str(amount), "description": text,
            "posted": at(day), **extra}


def account(name, org, *txns):
    return {"name": name, "org": org, "transactions": list(txns)}


GOLD = sp.CARDS[0]
BEVY = sp.CARDS[1]
CFU = sp.CARDS[2]


class Points(unittest.TestCase):
    def test_each_charge_earns_its_category_rate(self):
        got = sp.points(GOLD, [txn(-100, "JOE'S PIZZA"), txn(-50, "WHOLE FOODS MARKET"),
                               txn(-200, "DELTA AIR LINES"), txn(-30, "HARDWARE STORE")], SINCE)
        self.assertEqual(got, 100 * 4 + 50 * 4 + 200 * 3 + 30)

    def test_merchant_code_beats_the_text(self):
        self.assertEqual(sp.points(GOLD, [txn(-10, "TST* LUCALI", mcc="5812")], SINCE), 40)

    def test_marriott_on_the_bevy_and_its_base_rate(self):
        got = sp.points(BEVY, [txn(-300, "COURTYARD BY MARRIOTT", mcc="5812"), txn(-10, "SUBWAY FARE")], SINCE)
        self.assertEqual(got, 300 * 6 + 10 * 2)

    def test_freedom_unlimited_rates(self):
        self.assertEqual(sp.points(CFU, [txn(-100, "AMAZON"), txn(-20, "SUSHI YASUDA")], SINCE), 150 + 60)

    def test_payments_fees_and_statement_credits_earn_nothing(self):
        got = sp.points(GOLD, [txn(2500, "ONLINE PAYMENT - THANK YOU"), txn(-325, "ANNUAL MEMBERSHIP FEE"),
                               txn(10, "AMEX DINING CREDIT"), txn(-41.2, "INTEREST CHARGE ON PURCHASES")], SINCE)
        self.assertEqual(got, 0)

    def test_a_refund_takes_its_points_back(self):
        self.assertEqual(sp.points(GOLD, [txn(-100, "JOE'S PIZZA"), txn(25, "JOE'S PIZZA")], SINCE), 300)

    def test_never_below_zero(self):
        self.assertEqual(sp.points(GOLD, [txn(80, "NORDSTROM")], SINCE), 0)

    def test_only_posted_charges_after_the_snapshot_count(self):
        got = sp.points(GOLD, [txn(-100, "A", day=15), txn(-100, "B", day=14),
                               txn(-100, "C", day=16), txn(-100, "D", pending=True),
                               {"id": "x", "amount": "-100", "description": "no date"},
                               {"id": "y", "amount": "junk", "description": "E", "posted": at(18)}], SINCE)
        self.assertEqual(got, 100)

    def test_purchase_date_is_used_over_posting_date(self):
        self.assertEqual(sp.points(GOLD, [txn(-100, "A", day=17, transacted_at=at(14))], SINCE), 0)


class Estimate(unittest.TestCase):
    def accounts(self):
        return [account("American Express® Gold Card", "American Express", txn(-100, "JOE'S PIZZA")),
                account("Marriott Bonvoy Bevy™ Amex® Card", "American Express", txn(-50, "TAXI")),
                account("TOTAL CHECKING (2222)", "Chase Bank", txn(-900, "RENT")),
                account("Individual (3333)", "Fidelity Investments", txn(-5000, "BUY"))]

    def test_cards_are_found_by_bank_and_name_and_nothing_else_is_read(self):
        feed = sp.estimate(self.accounts(), SINCE, today=date(2026, 12, 21))
        self.assertEqual(feed["estimated"], {"mr": 400, "marriott": 100, "ur": 0})
        self.assertEqual([(c["id"], c["linked"]) for c in feed["cards"]],
                         [("gold", True), ("bevy", True), ("cfu", False)])
        self.assertEqual((feed["since"], feed["through"]), ("2026-12-15", "2026-12-21"))

    def test_gold_is_not_confused_with_the_bevy(self):
        self.assertIs(sp.card_for(self.accounts()[0]), GOLD)
        self.assertIs(sp.card_for(self.accounts()[1]), BEVY)
        self.assertIsNone(sp.card_for(account("Gold Savings", "Marcus")))

    def test_the_public_file_has_points_only(self):
        text = json.dumps(sp.estimate(self.accounts(), SINCE))
        for private in ("PIZZA", "TAXI", "RENT", "2222", "3333", "Fidelity", "Bonvoy Bevy™", "amount"):
            self.assertNotIn(private, text)


class Snapshot(unittest.TestCase):
    def test_the_last_entry_in_portfolio_js_sets_the_start(self):
        js = "var P = [\n { date: '2026-11-16', mr: 1 },\n { date: '2026-12-15', mr: 2, note: 'x' }\n];"
        self.assertEqual(sp.last_snapshot(js), SINCE)
        self.assertEqual(sp.last_snapshot((sp.ROOT / "portfolio.js").read_text()), SINCE)

    def test_no_snapshot_is_an_error(self):
        with self.assertRaises(sp.SyncError):
            sp.last_snapshot("var P = [];")


class Fetch(unittest.TestCase):
    CONNS = [{"conn_id": "c", "org_name": "American Express"},
             {"conn_id": "f", "org_name": "Fidelity Investments"}]
    NAMES = [("a", "Gold Card", "c"), ("corp", "Corporate Gold Card (0000)", "c"),
             ("brok", "Individual (3333)", "f")]

    def run_fetch(self, names=None, obey=True):
        """fetch() against a stand-in bridge. Returns its result and the calls."""
        calls, real = [], sp._get
        names = self.NAMES if names is None else names

        def fake(access, start, end, only=None):
            calls.append((start, end, only))
            return {"errlist": ["x"] if len(calls) == 2 else [],
                    "connections": self.CONNS,
                    "accounts": [{"id": i, "name": n, "conn_id": c,
                                  "transactions": [] if only is None else
                                  [{"id": "same"}, {"id": f"{i}{len(calls)}"}]}
                                 for i, n, c in names if only is None or i in only or not obey]}
        sp._get = fake
        try:
            now = int(datetime(2026, 12, 21, tzinfo=timezone.utc).timestamp())
            return sp.fetch("k", date(2026, 9, 1), now=now), calls
        finally:
            sp._get = real

    def test_long_gaps_are_asked_for_in_windows_and_merged(self):
        (accounts, problems), calls = self.run_fetch()
        self.assertIsNone(calls[0][2])                      # first, the names only
        calls = calls[1:]
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(e - s <= sp.WINDOW_DAYS * 86400 for s, e, _ in calls))
        self.assertEqual([calls[i][1] for i in range(2)], [calls[i + 1][0] for i in range(2)])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["org"], "American Express")
        self.assertEqual(sorted(t["id"] for t in accounts[0]["transactions"]), ["a2", "a3", "a4", "same"])
        self.assertEqual(problems, 1)

    def test_charges_are_asked_for_on_your_cards_only(self):
        (accounts, _), calls = self.run_fetch()
        self.assertEqual({tuple(only) for _, _, only in calls[1:]}, {("a",)})
        self.assertEqual([a["name"] for a in accounts], ["Gold Card"])

    def test_a_bridge_that_sends_other_accounts_anyway_is_not_believed(self):
        (accounts, _), _ = self.run_fetch(obey=False)
        self.assertEqual([a["name"] for a in accounts], ["Gold Card"])
        self.assertNotIn("corp", json.dumps(accounts))

    def test_with_no_card_linked_no_charges_are_asked_for(self):
        (accounts, _), calls = self.run_fetch(names=self.NAMES[1:])
        self.assertEqual((accounts, len(calls)), ([], 1))

    def test_a_corporate_card_is_never_one_of_yours(self):
        for name in ("Corporate Card (0000)", "Corporate Gold Card", "Marriott Bonvoy Corporate Card"):
            self.assertIsNone(sp.card_for(account(name, "American Express")))
        self.assertIs(sp.card_for(account("American Express Gold Card (1111)", "American Express")), GOLD)

    def test_requests_name_the_accounts_or_ask_for_no_charges(self):
        seen, real = [], sp._open
        sp._open = lambda req, timeout: seen.append(req.full_url) or b"{}"
        try:
            sp._get("https://u:p@beta-bridge.simplefin.org/simplefin", 1, 2)
            sp._get("https://u:p@beta-bridge.simplefin.org/simplefin", 1, 2, only=["ACT 1", "ACT-2"])
        finally:
            sp._open = real
        self.assertIn("balances-only=1", seen[0])
        self.assertNotIn("account=", seen[0])
        self.assertIn("account=ACT+1&account=ACT-2", seen[1])
        self.assertNotIn("balances-only", seen[1])

    def test_the_key_only_goes_to_simplefin(self):
        for bad in ("https://user:pw@evil.example/simplefin", "http://user:pw@beta-bridge.simplefin.org/simplefin",
                    "https://beta-bridge.simplefin.org/simplefin"):
            with self.assertRaises(sp.SyncError) as ctx:
                sp._get(bad, 0, 1)
            self.assertNotIn("pw", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
