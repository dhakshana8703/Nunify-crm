import unittest
from datetime import date

from crm_core.fit_scoring import (
    DEFAULT_QUALIFIED_AT,
    DEFAULT_SCORING_WEIGHTS,
    FitEvidence,
    detect_link_platform,
    evaluate_account_fit,
    merged_scoring_weights,
    score_platform_signal,
    validate_scoring_weights,
)


TODAY = date(2026, 12, 18)


class FitScoringCoreTest(unittest.TestCase):
    def _config(self, **overrides):
        cfg = {
            "qualified_at": DEFAULT_QUALIFIED_AT,
            "rules_version": 1,
            "scoring_weights": dict(DEFAULT_SCORING_WEIGHTS),
        }
        cfg.update(overrides)
        return cfg

    def test_missing_data_scores_zero_without_penalties_and_reconciles(self):
        result = evaluate_account_fit(FitEvidence(), observed_on=TODAY, config=self._config())
        self.assertEqual(result["score"], 0)
        self.assertFalse(result["excluded"])
        self.assertEqual(result["signals"], [])
        self.assertEqual(len(result["breakdown"]), 7)
        self.assertEqual(sum(item["points"] for item in result["breakdown"]), result["score"])
        platform_row = next(row for row in result["breakdown"] if row["factor"] == "platform")
        self.assertFalse(platform_row["label"].startswith("Registration platform - "))

    def test_isolated_platform_scoring_separates_identity_and_confidence(self):
        weights = dict(DEFAULT_SCORING_WEIGHTS)
        # Cvent confirmed awards +30
        cvent_conf = score_platform_signal("cvent", "confirmed", None, weights, evidence_url="https://web.cvent.com/1")
        self.assertEqual(cvent_conf["points"], 30)
        self.assertEqual(cvent_conf["label"], "Registration platform - Cvent")
        self.assertEqual(cvent_conf["input_value"], "Cvent (confirmed)")

        # Website-detected Cvent without Cvent source confirmation scores detected paid platform (+15)
        cvent_det = score_platform_signal("cvent", "detected", None, weights, evidence_url="https://assoc.org/conf")
        self.assertEqual(cvent_det["points"], 15)
        self.assertEqual(cvent_det["label"], "Registration platform - Cvent")
        self.assertEqual(cvent_det["input_value"], "Cvent (detected)")

        # Other paid platforms (Swoogo, Bizzabo, etc.) award +15 and preserve provider identity
        swoogo = score_platform_signal("other_detected", "detected", "Swoogo", weights)
        self.assertEqual(swoogo["points"], 15)
        self.assertEqual(swoogo["label"], "Registration platform - Swoogo")
        bizzabo = score_platform_signal("other_detected", "confirmed", "Bizzabo", weights)
        self.assertEqual(bizzabo["points"], 15)
        self.assertEqual(bizzabo["label"], "Registration platform - Bizzabo")

        # None and unknown award 0 and do not emit Registration platform - prefix
        none_row = score_platform_signal("none", "confirmed", None, weights)
        self.assertEqual(none_row["points"], 0)
        self.assertFalse(none_row["label"].startswith("Registration platform - "))

    def test_all_section_4_4_factors_and_exact_weights(self):
        assoc_full = FitEvidence(
            platform="cvent",
            platform_confidence="confirmed",
            runs_conference=True,
            conference_label="Annual Conference",
            next_event_date="2027-06-15",
            events_per_year=5,
            organization_type="Association",
            members=12500,
            has_directory_evidence=True,
            source_count=2,
        )
        res = evaluate_account_fit(assoc_full, observed_on=TODAY, config=self._config())
        # 30 + 20 + 20 + 10 + 15 + 10 = 105
        self.assertEqual(res["score"], 105)
        self.assertEqual(sum(s["points"] for s in res["signals"]), 105)
        self.assertEqual(sum(b["points"] for b in res["breakdown"]), 105)

        agency_with_detected = FitEvidence(
            platform="other_detected",
            platform_confidence="detected",
            platform_detail="Swoogo",
            runs_conference=True,
            next_event_date="2027-02-01",
            organization_type="Agency",
            members=15000,  # Ignored because organization_type is Agency, not Association
            source_count=3,
        )
        agency_res = evaluate_account_fit(agency_with_detected, observed_on=TODAY, config=self._config())
        # 15 (Swoogo) + 20 (conf) + 5 (1-3m) + 10 (agency) + 10 (2+ sources) = 60
        self.assertEqual(agency_res["score"], 60)
        mem_row = next(r for r in agency_res["breakdown"] if r["factor"] == "association_members")
        self.assertEqual(mem_row["points"], 0)
        self.assertIn("non-Association", mem_row["reason"])

    def test_membership_tiers_and_unknown_type_with_directory_signal(self):
        cfg = self._config()
        # 1,000-9,999 -> +8
        mid = evaluate_account_fit(
            FitEvidence(organization_type="Association", members=1000), observed_on=TODAY, config=cfg
        )
        self.assertEqual(mid["score"], 8)
        top_mid = evaluate_account_fit(
            FitEvidence(organization_type="Association", members=9999), observed_on=TODAY, config=cfg
        )
        self.assertEqual(top_mid["score"], 8)
        # 10,000+ -> +15
        high = evaluate_account_fit(
            FitEvidence(organization_type="Association", members=10000), observed_on=TODAY, config=cfg
        )
        self.assertEqual(high["score"], 15)
        # < 1,000 -> 0
        low = evaluate_account_fit(
            FitEvidence(organization_type="Association", members=999), observed_on=TODAY, config=cfg
        )
        self.assertEqual(low["score"], 0)
        # Unknown org type with Directory / crawl member signal still scores member points
        untyped = evaluate_account_fit(
            FitEvidence(organization_type="Unknown", members=5000, has_crawl_member_signal=True),
            observed_on=TODAY, config=cfg,
        )
        self.assertEqual(untyped["score"], 8)
        # Corporate org type does not score Association members
        corp = evaluate_account_fit(
            FitEvidence(organization_type="Corporate", members=50000), observed_on=TODAY, config=cfg
        )
        self.assertEqual(corp["score"], 0)

    def test_next_event_timing_boundaries(self):
        cfg = self._config()
        # TODAY = 2026-12-18
        # +1m = 2027-01-18, +4m = 2027-04-18, +9m = 2027-09-18
        cases = (
            ("2026-12-17", 0),   # past
            ("2027-01-17", 0),   # < 1 month
            ("2027-01-18", 5),   # exact 1 month boundary
            ("2027-03-31", 5),   # between 3m and 4m (no dead zone)
            ("2027-04-17", 5),   # day before 4m
            ("2027-04-18", 20),  # exact 4m start
            ("2027-09-18", 20),  # exact 9m end
            ("2027-09-19", 0),   # > 9 months
        )
        for day_str, expected in cases:
            with self.subTest(next_event=day_str):
                res = evaluate_account_fit(
                    FitEvidence(next_event_date=day_str), observed_on=TODAY, config=cfg
                )
                self.assertEqual(res["score"], expected)

    def test_suppressed_account_is_excluded_without_zeroing_evidence_score(self):
        res = evaluate_account_fit(
            FitEvidence(
                platform="cvent", platform_confidence="confirmed", runs_conference=True,
                next_event_date="2027-05-01", suppressed=True,
            ),
            observed_on=TODAY, config=self._config(),
        )
        self.assertTrue(res["excluded"])
        self.assertEqual(res["score"], 70)
        self.assertEqual(sum(item["points"] for item in res["breakdown"]), 70)
        self.assertEqual(sum(item["points"] for item in res["signals"]), 70)

    def test_weight_validation_and_defaults(self):
        merged = merged_scoring_weights({"platform_cvent_confirmed": 40})
        self.assertEqual(merged["platform_cvent_confirmed"], 40)
        self.assertEqual(merged["runs_conference"], 20)

        valid_w, threshold = validate_scoring_weights(merged, "45")
        self.assertEqual(valid_w["platform_cvent_confirmed"], 40)
        self.assertEqual(threshold, 45)

        bad_missing = dict(DEFAULT_SCORING_WEIGHTS)
        bad_missing.pop("multi_source")
        with self.assertRaises(ValueError):
            validate_scoring_weights(bad_missing, 40)

        with self.assertRaises(ValueError):
            validate_scoring_weights(dict(DEFAULT_SCORING_WEIGHTS, agency_multiplier=-1), 40)
        with self.assertRaises(ValueError):
            validate_scoring_weights(dict(DEFAULT_SCORING_WEIGHTS, agency_multiplier=501), 40)
        with self.assertRaises(ValueError):
            validate_scoring_weights(dict(DEFAULT_SCORING_WEIGHTS, agency_multiplier=True), 40)
        with self.assertRaises(ValueError):
            validate_scoring_weights(DEFAULT_SCORING_WEIGHTS, -5)

    def test_detect_link_platform_uses_config_domains(self):
        domains = {"cvent.com": "Cvent", "swoogo.com": "Swoogo"}
        self.assertEqual(
            detect_link_platform(["https://events.swoogo.com/demo"], domains, "https://assoc.org"),
            ("other_detected", "Swoogo", "https://assoc.org"),
        )
        self.assertEqual(
            detect_link_platform(["https://web.cvent.com/e/1"], domains, "https://assoc.org"),
            ("cvent", "Cvent", "https://assoc.org"),
        )
        self.assertIsNone(detect_link_platform(["https://facebook.com/assoc"], domains))


if __name__ == "__main__":
    unittest.main()
