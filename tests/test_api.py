"""HTTP-level authorization and approval-gate tests for the FastAPI service.

The service-level suites prove the approval rules; these prove that a client cannot get around them by calling the
API directly (no UI, no agent): authentication, role gates, the approval gate on /execute, exact payload-hash
binding, stale-state rejection, replay, audit consistency, rate limiting and secret hygiene.

ISOLATION. `changeguard.api.main` builds its Settings and Database at import time. To make it impossible for this
file to touch a developer's real database or .env, the module is imported here only after the process environment
is scrubbed of every CG_*/GEMINI_*/OPENAI_* variable and re-pointed at a temporary SQLite file and a non-existent
env file. `setUpModule` then asserts that the live service really is on that temporary database before any test
runs, and `tearDownModule` removes the module and restores the environment."""

import importlib
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HAVE_API = bool(importlib.util.find_spec("fastapi")) and bool(importlib.util.find_spec("httpx"))

TOKENS = {
    "analyst": "tok-analyst-AAAA1111",
    "reviewer": "tok-reviewer-BBBB2222",
    "viewer": "tok-viewer-CCCC3333",
    "admin": "tok-admin-DDDD4444",
}

_env_patch: Any = None
_tmpdir: Any = None
api: Any = None
client: Any = None
_client_cm: Any = None


def setUpModule():
    global _env_patch, _tmpdir, api, client, _client_cm
    if not HAVE_API:
        raise unittest.SkipTest("fastapi/httpx (the api extra) are not installed")
    _tmpdir = tempfile.TemporaryDirectory(prefix="cg_api_test_")
    base = Path(_tmpdir.name)
    scrubbed = {k: v for k, v in os.environ.items() if not k.startswith(("CG_", "GEMINI_", "OPENAI_"))}
    scrubbed.update(
        {
            "CG_ENV_FILE": str(base / "does-not-exist.env"),  # never read a developer's real .env
            "CG_DATABASE_URL": f"sqlite:///{(base / 'api_test.db').as_posix()}",
            "CG_DEMO_TOKENS": ",".join(f"{role}-user:{role}:{tok}" for role, tok in TOKENS.items()),
            "CG_LLM_PROVIDER": "mock",  # offline: no provider, no network, no key
        }
    )
    _env_patch = mock.patch.dict(os.environ, scrubbed, clear=True)
    _env_patch.start()
    sys.modules.pop("changeguard.api.main", None)
    api = importlib.import_module("changeguard.api.main")
    # Fail closed: refuse to run a single test unless we are provably on the temporary database.
    url = api.settings.database_url
    assert url.startswith("sqlite:///") and str(base.as_posix()) in url, f"API test is not isolated: {url!r}"
    assert api.settings.llm_provider == "mock", api.settings.llm_provider
    from fastapi.testclient import TestClient

    _client_cm = TestClient(api.app)
    client = _client_cm.__enter__()  # runs the lifespan: migrate + seed the temporary database


def tearDownModule():
    if _client_cm is not None:
        _client_cm.__exit__(None, None, None)
    sys.modules.pop("changeguard.api.main", None)
    if _env_patch is not None:
        _env_patch.stop()
    if _tmpdir is not None:
        _tmpdir.cleanup()


def hdr(role: str | None, **extra: str) -> dict[str, str]:
    h = dict(extra)
    if role:
        h["X-API-Token"] = TOKENS[role]
    return h


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        api.limiter.hits.clear()
        self.assertTrue(api.settings.database_url.startswith("sqlite:///"))  # belt and braces, per test
        self._n = getattr(ApiTestCase, "_n", 0) + 1
        ApiTestCase._n = self._n

    # -- helpers
    def new_change(self, role="analyst", component="CMP-104") -> str:
        r = client.post(
            "/changes",
            json={
                "component_id": component,
                "change_type": "discontinued",
                "description": "Supplier end-of-life notice received",
                "target_market": "EU",
            },
            headers=hdr(role, **{"Idempotency-Key": f"api-test-{self._n}-{id(self)}"}),
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["change_id"]

    def proposed_action(self) -> dict:
        cid = self.new_change()
        run = client.post(f"/changes/{cid}/runs", json={"runner": "agent"}, headers=hdr("analyst"))
        self.assertEqual(run.status_code, 200, run.text)
        acts = client.get(f"/changes/{cid}/actions", headers=hdr("viewer")).json()
        self.assertTrue(acts, "the offline mock agent should have drafted one proposal for CMP-104")
        self.assertEqual(acts[0]["status"], "proposed")
        return acts[0]

    def decide(self, act: dict, decision: str, role="reviewer", h: str | None = None):
        return client.post(
            f"/actions/{act['action_id']}/decision",
            json={"decision": decision, "payload_hash": h or act["payload_hash"], "reason": "api test"},
            headers=hdr(role),
        )

    def execute(self, act: dict, role="reviewer"):
        return client.post(f"/actions/{act['action_id']}/execute", headers=hdr(role))

    def _approvals_before(self, act: dict) -> int:
        with api.service.db.connect("reader") as r:
            return r.query_one(
                "SELECT COUNT(*) AS n FROM approvals WHERE action_id = ?", (act["action_id"],)
            )["n"]

    def _change_orders_for(self, change_id: str) -> int:
        with api.service.db.connect("reader") as r:
            return r.query_one("SELECT COUNT(*) AS n FROM change_orders WHERE change_id = ?", (change_id,))[
                "n"
            ]

    _change_orders_for_change = _change_orders_for

    def count(self, table: str) -> int:
        with api.service.db.connect("reader") as r:
            return r.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"]


class AuthenticationTests(ApiTestCase):
    def test_invalid_token_is_401_everywhere_and_never_echoed(self):
        bad = "tok-WRONG-ZZZZ9999"
        for method, path in (
            ("get", "/whoami"),
            ("get", "/changes"),
            ("get", "/audit"),
            ("post", "/actions/ACT-X/execute"),
            ("post", "/admin/reset"),
        ):
            with self.subTest(path=path):
                r = getattr(client, method)(path, headers={"X-API-Token": bad})
                self.assertEqual(r.status_code, 401)
                self.assertNotIn(bad, r.text)

    def test_missing_token_is_the_read_only_anonymous_role(self):
        self.assertEqual(client.get("/whoami").json()["role"], "viewer")
        self.assertEqual(client.get("/changes").status_code, 200)
        for role in TOKENS:
            self.assertEqual(client.get("/whoami", headers=hdr(role)).json()["role"], role)

    def test_health_and_whoami_never_expose_secrets(self):
        everything = client.get("/health").text + client.get("/whoami", headers=hdr("admin")).text
        for tok in TOKENS.values():
            self.assertNotIn(tok, everything)
        for key_name in ("api_key", "API_KEY", "password", "token"):
            self.assertNotIn(key_name, client.get("/health").text)


class RoleGateTests(ApiTestCase):
    def test_write_endpoints_require_the_right_role(self):
        body = {
            "component_id": "CMP-104",
            "change_type": "discontinued",
            "description": "Supplier end-of-life notice received",
        }
        for role in (None, "viewer"):
            r = client.post("/changes", json=body, headers=hdr(role, **{"Idempotency-Key": "k-denied"}))
            self.assertEqual(r.status_code, 403, role)
        cid = self.new_change()
        for role in (None, "viewer"):
            r = client.post(f"/changes/{cid}/runs", json={"runner": "baseline"}, headers=hdr(role))
            self.assertEqual(r.status_code, 403, role)

    def test_only_reviewer_and_admin_may_decide_or_execute_independent_of_action_state(self):
        act = self.proposed_action()
        for role in (None, "viewer", "analyst"):
            with self.subTest(role=role):
                self.assertEqual(self.decide(act, "approved", role).status_code, 403)
                self.assertEqual(self.execute(act, role).status_code, 403)
        # An existing action: the permission check wins over its state (and the denial is audited against it).
        # An unknown action id is 404 for everyone: the service loads the action first so a denial can be audited
        # against its change, and action existence is not secret (read-only callers can list actions anyway).
        self.assertEqual(self.execute({"action_id": "ACT-DOES-NOT-EXIST"}, "viewer").status_code, 404)
        self.assertEqual(client.get(f"/changes/{act['change_id']}/actions").json()[0]["status"], "proposed")
        self.assertEqual(self._approvals_before(act), 0)  # no denied caller left an approval behind

    def test_reset_is_admin_only_and_disabled_unless_explicitly_enabled(self):
        for role in (None, "viewer", "analyst", "reviewer"):
            self.assertEqual(client.post("/admin/reset", headers=hdr(role)).status_code, 403, role)
        self.assertEqual(
            client.post("/admin/reset", headers=hdr("admin")).status_code, 403
        )  # allow_reset is off
        self.assertGreater(self.count("components"), 0)  # nothing was dropped


class ApprovalGateTests(ApiTestCase):
    """The server-side gate against a proposed-but-unapproved action (the 'direct API execution bypass')."""

    def test_executing_an_unapproved_action_is_refused_and_changes_nothing(self):
        act = self.proposed_action()
        before = (self.count("change_orders"), self.count("executed_actions"))
        r = self.execute(act)  # even the right role cannot execute what nobody approved
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "not_approved")
        self.assertEqual((self.count("change_orders"), self.count("executed_actions")), before)
        self.assertEqual(client.get(f"/changes/{act['change_id']}/actions").json()[0]["status"], "proposed")

    def test_admin_role_does_not_bypass_the_approval_gate(self):
        act = self.proposed_action()
        r = self.execute(act, "admin")
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_approved"))

    def test_rejected_action_can_never_execute(self):
        act = self.proposed_action()
        self.assertEqual(self.decide(act, "rejected").status_code, 200)
        r = self.execute(act)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "not_approved"))
        self.assertEqual(self.decide(act, "approved").status_code, 409)  # a rejection cannot be flipped
        self.assertEqual(self.execute(act).status_code, 409)
        self.assertEqual(self._change_orders_for(act["change_id"]), 0)

    def test_approval_binds_to_the_exact_payload_hash(self):
        act = self.proposed_action()
        for wrong in (
            "0" * 64,
            act["payload_hash"][:-1] + ("0" if act["payload_hash"][-1] != "0" else "1"),
            "",
        ):
            with self.subTest(wrong=wrong[:8]):
                r = self.decide(act, "approved", h=wrong or " ")
                self.assertIn(r.status_code, (409, 422))
        self.assertEqual(self._approvals_before(act), 0)
        self.assertEqual(self.execute(act).json()["error"], "not_approved")

    def test_unknown_action_is_404_for_authorized_callers(self):
        for call in (
            lambda: client.post("/actions/ACT-NOPE/execute", headers=hdr("reviewer")),
            lambda: client.post(
                "/actions/ACT-NOPE/decision",
                json={"decision": "approved", "payload_hash": "x" * 64},
                headers=hdr("reviewer"),
            ),
        ):
            r = call()
            self.assertEqual((r.status_code, r.json()["error"]), (404, "not_found"))

    def test_malformed_requests_are_rejected_before_reaching_the_service(self):
        act = self.proposed_action()
        for body in ({}, {"decision": "approved"}, {"payload_hash": act["payload_hash"]}):
            r = client.post(f"/actions/{act['action_id']}/decision", json=body, headers=hdr("reviewer"))
            self.assertEqual(r.status_code, 422)
        r = client.post(
            f"/actions/{act['action_id']}/decision",
            json={"decision": "maybe", "payload_hash": act["payload_hash"]},
            headers=hdr("reviewer"),
        )
        self.assertIn(r.status_code, (409, 422))
        self.assertEqual(self._approvals_before(act), 0)


class ExecutionLifecycleTests(ApiTestCase):
    def approved_action(self) -> dict:
        act = self.proposed_action()
        r = self.decide(act, "approved")
        self.assertEqual(r.status_code, 200, r.text)
        return act

    def test_approve_execute_verify_replay_and_audit_chain(self):
        act = self.approved_action()
        done = self.execute(act)
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["status"], "verified")
        self.assertEqual(done.json()["execution"]["verification_status"], "passed")

        again = self.execute(act)  # replay: same result, no second effect
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()["idempotent_replay"])
        self.assertEqual(again.json()["execution"]["exec_id"], done.json()["execution"]["exec_id"])
        self.assertEqual(self._change_orders_for_change(act["change_id"]), 1)

        with api.service.db.connect("reader") as r:
            co = r.query_one("SELECT status FROM change_orders WHERE change_id = ?", (act["change_id"],))
        self.assertEqual(co["status"], "draft")  # never released automatically

        events = [
            e["event_type"]
            for e in reversed(client.get("/audit", params={"change_id": act["change_id"]}).json())
        ]
        for expected in ("approval_approved", "action_executed", "verification_passed"):
            self.assertEqual(events.count(expected), 1, (expected, events))
        self.assertLess(events.index("approval_approved"), events.index("action_executed"))
        self.assertLess(events.index("action_executed"), events.index("verification_passed"))
        with api.service.db.connect("reader") as r:  # audit rows agree with the state tables
            self.assertEqual(
                r.query_one(
                    "SELECT COUNT(*) AS n FROM executed_actions WHERE action_id = ?", (act["action_id"],)
                )["n"],
                1,
            )

    def test_stale_state_after_approval_blocks_execution_over_http(self):
        act = self.approved_action()
        with api.service.db.connect("admin") as c:  # the world changes between approval and execution
            c.execute("UPDATE suppliers SET status = 'inactive'")
        r = self.execute(act)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "stale_state"))
        self.assertEqual(self._change_orders_for_change(act["change_id"]), 0)
        status = client.get(f"/changes/{act['change_id']}/actions").json()[0]["status"]
        self.assertEqual(status, "failed")
        with api.service.db.connect("admin") as c:  # restore shared fixture state for later tests
            c.execute("UPDATE suppliers SET status = 'active' WHERE supplier_id IN ('S-001','S-002','S-003')")

    def test_payload_tampering_after_approval_blocks_execution_over_http(self):
        act = self.approved_action()
        with api.service.db.connect("admin") as c:
            c.execute(
                "UPDATE proposed_actions SET payload_json = REPLACE(payload_json, 'CMP-109', 'CMP-106') "
                "WHERE action_id = ?",
                (act["action_id"],),
            )
        r = self.execute(act)
        self.assertEqual((r.status_code, r.json()["error"]), (409, "payload_changed"))
        self.assertEqual(self._change_orders_for_change(act["change_id"]), 0)


class RateLimitAndHygieneTests(ApiTestCase):
    def test_run_endpoint_is_rate_limited_per_client(self):
        cid = self.new_change()
        codes = [
            client.post(
                f"/changes/{cid}/runs", json={"runner": "baseline"}, headers=hdr("analyst")
            ).status_code
            for _ in range(7)
        ]
        self.assertEqual(codes[:6], [200] * 6, codes)
        self.assertEqual(codes[6], 429)

    def test_error_bodies_contain_no_secrets_or_internals(self):
        cases = [
            client.get("/whoami", headers={"X-API-Token": "tok-WRONG-ZZZZ9999"}),
            client.post("/changes", json={"nope": 1}, headers=hdr("analyst", **{"Idempotency-Key": "k-bad"})),
            client.post("/actions/ACT-NOPE/execute", headers=hdr("reviewer")),
            client.get("/changes/CHG-DOES-NOT-EXIST", headers=hdr("viewer")),
        ]
        for r in cases:
            self.assertGreaterEqual(r.status_code, 400)
            for needle in (*TOKENS.values(), "Traceback", "sqlite3", ".db", "tmp"):
                self.assertNotIn(needle, r.text, r.text[:200])


if __name__ == "__main__":
    unittest.main()
