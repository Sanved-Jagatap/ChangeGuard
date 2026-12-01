"""Duplicate proposed actions.

Real case: ACT-5B834AC96C and ACT-CA54501710 were two open CREATE_CHANGE_ORDER proposals for the same change and the
same replacement that differed ONLY in free-text `notes`, so their payload hashes differed and hash-based dedup missed
them. Policy under test: same logical target + same substantive payload => reuse; never touch approved/executed rows;
intentional reviewer revisions and genuinely different proposals are still allowed."""

import json
import unittest

from changeguard.errors import ToolError
from tests.helpers import ANALYST, REVIEWER, make_service, submit

P = {
    "component_id": "CMP-104",
    "replacement_component_id": "CMP-109",
    "disposition": "substitute_candidate_review",
    "affected_assemblies": ["ASM-MCB1", "ASM-DRV1"],
}


class DuplicateProposalTests(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.cid = submit(self.svc)["change_id"]
        self.ap = self.svc.approvals

    def propose(self, **over):
        return self.ap.propose(
            self.cid, None, "CREATE_CHANGE_ORDER", {"change_id": self.cid, **P, **over}, "tester"
        )

    def rows(self):
        with self.svc.db.connect("reader") as r:
            return r.query(
                "SELECT action_id, status FROM proposed_actions WHERE change_id = ? ORDER BY created_at, action_id",
                (self.cid,),
            )

    def events(self, kind):
        return [e for e in self.svc.audit_log(self.cid) if e["event_type"] == kind]

    def test_same_proposal_with_different_notes_is_one_proposal(self):
        a = self.propose(notes="first wording")
        b = self.propose(notes="completely different wording")
        self.assertEqual(a["action_id"], b["action_id"])
        self.assertTrue(b["reused_existing"])
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(len(self.events("action_proposal_reused")), 1)

    def test_affected_assembly_order_does_not_matter(self):
        a = self.propose()
        b = self.propose(affected_assemblies=["ASM-DRV1", "ASM-MCB1"])
        self.assertEqual(a["action_id"], b["action_id"])

    def test_existing_duplicates_in_a_live_database_are_left_alone_and_the_newest_is_reused(self):
        """Simulate the user's database: two open duplicates already exist. Nothing may be deleted or re-statused."""
        first = self.propose(notes="A")
        with self.svc.db.connect(
            "admin"
        ) as c:  # a second row exactly like ACT-CA54501710 (different notes -> different hash)
            payload = dict(first["payload"], notes="B")
            from changeguard import actions as A

            c.execute(
                "INSERT INTO proposed_actions(action_id, change_id, run_id, action_type, payload_json, payload_hash, status, "
                "supersedes, created_at) VALUES ('ACT-LEGACY2', ?, NULL, 'CREATE_CHANGE_ORDER', ?, ?, 'proposed', NULL, '2999-01-01T00:00:00Z')",
                (
                    self.cid,
                    json.dumps(payload, sort_keys=True),
                    A.payload_hash("CREATE_CHANGE_ORDER", payload),
                ),
            )
        before = self.rows()
        again = self.propose(notes="C")
        self.assertEqual(again["action_id"], "ACT-LEGACY2")  # newest open duplicate
        self.assertEqual(self.rows(), before)  # no new row, no status change anywhere

    def test_changed_substance_supersedes_the_older_open_proposal(self):
        a = self.propose()
        b = self.propose(affected_assemblies=["ASM-MCB1"])  # the recommendation was updated
        self.assertNotEqual(a["action_id"], b["action_id"])
        status = {r["action_id"]: r["status"] for r in self.rows()}
        self.assertEqual((status[a["action_id"]], status[b["action_id"]]), ("superseded", "proposed"))
        self.assertEqual(b["supersedes"], a["action_id"])
        self.assertEqual(len(self.events("action_superseded")), 1)

    def test_different_replacement_is_a_different_proposal_and_both_stay_open(self):
        a = self.propose()
        self.ap.propose(
            self.cid,
            None,
            "CREATE_CHANGE_ORDER",
            {"change_id": self.cid, "component_id": "CMP-104", "disposition": "last_time_buy"},
            "tester",
        )
        self.assertEqual(sorted(r["status"] for r in self.rows()), ["proposed", "proposed"])
        self.assertEqual(self.ap.get_action(a["action_id"])["status"], "proposed")

    def test_approved_action_is_returned_not_duplicated_and_never_re_statused(self):
        a = self.propose()
        self.svc.decide(REVIEWER, a["action_id"], "approved", a["payload_hash"])
        b = self.propose(notes="re-investigation wording")
        self.assertEqual(b["action_id"], a["action_id"])
        self.assertEqual(b["status"], "approved")  # still only approved: not executed, not re-opened
        self.assertEqual(len(self.rows()), 1)

    def test_approved_action_with_a_different_payload_is_a_conflict_not_a_second_order(self):
        a = self.propose()
        self.svc.decide(REVIEWER, a["action_id"], "approved", a["payload_hash"])
        with self.assertRaises(ToolError) as cm:
            self.propose(affected_assemblies=["ASM-MCB1"])
        self.assertEqual(cm.exception.kind, "conflict")
        self.assertFalse(cm.exception.retryable)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.ap.get_action(a["action_id"])["status"], "approved")

    def test_after_execution_a_repeat_creates_nothing_and_changes_nothing(self):
        a = self.propose()
        self.svc.decide(REVIEWER, a["action_id"], "approved", a["payload_hash"])
        self.svc.execute(REVIEWER, a["action_id"])
        again = self.propose(notes="again")
        self.assertEqual(again["action_id"], a["action_id"])
        self.assertEqual(again["status"], "verified")
        with self.svc.db.connect("reader") as r:
            self.assertEqual(r.query_one("SELECT COUNT(*) AS n FROM change_orders")["n"], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_after_rejection_a_new_proposal_is_allowed(self):
        a = self.propose()
        self.svc.decide(REVIEWER, a["action_id"], "rejected", a["payload_hash"], "needs more evidence")
        b = self.propose()
        self.assertNotEqual(a["action_id"], b["action_id"])
        self.assertEqual({r["action_id"]: r["status"] for r in self.rows()}[a["action_id"]], "rejected")

    def test_a_reviewers_intentional_revision_is_never_swallowed_as_a_duplicate(self):
        a = self.propose()
        revised = self.ap.revise(REVIEWER, a["action_id"], dict(a["payload"], notes="reviewed by Rita"))
        self.assertNotEqual(revised["action_id"], a["action_id"])
        self.assertEqual({r["action_id"]: r["status"] for r in self.rows()}[a["action_id"]], "superseded")
        self.assertEqual(revised["status"], "proposed")

    def test_re_investigating_a_change_does_not_pile_up_proposals(self):
        self.svc.investigate(ANALYST, self.cid, "baseline")
        first = self.ap.list_actions(self.cid)
        run2 = self.svc.investigate(ANALYST, self.cid, "baseline")
        self.assertEqual(len(self.ap.list_actions(self.cid)), len(first))
        self.assertEqual(run2.report["proposed_action_id"], first[0]["action_id"])
        self.assertEqual([a["status"] for a in self.ap.list_actions(self.cid)], ["proposed"])
        self.assertEqual(len(self.events("action_proposal_reused")), 1)

    def test_deduplication_never_approves_or_executes_anything(self):
        for n in range(4):
            self.propose(notes=str(n))
        with self.svc.db.connect("reader") as r:
            self.assertEqual(r.query_one("SELECT COUNT(*) AS n FROM approvals")["n"], 0)
            self.assertEqual(r.query_one("SELECT COUNT(*) AS n FROM executed_actions")["n"], 0)
            self.assertEqual(r.query_one("SELECT COUNT(*) AS n FROM change_orders")["n"], 0)

    def test_stock_holds_are_deduplicated_by_site_not_by_wording(self):
        h = {"change_id": self.cid, "component_id": "CMP-104", "site_id": "SITE-NORTH", "hold_qty": 50}
        a = self.ap.propose(self.cid, None, "RESERVE_STOCK_HOLD", {**h, "reason": "one"}, "t")
        b = self.ap.propose(self.cid, None, "RESERVE_STOCK_HOLD", {**h, "reason": "two"}, "t")
        c = self.ap.propose(self.cid, None, "RESERVE_STOCK_HOLD", {**h, "site_id": "SITE-SOUTH"}, "t")
        self.assertEqual(a["action_id"], b["action_id"])
        self.assertNotEqual(a["action_id"], c["action_id"])


if __name__ == "__main__":
    unittest.main()
