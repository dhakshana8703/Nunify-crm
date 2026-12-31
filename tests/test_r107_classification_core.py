import unittest

from crm_core.account_classification import (
    DEFAULT_CLASSIFICATION_CONFIG,
    classify_account,
    plan_classification_backfill,
    validate_config,
)


class R107ClassificationCoreTest(unittest.TestCase):
    def test_r107_1_strict_eight_rule_ordering_and_precedence(self):
        # Rule 1: manual override beats every automated rule (even if set to Unknown or Corporate on an .edu domain)
        manual = classify_account({"name": "Stanford University", "domain": "stanford.edu",
                                   "organization_type": "Other", "type_rule": "manual"}, {})
        self.assertEqual((manual["organization_type"], manual["type_rule"], manual["type_confidence"],
                          manual["type_review_status"]), ("Other", "manual", "high", "confirmed"))

        # Rule 2: Admin domain list beats .edu/.gov and keywords
        cfg = validate_config(agency_domains="agency-partner.edu", organizer_domains="expo-org.org")
        dom_agency = classify_account({"name": "Partner University", "domain": "sub.agency-partner.edu"}, {}, cfg)
        self.assertEqual((dom_agency["organization_type"], dom_agency["type_rule"], dom_agency["type_confidence"]),
                         ("Agency", "domain_list:agency", "high"))
        dom_org = classify_account({"name": "Plain Name", "domain": "expo-org.org"}, {}, cfg)
        self.assertEqual((dom_org["organization_type"], dom_org["type_rule"], dom_org["type_confidence"]),
                         ("Organizer", "domain_list:organizer", "high"))

        # Rule 3: Education and government TLDs beat name keywords
        for domain, expected in (
            ("mit.edu", ("University", "tld:university")),
            ("ox.ac.uk", ("University", "tld:university")),
            ("sydney.edu.au", ("University", "tld:university")),
            ("nasa.gov", ("Government", "tld:government")),
            ("cabinetoffice.gov.uk", ("Government", "tld:government")),
            ("army.mil", ("Government", "tld:government")),
        ):
            res = classify_account({"name": "Events Management Council", "domain": domain}, {}, DEFAULT_CLASSIFICATION_CONFIG)
            self.assertEqual((res["organization_type"], res["type_rule"], res["type_confidence"]),
                             (*expected, "high"), domain)

        # Verify .ac.com is NOT falsely classified as university
        ac_com = classify_account({"name": "Northridge", "domain": "northridge.ac.com"}, {})
        self.assertEqual(ac_com["organization_type"], "Corporate")

        # Rule 4: Association keywords beat Rule 5 agency keywords (spec Rule 5 exclusion)
        assoc_with_events = classify_account(
            {"name": "American Society for Association Events", "domain": "asae.com"}, {})
        self.assertEqual((assoc_with_events["organization_type"], assoc_with_events["type_rule"],
                          assoc_with_events["type_confidence"]),
                         ("Association", "keyword:association", "high"))
        college_of = classify_account({"name": "American College of Cardiology", "domain": "acc.org"}, {})
        self.assertEqual((college_of["organization_type"], college_of["type_rule"], college_of["type_confidence"]),
                         ("Association", "keyword:association", "high"))
        plain_college = classify_account({"name": "College Hill Group", "domain": "collegehill.com"}, {})
        self.assertEqual(plain_college["organization_type"], "Corporate")

        # Rule 5 & 6: Website title keywords and Media Group event gate
        agency = classify_account({"name": "Spark Co", "domain": "sparkco.com"},
                                  {"website_titles": ["Spark - Experiential & Destination Management"]})
        self.assertEqual((agency["organization_type"], agency["type_rule"], agency["type_confidence"]),
                         ("Agency", "keyword:agency", "medium"))
        organizer = classify_account({"name": "Trade Showcase", "domain": "showcase.com"},
                                     {"website_titles": ["Annual Trade Show and Exhibitions"]})
        self.assertEqual((organizer["organization_type"], organizer["type_rule"], organizer["type_confidence"]),
                         ("Organizer", "keyword:organizer", "medium"))
        media_no_events = classify_account({"name": "Acme Media Group", "domain": "acmemedia.com"},
                                           {"has_event_listings": False})
        self.assertEqual((media_no_events["organization_type"], media_no_events["type_confidence"],
                          media_no_events["type_review_status"]), ("Corporate", "low", "pending"))
        media_with_events = classify_account({"name": "Acme Media Group", "domain": "acmemedia.com"},
                                             {"has_event_listings": True})
        self.assertEqual((media_with_events["organization_type"], media_with_events["type_rule"],
                          media_with_events["type_confidence"]), ("Organizer", "keyword:organizer", "medium"))

        # Rule 7: .org domain fallback (low confidence -> pending review)
        org = classify_account({"name": "Green Harbor Project", "domain": "greenharbor.org.uk"}, {})
        self.assertEqual((org["organization_type"], org["type_rule"], org["type_confidence"], org["type_review_status"]),
                         ("Association", "org_tld:association", "low", "pending"))

        # Rule 8: Corporate fallback (low without Apollo industry, medium with Apollo industry)
        corp_low = classify_account({"name": "Globex Corp", "domain": "globex.com"}, {})
        self.assertEqual((corp_low["organization_type"], corp_low["type_rule"], corp_low["type_confidence"],
                          corp_low["type_review_status"]), ("Corporate", "fallback:corporate", "low", "pending"))
        corp_unmapped = classify_account({"name": "Globex Corp", "domain": "globex.com",
                                     "apollo_industry": "Computer Software"}, {})
        self.assertEqual((corp_unmapped["organization_type"], corp_unmapped["type_rule"], corp_unmapped["type_confidence"],
                          corp_unmapped["type_review_status"]), ("Corporate", "fallback:corporate", "low", "pending"))

    def test_r107_2_apollo_industry_tie_breaker(self):
        nonprofit = classify_account({"name": "Civic Futures", "domain": "civicfutures.com",
                                      "apollo_industry": "Nonprofit Organization Management"}, {})
        self.assertEqual((nonprofit["organization_type"], nonprofit["type_rule"], nonprofit["type_confidence"],
                          nonprofit["type_review_status"]), ("Association", "industry:tie_breaker", "medium", "confirmed"))

        agency_tie = classify_account({"name": "Prime Productions & Expo", "domain": "prime.com",
                                       "apollo_industry": "Events Services"}, {})
        self.assertEqual((agency_tie["organization_type"], agency_tie["type_rule"]),
                         ("Agency", "industry:tie_breaker"))

    def test_r107_5_config_validation_and_backfill_planner(self):
        with self.assertRaises(ValueError):
            validate_config(agency_domains="not a domain")
        with self.assertRaises(ValueError):
            validate_config(industry_rules="hospitality=Agency\ninvalid=")
        cfg = validate_config(agency_domains="one.example\nhttps://www.two.example/about",
                              organizer_domains="expo.example",
                              industry_rules="hospitality=Agency")
        self.assertEqual(cfg["agency_domains"], ["one.example", "two.example"])
        accounts = [
            {"id": 1, "name": "Manual Kept", "domain": "manual.org", "organization_type": "Other", "type_rule": "manual"},
            {"id": 2, "name": "North State", "domain": "north.edu", "organization_type": "Unknown", "type_rule": ""},
            {"id": 3, "name": "Globex Corp", "domain": "globex.com", "organization_type": "Unknown", "type_rule": ""},
        ]
        plan = plan_classification_backfill(accounts, {}, cfg)
        self.assertEqual(plan["summary"]["skipped_manual"], 1)
        self.assertEqual(plan["summary"]["updated"], 2)
        self.assertEqual(plan["summary"]["pending_review"], 1)
        self.assertEqual(plan["summary"]["counts"], {"Corporate": 1, "Other": 1, "University": 1})


if __name__ == "__main__":
    unittest.main()
