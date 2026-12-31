import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from workflow_store import DEMO_PASSWORD


class AssignmentUiAcceptanceTest(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.root = root
        self.folder = root / "instance" / f"r211-ui-test-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.database = self.folder / "test.sqlite3"
        self.app = create_app(self.database, demo=True)
        self.app.config.update(
            TESTING=True,
            CRM_CLOCK=lambda: datetime(2026, 12, 3, 8, tzinfo=timezone.utc),
        )
        with closing(connect(self.database)) as connection, connection:
            from growth_store import SqlGrowthStore
            growth = SqlGrowthStore(connection)
            rules = growth.rules()
            rules["scoring_enabled"] = True
            growth.save_rules(rules)
            self.qualified = connection.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('r211-ui-qualified', 'Qualified UI Account', 'qualified-ui.example', 'Association')
            """).lastrowid
            connection.execute(
                "INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')",
                (self.qualified,),
            )
            self.discovered = connection.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('r211-ui-discovered', 'Discovered UI Account', 'discovered-ui.example', 'Association')
            """).lastrowid
        self.manager = self.sign_in("manager@example.test")

    def sign_in(self, email):
        client = self.app.test_client()
        login = client.get("/login")
        token = re.search(
            r'name="csrf_token" value="([^"]+)"', login.get_data(as_text=True),
        )[1]
        response = client.post("/login", data={
            "email": email,
            "password": DEMO_PASSWORD,
            "csrf_token": token,
        })
        self.assertEqual((response.status_code, response.location), (303, "/assignment"))
        return client

    def test_default_pool_precedes_workload_and_exposes_accessible_controls(self):
        response = self.manager.get("/assignment")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)

        self.assertLess(page.index("assignment-pool"), page.index("assignment-workload"))
        self.assertRegex(
            page,
            r'<option value="qualified_unassigned" selected>Qualified and unassigned</option>',
        )
        self.assertIn('<h2 id="assignments-heading">Qualified account pool</h2>', page)
        self.assertIn("Qualified UI Account", page)
        self.assertNotIn("Discovered UI Account", page)

        self.assertRegex(
            page,
            r'<section class="source-panel assignment-pool" aria-labelledby="assignments-heading">',
        )
        self.assertRegex(
            page,
            r'<select name="company" aria-controls="assignment-results">',
        )
        self.assertRegex(page, r'data-assignment-count role="status"')
        self.assertRegex(
            page,
            rf'value="{self.qualified}:0"[^>]*aria-label="Select Qualified UI Account"',
        )
        self.assertRegex(
            page,
            r'<section class="source-panel assignment-workload" aria-labelledby="workload-heading"(?:\s+data-assignment-workload)?>',
        )

    def test_scoring_off_defaults_to_unassigned_and_shows_discovered(self):
        with closing(connect(self.database)) as connection, connection:
            from growth_store import SqlGrowthStore
            growth = SqlGrowthStore(connection)
            rules = growth.rules()
            rules["scoring_enabled"] = False
            growth.save_rules(rules)
        response = self.manager.get("/assignment")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertRegex(page, r'<option value="unassigned" selected>Unassigned</option>')
        self.assertIn("Qualified UI Account", page)
        self.assertIn("Discovered UI Account", page)

    def test_all_accounts_mode_is_clearly_an_owner_review(self):
        response = self.manager.get("/assignment?filter=all")
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertRegex(page, r'<option value="all" selected>All accounts</option>')
        self.assertIn('<h2 id="assignments-heading">Account owner review</h2>', page)
        self.assertIn("Qualified UI Account", page)
        self.assertIn("Discovered UI Account", page)

    def test_layout_contract_stacks_safely_and_keeps_desktop_columns(self):
        css = (self.root / "static" / "workflow.css").read_text(encoding="utf-8")
        self.assertRegex(
            css,
            r"\.assignment-layout\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)",
        )
        self.assertRegex(
            css,
            r"@media\s*\(min-width:\s*76rem\)\s*\{[\s\S]*?"
            r"\.assignment-layout:has\(\.assignment-workload\)\s*\{[^}]*"
            r"grid-template-columns:\s*minmax\(0,\s*1fr\)\s+minmax\(14rem,\s*20%\)",
        )
        self.assertRegex(css, r"\.assignment-workload\s*\{\s*grid-area:\s*1\s*/\s*2;")
        self.assertRegex(css, r"\.assignment-pool\s*\{\s*grid-area:\s*1\s*/\s*1;")


if __name__ == "__main__":
    unittest.main()
