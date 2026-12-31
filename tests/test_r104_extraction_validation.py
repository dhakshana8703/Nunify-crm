import unittest
from datetime import date

from crm_core.extraction_validation import event_extraction_flags


class ExtractionValidationTest(unittest.TestCase):
    today = date(2026, 9, 1)

    def test_records_all_distinct_violations_with_original_fields(self):
        flags = event_extraction_flags(
            {"start_date": "Sep 5, 2026", "end_date": "Sep 5, 2031", "organizer_company": "liachaptercommunications"},
            "other.example", self.today,
        )
        self.assertEqual({flag["rule"] for flag in flags}, {
            "event_duration", "event_future_date", "organizer_slug", "organizer_domain_mismatch",
        })
        duration = next(flag for flag in flags if flag["rule"] == "event_duration")
        self.assertEqual((duration["field"], duration["value"]), ("end_date", "Sep 5, 2031"))
        self.assertTrue(all(flag["suggestion"] for flag in flags))

    def test_missing_generic_and_contact_handle_checks(self):
        for details, host, expected in (
            ({}, "", {"missing_organizer", "missing_website"}),
            ({"organizer_company": "Cvent"}, "cvent.com", {"generic_organizer"}),
            ({"organizer_company": "Sam", "organizer_email": "sam@sam.example"}, "sam.example", {"organizer_slug"}),
        ):
            with self.subTest(details=details):
                self.assertEqual({flag["rule"] for flag in event_extraction_flags(details, host, self.today)}, expected)

    def test_calendar_boundaries_and_reversed_dates(self):
        details = {"organizer_company": "Alpine Society", "start_date": "2029-08-18", "end_date": "2029-09-01"}
        self.assertEqual(event_extraction_flags(details, "alpine-society.example", self.today), [])
        flags = event_extraction_flags(dict(details, end_date="2029-08-17"), "alpine-society.example", self.today)
        self.assertEqual([flag["rule"] for flag in flags], ["event_duration"])
