"""Optional integration test against a real PostgreSQL. Skipped unless CG_TEST_POSTGRES_URL is set.

    docker compose up -d db      (or any disposable PostgreSQL; create a database whose name ends in _test)
    $env:CG_TEST_POSTGRES_URL="postgresql://cg_admin:cg_admin_dev@localhost:5434/changeguard_test"   (PowerShell)
    python -m pytest tests/test_postgres.py -q

It DROPS the public schema of that database, so it refuses any database whose name does not end in "_test".
Never point it at a development database."""

import json
import os
import threading
import unittest

from tests.helpers import ADMIN, ANALYST, REVIEWER, VIEWER, submit

URL = os.environ.get("CG_TEST_POSTGRES_URL")


def require_disposable_database(url: str) -> None:
    """Fail closed: these tests DROP SCHEMA public, so only databases named *_test are allowed."""
    from urllib.parse import urlsplit

    name = urlsplit(url).path.lstrip("/")
    if not name.endswith("_test"):
        raise RuntimeError(
            f"CG_TEST_POSTGRES_URL points at database {name!r}. These tests DROP its public schema, so the "
            "database name must end in '_test' (for example 'changeguard_test'). Refusing to run."
        )


if URL:
    require_disposable_database(URL)


class DisposableDatabaseGuardTests(unittest.TestCase):
    """Runs without PostgreSQL: the safety guard itself must not depend on a live database."""

    def test_only_databases_named_test_are_accepted(self):
        for url in (
            "postgresql://u:p@localhost:5434/changeguard",
            "postgresql://u:p@localhost:5432/changeguard_dev",
            "postgresql://u:p@localhost:5432/postgres",
            "postgresql://u:p@localhost:5432/",
            "postgresql://u:p@localhost:5432/test_changeguard",
        ):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                require_disposable_database(url)
        for url in (
            "postgresql://u:p@localhost:5434/changeguard_test",
            "postgresql://u:p@localhost:5434/changeguard_test?sslmode=disable",
        ):
            with self.subTest(url=url):
                require_disposable_database(url)


@unittest.skipUnless(URL, "CG_TEST_POSTGRES_URL not set")
class PostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from changeguard.config import Settings
        from changeguard.db import Database
        from changeguard.seed import setup_database
        from changeguard.service import ChangeGuardService

        cls.db = Database(URL)
        cls.db.drop_all()
        setup_database(cls.db)
        cls.db.apply_postgres_roles(
            {"reader": "cg_reader_dev", "recorder": "cg_recorder_dev", "sandbox": "cg_sandbox_dev"}
        )
        base = URL.split("@", 1)[1]
        cls.db = Database(
            URL,
            f"postgresql://cg_reader:cg_reader_dev@{base}",
            f"postgresql://cg_recorder:cg_recorder_dev@{base}",
            f"postgresql://cg_sandbox:cg_sandbox_dev@{base}",
        )
        s = Settings()
        s.retry_backoff_seconds = 0.0
        cls.svc = ChangeGuardService(cls.db, s)

    def test_end_to_end_with_least_privilege_roles(self):
        ch = submit(self.svc)
        res = self.svc.investigate(ANALYST, ch["change_id"], "baseline")
        self.assertEqual(res.report["recommended_component_id"], "CMP-109")
        self.assertEqual(res.report["key_figures"]["shortage_units"], 2200)
        act = self.svc.approvals.list_actions(ch["change_id"])[0]
        self.svc.decide(REVIEWER, act["action_id"], "approved", act["payload_hash"])
        self.assertEqual(self.svc.execute(REVIEWER, act["action_id"])["status"], "verified")

    def test_roles_are_really_restricted(self):
        import psycopg

        with self.db.connect("reader") as c, self.assertRaises(psycopg.Error):
            c.execute("UPDATE inventory SET reserved = 0")
        with self.db.connect("recorder") as c, self.assertRaises(psycopg.Error):
            c.execute("UPDATE inventory SET reserved = 0")
        with self.db.connect("admin") as c, self.assertRaises(psycopg.Error):
            c.execute("UPDATE audit_events SET actor = 'x'")


@unittest.skipUnless(URL, "CG_TEST_POSTGRES_URL not set")
class PostgresWorkflowTests(unittest.TestCase):
    """Privilege, append-only, approval, stale-state, idempotency and verification behaviour on real PostgreSQL.

    The SQLite suites cover the same rules with sqlite3 errors; these re-prove them against PostgreSQL grants,
    triggers and constraints. The database is rebuilt for every test."""

    def setUp(self):
        from changeguard.config import Settings
        from changeguard.db import Database
        from changeguard.seed import setup_database
        from changeguard.service import ChangeGuardService

        admin_db = Database(URL)
        admin_db.drop_all()
        setup_database(admin_db)
        admin_db.apply_postgres_roles(
            {"reader": "cg_reader_dev", "recorder": "cg_recorder_dev", "sandbox": "cg_sandbox_dev"}
        )
        base = URL.split("@", 1)[1]
        self.db = Database(
            URL,
            f"postgresql://cg_reader:cg_reader_dev@{base}",
            f"postgresql://cg_recorder:cg_recorder_dev@{base}",
            f"postgresql://cg_sandbox:cg_sandbox_dev@{base}",
        )
        s = Settings(test_hooks=True)
        s.retry_backoff_seconds = 0.0
        self.svc = ChangeGuardService(self.db, s)
        self.ch = submit(self.svc)
        self.svc.investigate(ANALYST, self.ch["change_id"], "baseline")
        self.act = self.svc.approvals.list_actions(self.ch["change_id"])[0]
        self.aid, self.h = self.act["action_id"], self.act["payload_hash"]

    # -- helpers
    def count(self, table):
        with self.db.connect("reader") as r:
            return r.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]

    def events(self):
        return [e["event_type"] for e in reversed(self.svc.audit_log(self.ch["change_id"]))]

    def denied(self, role, sql, params=()):
        import psycopg

        with self.db.connect(role) as c, self.assertRaises(psycopg.errors.InsufficientPrivilege):
            c.execute(sql, params)

    def draft_stock_hold(self, qty=250):
        from changeguard.tools import ToolContext, build_registry

        change = self.svc.get_change(self.ch["change_id"])
        with self.db.connect("reader") as r:
            ctx = ToolContext(r, self.svc.settings, change, approvals=self.svc.approvals)
            ok, data, _ = build_registry(self.svc.settings).call_with_retry(
                "draft_change_request",
                {
                    "action_type": "RESERVE_STOCK_HOLD",
                    "component_id": "CMP-104",
                    "site_id": "SITE-NORTH",
                    "hold_qty": qty,
                },
                ctx,
            )
        self.assertTrue(ok, data)
        return self.svc.approvals.get_action(data["action_id"])

    # -- least privilege (SQLSTATE 42501, not just "some error")
    def test_reader_has_no_write_or_ddl_privileges(self):
        self.denied("reader", "UPDATE inventory SET reserved = 0")
        self.denied("reader", "INSERT INTO sites VALUES ('X','Y')")
        self.denied("reader", "DELETE FROM bom_links")
        self.denied("reader", "DROP TABLE components")
        self.denied("reader", "CREATE TABLE evil(x int)")
        self.denied("reader", "TRUNCATE audit_events")

    def test_recorder_cannot_touch_business_data_or_rewrite_history(self):
        self.denied("recorder", "UPDATE inventory SET reserved = 5")
        self.denied("recorder", "INSERT INTO change_orders(co_id) VALUES ('x')")
        self.denied("recorder", "DELETE FROM bom_links")
        self.denied("recorder", "UPDATE audit_events SET actor = 'evil'")
        self.denied("recorder", "DELETE FROM audit_events")
        self.denied("recorder", "UPDATE approvals SET decision = 'approved'")
        self.denied("recorder", "UPDATE executed_actions SET outcome = 'applied'")
        self.denied("recorder", "TRUNCATE audit_events")

    def test_sandbox_writer_is_narrow(self):
        self.denied("sandbox_writer", "DELETE FROM inventory")
        self.denied("sandbox_writer", "UPDATE inventory SET on_hand = 9999")  # only `reserved` is grantable
        self.denied("sandbox_writer", "UPDATE components SET description = 'x'")
        self.denied(
            "sandbox_writer", "INSERT INTO approvals VALUES ('a','b','c','approved','r','reviewer',NULL,'t')"
        )
        self.denied("sandbox_writer", "UPDATE audit_events SET actor = 'evil'")
        self.denied("sandbox_writer", "DELETE FROM audit_events")
        self.denied("sandbox_writer", "DROP TABLE inventory")
        self.denied("sandbox_writer", "TRUNCATE audit_events")

    # -- append-only, even for the owner/admin role
    def test_audit_and_approvals_are_append_only_even_for_admin(self):
        import psycopg

        self.svc.decide(REVIEWER, self.aid, "rejected", self.h, "not now")
        before_audit, before_appr = self.count("audit_events"), self.count("approvals")
        self.assertGreater(before_audit, 0)
        self.assertEqual(before_appr, 1)
        for sql in (
            "UPDATE audit_events SET actor = 'evil'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
            "UPDATE approvals SET decision = 'approved'",
            "DELETE FROM approvals",
            "TRUNCATE approvals CASCADE",
            "TRUNCATE proposed_actions CASCADE",  # reaches approvals via FK; must still be blocked
            "TRUNCATE engineering_changes CASCADE",
        ):
            with self.subTest(sql=sql), self.db.connect("admin") as c, self.assertRaises(psycopg.Error):
                c.execute(sql)
        self.assertEqual(self.count("audit_events"), before_audit)
        self.assertEqual(self.count("approvals"), before_appr)

    # -- approval / execution
    def test_nothing_executes_without_approval_and_roles_enforced(self):
        from changeguard.errors import ApprovalError, PermissionDenied

        with self.assertRaises(ApprovalError) as cm:
            self.svc.execute(REVIEWER, self.aid)
        self.assertEqual(cm.exception.kind, "not_approved")
        for who in (VIEWER, ANALYST):
            with self.assertRaises(PermissionDenied):
                self.svc.decide(who, self.aid, "approved", self.h)
        self.assertIn("permission_denied", self.events())
        self.assertEqual(self.count("change_orders"), 0)

    def test_approval_binds_to_exact_payload_hash_and_tamper_is_blocked(self):
        from changeguard.errors import ApprovalError

        with self.assertRaises(ApprovalError) as cm:
            self.svc.decide(REVIEWER, self.aid, "approved", "0" * 64)
        self.assertEqual(cm.exception.kind, "hash_mismatch")
        self.svc.decide(REVIEWER, self.aid, "approved", self.h)
        tampered = dict(self.act["payload"], replacement_component_id="CMP-106")
        with self.db.connect("admin") as c:
            c.execute(
                "UPDATE proposed_actions SET payload_json = ? WHERE action_id = ?",
                (json.dumps(tampered, sort_keys=True), self.aid),
            )
        with self.assertRaises(ApprovalError) as cm:
            self.svc.execute(REVIEWER, self.aid)
        self.assertEqual(cm.exception.kind, "payload_changed")
        self.assertEqual(self.count("change_orders"), 0)
        self.assertIn("execution_blocked_payload_changed", self.events())

    def test_happy_path_is_idempotent_and_verified(self):
        self.svc.decide(REVIEWER, self.aid, "approved", self.h, "looks right")
        done = self.svc.execute(REVIEWER, self.aid)
        self.assertEqual(done["status"], "verified")
        self.assertEqual(done["execution"]["verification_status"], "passed")
        replay = self.svc.execute(REVIEWER, self.aid)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(self.count("change_orders"), 1)
        self.assertEqual(self.count("executed_actions"), 1)
        with self.db.connect("reader") as r:
            co = r.query_one("SELECT * FROM change_orders")
        self.assertEqual(co["status"], "draft")
        self.assertEqual(co["replacement_component_id"], "CMP-109")
        for ev in ("approval_approved", "action_executed", "verification_passed"):
            self.assertEqual(self.events().count(ev), 1, ev)

    def test_second_execution_row_is_impossible_at_db_level(self):
        import psycopg

        self.svc.decide(REVIEWER, self.aid, "approved", self.h)
        self.svc.execute(REVIEWER, self.aid)
        with self.db.connect("admin") as c, self.assertRaises(psycopg.errors.UniqueViolation):
            c.execute(
                "INSERT INTO executed_actions VALUES ('EXE-X', ?, 'APR-X', 'h', '{}', '{}', 'applied', NULL, 't', 'pending', NULL)",
                (self.aid,),
            )

    def test_stale_state_blocks_change_order(self):
        from changeguard.errors import ApprovalError

        self.svc.decide(REVIEWER, self.aid, "approved", self.h)
        with self.db.connect("admin") as c:  # world changes after approval: suppliers go inactive
            c.execute("UPDATE suppliers SET status = 'inactive' WHERE supplier_id IN ('S-001','S-002')")
        with self.assertRaises(ApprovalError) as cm:
            self.svc.execute(REVIEWER, self.aid)
        self.assertEqual(cm.exception.kind, "stale_state")
        self.assertEqual(self.count("change_orders"), 0)
        act = self.svc.approvals.get_action(self.aid)
        self.assertEqual(act["status"], "failed")
        self.assertEqual(act["execution"]["outcome"], "failed")

    def test_stock_hold_before_after(self):
        act = self.draft_stock_hold(250)
        self.svc.decide(REVIEWER, act["action_id"], "approved", act["payload_hash"])
        done = self.svc.execute(ADMIN, act["action_id"])
        self.assertEqual(done["status"], "verified")
        self.assertEqual(json.loads(done["execution"]["before_json"]), {"reserved": 100})
        self.assertEqual(json.loads(done["execution"]["after_json"]), {"reserved": 350})

    def test_stale_stock_blocks_hold_without_writing(self):
        from changeguard.errors import ApprovalError

        act = self.draft_stock_hold(250)
        self.svc.decide(REVIEWER, act["action_id"], "approved", act["payload_hash"])
        with self.db.connect("admin") as c:  # stock is consumed after approval, before execution
            c.execute("UPDATE inventory SET reserved = on_hand WHERE component_id='CMP-104'")
            expected = c.query_one(
                "SELECT reserved FROM inventory WHERE component_id='CMP-104' AND site_id='SITE-NORTH'"
            )["reserved"]
        with self.assertRaises(ApprovalError) as cm:
            self.svc.execute(ADMIN, act["action_id"])
        self.assertEqual(cm.exception.kind, "stale_state")
        with self.db.connect("reader") as r:
            after = r.query_one(
                "SELECT reserved FROM inventory WHERE component_id='CMP-104' AND site_id='SITE-NORTH'"
            )["reserved"]
        self.assertEqual(after, expected)
        self.assertEqual(self.count("executed_actions"), 1)  # the failure is recorded, not hidden
        self.assertEqual(self.svc.approvals.get_action(act["action_id"])["status"], "failed")

    def test_verification_failure_is_reported_not_hidden(self):
        self.svc.decide(REVIEWER, self.aid, "approved", self.h)
        self.svc.approvals.force_verification_failure = True
        done = self.svc.execute(REVIEWER, self.aid)
        self.assertEqual(done["status"], "verification_failed")
        self.assertEqual(done["execution"]["verification_status"], "failed")
        self.assertIn("verification_failed", self.events())

    def test_concurrent_execution_applies_at_most_once(self):
        """Two reviewers click Execute at the same instant: exactly one effect, never two."""
        act = self.draft_stock_hold(250)
        self.svc.decide(REVIEWER, act["action_id"], "approved", act["payload_hash"])
        barrier = threading.Barrier(2)
        results: list = []

        def go():
            barrier.wait()
            try:
                results.append(("ok", self.svc.execute(REVIEWER, act["action_id"])))
            except Exception as e:  # noqa: BLE001
                results.append(("err", e))

        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.count("executed_actions"), 1)
        with self.db.connect("reader") as r:
            reserved = r.query_one(
                "SELECT reserved FROM inventory WHERE component_id='CMP-104' AND site_id='SITE-NORTH'"
            )["reserved"]
        self.assertEqual(reserved, 350, "hold must be applied exactly once")
        self.assertEqual(
            [k for k, _ in results], ["ok", "ok"], results
        )  # loser gets a replay, not a raw DB error
        self.assertEqual(sum(1 for k, v in results if v.get("idempotent_replay")), 1)


if __name__ == "__main__":
    unittest.main()
