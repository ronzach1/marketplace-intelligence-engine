import json
import tempfile
import unittest
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import engine
from complete_scan import restore_value, tag_value
from history import History
from job_runner import Job, record_losses
import publication
import scanner
import sheets
import validated as v
from test_publication_acceptance import Workbook, profile, report
from test_scanner import ApiFixture, evaluate, offer


D = v.D


class WithdrawalFeeTests(unittest.TestCase):
    def test_standard_borderline_and_raw_reconciliation(self):
        api = ApiFixture()
        api.cost = "12.18"
        previous = evaluate(api, tracked=True, withdrawal_rate=D("0"))
        current = evaluate(api, tracked=True)
        old, new = previous["selection"][1], current["selection"][1]
        self.assertEqual(previous["status"], "STANDARD")
        self.assertEqual(current["status"], engine.NEAR)
        self.assertEqual(current["profitable_stock"], 0)
        self.assertEqual(new["other_income_eur"], old["other_income_eur"])
        self.assertEqual(new["simulator_fee_match"], "Standard fee")
        self.assertEqual(new["current_proceeds_eur"], old["current_proceeds_eur"] * (1 - v.DEFAULT_WITHDRAWAL_RATE))
        self.assertEqual(new["effective_fee_eur"], new["tested_base_eur"] - new["current_proceeds_eur"])

    def test_legacy_evidence_rebuilds_without_changing_stored_quote_or_double_deducting(self):
        with tempfile.TemporaryDirectory() as temp:
            history = History(Path(temp))
            try:
                old = evaluate(ApiFixture(), withdrawal_rate=D("0"))
                old.pop("withdrawal_fee_rate")
                old["new_state"] = "positive"
                info = report("20320405T100000000000Z")
                history.save(info, [old], [])
                original, = history.db.execute("SELECT evidence FROM evaluations").fetchone()
                display, = publication.consolidated(history.db, info["id"], v.now(), D("4.00"))
                tier = display["selection"][1]
                self.assertEqual(display["checked_at"], old["checked_at"])
                self.assertFalse(display["actionable"])
                self.assertEqual(tier["current_proceeds_eur"], D("12.19644"))
                self.assertFalse(engine.reprice_evidence(display, v.DEFAULT_WITHDRAWAL_RATE))
                self.assertEqual(tier["current_proceeds_eur"], D("12.19644"))
                self.assertEqual(history.db.execute("SELECT evidence FROM evaluations").fetchone()[0], original)
            finally:
                history.close()

    def test_replaced_legacy_trial_does_not_invalidate_negative_or_carried_evidence(self):
        api = ApiFixture()
        api.cost = "12.18"
        old = evaluate(api, tracked=True, withdrawal_rate=D(0))
        old.pop("withdrawal_fee_rate")
        self.assertEqual([t["tested_base_eur"] for t in old["simulations"]], [D("15.00"), D("14.18")])
        repriced = deepcopy(old)
        engine.reprice_evidence(repriced, v.DEFAULT_WITHDRAWAL_RATE)
        tier = repriced["listings"][0]["tiers"][0]
        self.assertEqual(tier["status"], v.CONFIRMED_NEGATIVE)
        self.assertEqual(tier["tested_base_eur"], D("14.18"))
        self.assertEqual(tier["valid_until"], old["valid_until"])

        api.cost = "10.00"
        old = evaluate(api, tracked=True, withdrawal_rate=D(0))
        refresh = {**old, "previous_state": "positive", "status": "Incomplete",
                   "actionable": False, "pricing_freshness": "unverified"}
        history = Mock()
        history.last_verified_opportunities.return_value = [old]
        carried, = scanner.carry_prior_opportunities([refresh], history, v.now())
        self.assertEqual(carried["checked_at"], old["checked_at"])
        self.assertEqual(carried["selection"][1]["current_proceeds_eur"], D("12.19644"))
        self.assertFalse(carried["actionable"])

    def test_repricing_retains_promotion_validation_and_comparison(self):
        api = ApiFixture()
        api.retail = [offer("rival", "Rival", "15.00", "15.30")]
        api.promo = True
        at = v.now()
        term = {"cap_eur": "14.25", "promo_rate": "0.025", "promo_fixed_eur": "0.55",
                "starts_cet": (at - timedelta(days=1)).isoformat(), "ends_cet": (at + timedelta(days=1)).isoformat()}
        old = evaluate(api, term, tracked=True, withdrawal_rate=D(0))
        self.assertEqual(old["status"], "PROMO ENHANCED")
        prior = old["selection"][1]
        standard_proceeds = prior["best_standard_profit_eur"] + prior["cost"] + old["reserve"]
        engine.reprice_evidence(old, v.DEFAULT_WITHDRAWAL_RATE)
        chosen = old["listings"][0]["tiers"][0]
        self.assertEqual(chosen["current_proceeds_eur"], chosen["marketplace_proceeds_eur"] * (1 - v.DEFAULT_WITHDRAWAL_RATE))
        self.assertEqual(chosen["best_standard_tested_base_eur"], D("15.00"))
        self.assertEqual(chosen["best_standard_profit_eur"], standard_proceeds * (1 - v.DEFAULT_WITHDRAWAL_RATE) - chosen["cost"] - old["reserve"])

        api.retail = [offer("rival", "Rival", "14.25", "14.49")]
        api.promo = False
        api.cost = "13.02"
        old = evaluate(api, term, tracked=True, withdrawal_rate=D(0))
        tier = deepcopy(old["listings"][0]["tiers"][0])
        self.assertEqual(tier["reason"], "The simulator did not confirm the modeled promotional profit")
        engine.reprice_evidence(old, D(".02"))
        self.assertEqual(old["listings"][0]["tiers"][0], tier)

    def test_older_snapshot_is_replaced_and_legacy_loss_delivers_once(self):
        for old_rate, already_written in ((None, False), (None, True), ("0.012", False)):
            with self.subTest(old_rate=old_rate, already_written=already_written), tempfile.TemporaryDirectory() as temp:
                state = Path(temp)
                history = History(state)
                try:
                    old = evaluate(ApiFixture(), withdrawal_rate=D("0"))
                    old.pop("withdrawal_fee_rate")
                    old["new_state"] = "positive"
                    info = report("20320405T100000000000Z")
                    marker = "a" * 32
                    history.save(info, [old], [],
                                 before_commit=lambda db: publication.enqueue(db, info, marker))
                    costly = ApiFixture()
                    costly.cost = "14.20"
                    loss = evaluate(costly, tracked=True, withdrawal_rate=D(0))
                    loss.pop("withdrawal_fee_rate")
                    loss["sku"] = "93010000002002"
                    self.assertEqual(loss["status"], v.CONFIRMED_NEGATIVE)
                    self.assertEqual(publication.loss_for_publication(
                        json.dumps(loss, default=tag_value), v.DEFAULT_WITHDRAWAL_RATE, restore_value)["checked_at"], loss["checked_at"])
                    with history.db:
                        record_losses(history.db, [], [loss])
                        published_losses = dict(history.db.execute("SELECT sku,row FROM pending_job_losses"))
                        snapshot = {**info, "market_withdrawal_fee_rate": old_rate}
                        history.db.execute("UPDATE publication_work SET payload=?", (json.dumps(
                            [snapshot, [], published_losses if already_written else {}]),))
                    job = Job("retry-publication", profile(state))

                    job.write_receipt = Mock()
                    workbook = Workbook()
                    workbook.marker = marker if already_written else None
                    with patch.object(publication, "SheetsPublisher", return_value=sheets.SheetsPublisher(job.workbook, workbook)):
                        self.assertTrue(publication.publish_pending(job, history, D("4.00")))
                        self.assertTrue(publication.publish_pending(job, history, D("4.00")))
                    self.assertEqual(workbook.writes, 1)
                    self.assertNotEqual(workbook.marker, marker)
                    self.assertEqual(workbook.rows[0][5]["values"][7]["userEnteredValue"]["numberValue"], 12.19644)
                    action_rows = workbook.rows[0][6:]
                    self.assertEqual(len(action_rows), int(not already_written))
                    if action_rows:
                        self.assertIn("NO LONGER PROFITABLE", action_rows[0]["values"][sheets.ACTION.index("Commission")]["userEnteredValue"]["stringValue"])
                    self.assertEqual(history.db.execute("SELECT count(*) FROM pending_job_losses").fetchone()[0], 0)
                    self.assertEqual(history.db.execute(
                        "SELECT count(*) FROM publications WHERE status='VERIFIED_PRIOR_POLICY'").fetchone()[0],
                        int(already_written))
                finally:
                    history.close()
