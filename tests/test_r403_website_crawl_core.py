import unittest
from datetime import datetime, timedelta, timezone

from crm_core.website_crawl import (
    CrawlPage,
    DEFAULT_CRAWL_CONFIG,
    extract_website_evidence,
    is_crawl_fresh,
    select_candidate_subpages,
)


TODAY = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _page(url, html, *, final_url=""):
    return CrawlPage(url=url, html=html, final_url=final_url)


class WebsiteCrawlCoreTests(unittest.TestCase):
    def test_representative_24_saved_association_html_fixtures(self):
        fixtures = [
            (
                "01_cvent_annual_meeting",
                "https://medassoc.org",
                [_page("https://medassoc.org/annual-meeting", """
                    <html><head><title>2027 Annual Meeting | MedAssoc</title></head>
                    <body><main>
                      <h1>2027 Annual Meeting &amp; Expo</h1>
                      <p>Join us March 3-5, 2027</p>
                      <p>Location: Chicago, IL</p>
                      <p>Serving over 25,000 members nationwide.</p>
                      <a href="https://web.cvent.com/event/med-2027">Register Now</a>
                      <a href="/exhibitors">Exhibitor Prospectus</a>
                    </main></body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Annual Meeting & Expo",
                    "next_event_date": "2027-03-03",
                    "event_location": "Chicago, IL",
                    "platform": "cvent",
                    "platform_detail": None,
                    "platform_confidence": "high",
                    "members": 25000,
                    "member_precision": "lower_bound",
                    "exhibitor_sponsor": "yes",
                    "has_event": True,
                },
            ),
            (
                "02_day_first_swoogo_professionals",
                "https://engsociety.org",
                [_page("https://engsociety.org/convention", """
                    <html><body>
                      <h1>National Engineering Convention 2027</h1>
                      <p>Dates: 3-5 March 2027</p>
                      <p>Venue: Hilton Austin, Austin, TX</p>
                      <p>Representing 4,000+ professionals across North America.</p>
                      <a href="https://events.swoogo.com/eng2027">Online Registration</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "National Engineering Convention 2027",
                    "next_event_date": "2027-03-03",
                    "event_location": "Hilton Austin, Austin, TX",
                    "platform": "other_detected",
                    "platform_detail": "Swoogo",
                    "platform_confidence": "high",
                    "members": 4000,
                    "member_precision": "lower_bound",
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "03_iso_whova_iframe_exact_membership",
                "https://dentalgroup.org",
                [_page("https://dentalgroup.org/symposium", """
                    <html><body>
                      <h2>Pacific Dental Symposium 2027</h2>
                      <p>2027-04-12 to 2027-04-14 | San Diego, CA</p>
                      <p>Our organization maintains a membership of 12,000.</p>
                      <iframe title="Event App" src="https://whova.com/portal/webapp/dental27"></iframe>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Pacific Dental Symposium 2027",
                    "next_event_date": "2027-04-12",
                    "event_location": "San Diego, CA",
                    "platform": "other_detected",
                    "platform_detail": "Whova",
                    "platform_confidence": "high",
                    "members": 12000,
                    "member_precision": "exact",
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "04_cross_month_range_eventbrite",
                "https://techforum.org",
                [_page("https://techforum.org/expo", """
                    <html><body>
                      <h1>2027 Applied Tech Expo</h1>
                      <p>March 30 - April 2, 2027 · Orlando, FL</p>
                      <a href="https://www.eventbrite.com/e/tech-expo-2027">Get Tickets</a>
                      <a href="/sponsor">Sponsorship Opportunities</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Applied Tech Expo",
                    "next_event_date": "2027-03-30",
                    "event_location": "Orlando, FL",
                    "platform": "other_detected",
                    "platform_detail": "Eventbrite",
                    "platform_confidence": "high",
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": "yes",
                    "has_event": True,
                },
            ),
            (
                "05_past_vs_upcoming_events",
                "https://financeassoc.org",
                [_page("https://financeassoc.org/conferences", """
                    <html><body>
                      <h1>Finance Leaders Summit 2027</h1>
                      <p>Previous Summit: March 10-12, 2026 in Boston, MA</p>
                      <p>Upcoming 2027 Annual Summit: Oct 18-20, 2027 in Seattle, WA</p>
                      <p>Winter Forum: November 5, 2027 in Miami, FL</p>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Finance Leaders Summit 2027",
                    "next_event_date": "2027-10-18",
                    "event_location": "Seattle, WA",
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "06_webinar_earlier_than_conference",
                "https://logistics.org",
                [_page("https://logistics.org/events", """
                    <html><body>
                      <div><h3>Monthly Member Webinar</h3><p>January 15, 2027</p></div>
                      <div><h2>2027 Annual Conference &amp; Expo</h2>
                           <p>May 10-12, 2027 · Denver, CO</p></div>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Annual Conference & Expo",
                    "next_event_date": "2027-05-10",
                    "event_location": "Denver, CO",
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "07_hq_footer_not_used_as_venue",
                "https://builderassoc.org",
                [_page("https://builderassoc.org/annual-meeting", """
                    <html><body>
                      <main>
                        <h1>2027 Builders Annual Meeting</h1>
                        <p>Save the date: 2027-06-08</p>
                      </main>
                      <footer>Headquarters: 1200 K St NW, Washington, DC 20005</footer>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Builders Annual Meeting",
                    "next_event_date": "2027-06-08",
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "08_hq_body_phrase_ignored",
                "https://civicgroup.org",
                [_page("https://civicgroup.org/summit", """
                    <html><body>
                      <h1>2027 Civic Leadership Summit</h1>
                      <p>Join us July 9, 2027.</p>
                      <p>Our headquarters in Alexandria, VA coordinates regional policy.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Civic Leadership Summit",
                    "next_event_date": "2027-07-09",
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "09_empty_homepage_stays_unknown",
                "https://quietclub.org",
                [_page("https://quietclub.org", """
                    <html><head><title>Quiet Association</title></head>
                    <body><main><h1>Welcome to Quiet Association</h1>
                    <p>Advancing standards through publications and advocacy.</p></main></body></html>
                """)],
                {
                    "runs_conference": None,
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "10_explicit_negative_conference",
                "https://archivedassoc.org",
                [_page("https://archivedassoc.org", """
                    <html><body>
                      <h1>Member Resources</h1>
                      <p>Note: This association no longer holds an annual conference.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": "no",
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "11_press_conference_not_false_positive",
                "https://policywatch.org",
                [_page("https://policywatch.org", """
                    <html><body>
                      <h2>Weekly Press Conference</h2>
                      <p>Members may reserve conference rooms and join the teleconference line.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": None,
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "12_unknown_external_registration_domain",
                "https://agriassoc.org",
                [_page("https://agriassoc.org/congress", """
                    <html><body>
                      <h1>2027 World Agriculture Congress</h1>
                      <a href="https://reg.customportal.io/congress27">Register Here</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 World Agriculture Congress",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": "other_detected",
                    "platform_detail": "reg.customportal.io",
                    "platform_confidence": "low",
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "13_weak_keyword_platform_medium",
                "https://nurseassoc.org",
                [_page("https://nurseassoc.org/forum", """
                    <html><body>
                      <h1>2027 Clinical Nursing Forum</h1>
                      <p>Registration portal powered by Bizzabo opening soon.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Clinical Nursing Forum",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": "other_detected",
                    "platform_detail": "Bizzabo",
                    "platform_confidence": "medium",
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "14_link_domain_beats_text_keyword",
                "https://retailgroup.org",
                [_page("https://retailgroup.org/expo", """
                    <html><body>
                      <h1>2027 Retail Expo</h1>
                      <p>Formerly listed on Eventbrite.</p>
                      <a href="https://show.mapyourshow.com/8_0/expo.cfm">Exhibitor Registration</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Retail Expo",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": "other_detected",
                    "platform_detail": "MapYourShow",
                    "platform_confidence": "high",
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": "yes",
                    "has_event": True,
                },
            ),
            (
                "15_social_links_not_other_platform",
                "https://artsleague.org",
                [_page("https://artsleague.org", """
                    <html><body>
                      <a href="https://facebook.com/artsleague">Register for newsletter updates</a>
                      <a href="https://linkedin.com/company/arts">RSVP on LinkedIn</a>
                      <a href="https://zoom.us/j/12345">Tickets / Webinar Access</a>
                    </body></html>
                """)],
                {
                    "runs_conference": None,
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "16_member_largest_and_false_positive_guards",
                "https://chemassoc.org",
                [_page("https://chemassoc.org", """
                    <html><body>
                      <p>Governed by 12 board members and 8 committee members.</p>
                      <p>Our 2026 member directory costs $500.</p>
                      <p>Last year attracted 3,000 attendees and 500 speakers; join 2,500 professionals at conference.</p>
                      <p>Serving 2,200 member companies and over 18,500 members globally.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": None,
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": 18500,
                    "member_precision": "lower_bound",
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "17_member_approximate_practitioners",
                "https://therapyassoc.org",
                [_page("https://therapyassoc.org/about", """
                    <html><body>
                      <p>We connect approximately 6,400 practitioners across the region.</p>
                    </body></html>
                """)],
                {
                    "runs_conference": None,
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": 6400,
                    "member_precision": "approximate",
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "18_generic_heading_no_event_created",
                "https://localchamber.org",
                [_page("https://localchamber.org", """
                    <html><body>
                      <nav><a href="/conference">Annual Conference</a></nav>
                      <h1>Annual Conference</h1>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": None,
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "19_unparseable_date_keeps_runs_conference",
                "https://maritimeassoc.org",
                [_page("https://maritimeassoc.org/forum", """
                    <html><body>
                      <h1>Maritime Safety Forum 2027</h1>
                      <p>Coming Fall 2027 — Dates TBD | Venue: TBD</p>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Maritime Safety Forum 2027",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": False,
                },
            ),
            (
                "20_exhibitor_pdf_and_booth_link",
                "https://autoassoc.org",
                [_page("https://autoassoc.org/annual-expo", """
                    <html><body>
                      <h1>Auto Aftermarket Annual Expo 2027</h1>
                      <a href="/files/prospectus-2027.pdf">Download Exhibitor Prospectus (Reserve a Booth)</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Auto Aftermarket Annual Expo 2027",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": "yes",
                    "has_event": False,
                },
            ),
            (
                "21_malformed_html_and_script_style_noise_ignored",
                "https://brokenhtml.org",
                [_page("https://brokenhtml.org", """
                    <html><script>var f = 'cvent.com'; var m = '99,000 members';</script>
                    <style>.annual-expo { content: "March 1, 2027"; }</style>
                    <body><h1>Midwest Forestry Convention 2027
                    <p>Date: June 14-16, 2027<div>Minneapolis, MN</p>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Midwest Forestry Convention 2027",
                    "next_event_date": "2027-06-14",
                    "event_location": "Minneapolis, MN",
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "22_multipage_homepage_plus_subpage",
                "https://waterworks.org",
                [
                    _page("https://waterworks.org", """
                        <html><head><title>WaterWorks Association</title></head>
                        <body><nav><a href="/annual-conference">Annual Conference</a></nav>
                        <p>Membership exceeds 9,200.</p></body></html>
                    """),
                    _page("https://waterworks.org/annual-conference", """
                        <html><body>
                          <h1>ACE27 Annual Conference</h1>
                          <p>June 20-23, 2027 · Salt Lake City, UT</p>
                          <a href="https://waterworks.eventsair.com/ace27/register">Register</a>
                        </body></html>
                    """),
                ],
                {
                    "runs_conference": "yes",
                    "event_name": "ACE27 Annual Conference",
                    "next_event_date": "2027-06-20",
                    "event_location": "Salt Lake City, UT",
                    "platform": "other_detected",
                    "platform_detail": "EventsAir",
                    "platform_confidence": "high",
                    "members": 9200,
                    "member_precision": "lower_bound",
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "23_conflicting_platforms_flagged_ambiguous",
                "https://multiplatform.org",
                [_page("https://multiplatform.org/summit", """
                    <html><body>
                      <h1>2027 Multi-Platform Summit</h1>
                      <a href="https://www.eventbrite.com/e/1">Ticket A</a>
                      <a href="https://events.swoogo.com/b">Register B</a>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "2027 Multi-Platform Summit",
                    "next_event_date": None,
                    "event_location": None,
                    "platform": "other_detected",
                    "platform_detail": "Eventbrite, Swoogo",
                    "platform_confidence": "high",
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
            (
                "24_published_copyright_dates_ignored",
                "https://energyinst.org",
                [_page("https://energyinst.org/expo", """
                    <html><body>
                      <p>Published: 2027-01-10</p>
                      <h1>Clean Energy Annual Expo 2027</h1>
                      <p>November 2-4, 2027 | Where: Hyatt Regency Dallas, Dallas, TX</p>
                      <footer>Copyright: January 1, 2027</footer>
                    </body></html>
                """)],
                {
                    "runs_conference": "yes",
                    "event_name": "Clean Energy Annual Expo 2027",
                    "next_event_date": "2027-11-02",
                    "event_location": "Hyatt Regency Dallas, Dallas, TX",
                    "platform": None,
                    "platform_detail": None,
                    "platform_confidence": None,
                    "members": None,
                    "member_precision": None,
                    "exhibitor_sponsor": None,
                    "has_event": True,
                },
            ),
        ]

        self.assertGreaterEqual(len(fixtures), 20)
        for name, website_url, pages, expected in fixtures:
            with self.subTest(fixture=name):
                result = extract_website_evidence(pages, website_url=website_url, observed_at=TODAY)
                summary = result["summary"]
                actual = {
                    "runs_conference": summary["runs_conference"],
                    "event_name": summary["event_name"],
                    "next_event_date": summary["next_event_date"],
                    "event_location": summary["event_location"],
                    "platform": summary["platform"],
                    "platform_detail": summary["platform_detail"],
                    "platform_confidence": summary["platform_confidence"],
                    "members": summary["members"],
                    "member_precision": summary["member_precision"],
                    "exhibitor_sponsor": summary["exhibitor_sponsor"],
                    "has_event": result["event"] is not None,
                }
                self.assertEqual(actual, expected)
                for sig in result["signals"]:
                    self.assertEqual(sig["observed_at"], "2026-12-17")
                    self.assertEqual(sig["source"], "website_crawl")
                    self.assertIn(sig["confidence"], {"high", "medium", "low"})
                    self.assertTrue(sig["evidence_url"].startswith("https://"))

    def test_all_documented_registration_platform_domains_recognized(self):
        cases = (
            ("https://web.cvent.com/event/1", "cvent", None),
            ("https://portal.cventevents.com/e/1", "cvent", None),
            ("https://go.swoogo.com/e", "other_detected", "Swoogo"),
            ("https://www.eventbrite.com/e/1", "other_detected", "Eventbrite"),
            ("https://s23.a2zinc.net/clients/show", "other_detected", "A2Z"),
            ("https://abc.mapyourshow.com/show", "other_detected", "MapYourShow"),
            ("https://reg.momentus.com/event", "other_detected", "Momentus"),
            ("https://assoc.eventsair.com/conf", "other_detected", "EventsAir"),
            ("https://events.bizzabo.com/123", "other_detected", "Bizzabo"),
            ("https://events.ringcentral.com/events/1", "other_detected", "Hopin"),
            ("https://whova.com/portal/reg", "other_detected", "Whova"),
            ("https://www.accelevents.com/e/demo", "other_detected", "Accelevents"),
            ("https://abc.memberclicks.net/event", "other_detected", "MemberClicks"),
            ("https://portal.yourmembership.com/event", "other_detected", "YourMembership"),
            ("https://go.personifycloud.com/reg", "other_detected", "Personify"),
            ("https://org.fonteva.com/event", "other_detected", "Fonteva"),
            ("https://assoc.impexium.com/reg", "other_detected", "Impexium"),
            ("https://portal.nimbleams.com/events", "other_detected", "Nimble AMS"),
            ("https://s1.goeshow.com/annual", "other_detected", "eShow"),
            ("https://www.eventscribe.com/2027", "other_detected", "Eventscribe"),
        )
        for url, expected_kind, expected_detail in cases:
            with self.subTest(url=url):
                html = f"<html><body><h1>2027 Annual Conference</h1><a href='{url}'>Register</a></body></html>"
                result = extract_website_evidence([_page("https://assoc.org/conf", html)],
                                                  website_url="https://assoc.org", observed_at=TODAY)
                self.assertEqual(result["summary"]["platform"], expected_kind)
                self.assertEqual(result["summary"]["platform_detail"], expected_detail)
                self.assertEqual(result["summary"]["platform_confidence"], "high")

    def test_subpage_selection_scoping_ranking_and_max_five_cap(self):
        homepage = """
        <html><body>
          <nav>
            <a href="/conference-2027">Conference 2027</a>
            <a href="/annual-meeting">Annual Meeting</a>
            <a href="/register">Registration</a>
            <a href="/events">Events</a>
            <a href="/summit">Fall Summit</a>
          </nav>
          <a href="/expo">Expo</a>
          <a href="/symposium">Symposium</a>
          <a href="/export-data">Export Data</a>
          <a href="/docs/prospectus.pdf">Exhibitor Prospectus PDF</a>
          <a href="https://otherdomain.com/annual-conference">External Conference</a>
          <a href="https://sub.assoc.org/convention">Same Root Subdomain Convention</a>
          <a href="/about">About Us</a>
          <a href="mailto:info@assoc.org">Email</a>
        </body></html>
        """
        selected = select_candidate_subpages(homepage, "https://www.assoc.org/")
        self.assertEqual(len(selected), 5)
        self.assertEqual(len(set(selected)), 5)
        joined = "\n".join(selected)
        self.assertNotIn("otherdomain.com", joined)
        self.assertNotIn("export-data", joined)
        self.assertNotIn(".pdf", joined)
        self.assertNotIn("/about", joined)
        self.assertIn("https://www.assoc.org/conference-2027", selected)
        self.assertIn("https://www.assoc.org/annual-meeting", selected)
        self.assertIn("https://www.assoc.org/register", selected)

    def test_freshness_window_90_day_boundary_and_force_override(self):
        self.assertFalse(is_crawl_fresh(None, TODAY))
        self.assertFalse(is_crawl_fresh("", TODAY))
        self.assertTrue(is_crawl_fresh(TODAY - timedelta(days=89, hours=23), TODAY))
        self.assertFalse(is_crawl_fresh(TODAY - timedelta(days=90), TODAY))
        self.assertFalse(is_crawl_fresh(TODAY - timedelta(days=91), TODAY))
        self.assertFalse(is_crawl_fresh(TODAY - timedelta(days=1), TODAY, force=True))
        self.assertEqual(DEFAULT_CRAWL_CONFIG["freshness_days"], 90)
        self.assertEqual(DEFAULT_CRAWL_CONFIG["max_subpages"], 5)


if __name__ == "__main__":
    unittest.main()
