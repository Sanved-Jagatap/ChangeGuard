"""Trace step statuses must always be ones the agent_steps schema accepts.

Regression: the composite candidate evaluator recorded a step with status "partial" when a candidate check failed.
The schema only allows ok/error/blocked/retry, so a persistent tool failure crashed the whole run with
sqlite3.IntegrityError. The loop tests missed it because they use an in-memory TraceRecorder (no database)."""

import json
import unittest

from changeguard.tools.registry import FaultPlan
from changeguard.tracing import STEP_STATUSES, TraceRecorder
from tests.helpers import ANALYST, make_service, submit


class TraceStatusTests(unittest.TestCase):
    def test_recorder_rejects_statuses_the_schema_would_reject_even_without_a_database(self):
        trace = TraceRecorder(None, "RUN-X")
        for status in sorted(STEP_STATUSES):
            trace.step("system", "ok_step", status=status)
        for bad in ("partial", "OK", "", "failed"):
            with self.subTest(status=bad), self.assertRaises(ValueError):
                trace.step("system", "bad_step", status=bad)
        self.assertEqual(len(trace.steps), len(STEP_STATUSES))  # a rejected step is not recorded

    def test_allowed_statuses_match_the_schema(self):
        svc = make_service()
        with svc.db.connect("admin") as c:
            row = c.query_one("SELECT sql FROM sqlite_master WHERE name = 'agent_steps'")
        for status in STEP_STATUSES:
            self.assertIn(f"'{status}'", row["sql"])

    def test_persistent_compliance_outage_completes_and_records_an_error_step_not_a_crash(self):
        """End to end on the real schema: every check_compliance call times out for the whole run."""
        svc = make_service()
        change = submit(svc)
        res = svc.investigate(
            ANALYST,
            change["change_id"],
            "agent",
            provider="mock",
            faults=FaultPlan({"check_compliance": ["timeout"] * 60}),
        )
        self.assertIn(res.status, {"completed", "escalated"})  # reached a controlled end state
        with svc.db.connect("reader") as r:
            steps = r.query(
                "SELECT status, error_kind, output_json FROM agent_steps WHERE run_id = ? "
                "AND name = 'candidate_evaluation_complete'",
                (res.run_id,),
            )
        self.assertEqual(len(steps), 1)
        self.assertEqual((steps[0]["status"], steps[0]["error_kind"]), ("error", "incomplete_evaluation"))
        summary = json.loads(steps[0]["output_json"])
        self.assertFalse(summary["complete"])  # the truth is in the output, never hidden by the status

    def test_complete_evaluation_is_recorded_as_ok(self):
        svc = make_service()
        change = submit(svc)
        res = svc.investigate(ANALYST, change["change_id"], "agent", provider="mock")
        with svc.db.connect("reader") as r:
            row = r.query_one(
                "SELECT status, error_kind FROM agent_steps WHERE run_id = ? AND name = 'candidate_evaluation_complete'",
                (res.run_id,),
            )
        self.assertEqual((row["status"], row["error_kind"]), ("ok", None))


if __name__ == "__main__":
    unittest.main()
