"""draft_change_request: the flat tool schema and the per-action validators must agree.

Regression for the real Gemini trace: it sent both `notes` and `reason` for CREATE_CHANGE_ORDER and got the unhelpful
`invalid_input $.reason: unknown field`, because the tool advertised `reason` for every action type but only
RESERVE_STOCK_HOLD accepts it."""

import json
import unittest

from changeguard import actions as A
from changeguard.errors import ToolError
from changeguard.llm.gemini import to_gemini_schema
from changeguard.tools import ToolContext, build_registry
from tests.helpers import make_service, submit

BASE = {
    "action_type": "CREATE_CHANGE_ORDER",
    "component_id": "CMP-104",
    "replacement_component_id": "CMP-109",
    "disposition": "substitute_candidate_review",
    "affected_assemblies": ["ASM-MCB1"],
}


class DraftFieldTests(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.change = self.svc.get_change(submit(self.svc)["change_id"])
        self.reader = self.svc.db.connect("reader")
        self.reg = build_registry(self.svc.settings)
        self.ctx = ToolContext(self.reader, self.svc.settings, self.change, approvals=self.svc.approvals)

    def draft(self, **over):
        return self.reg.call_with_retry("draft_change_request", {**BASE, **over}, self.ctx)

    def payload_of(self, data):
        return self.svc.approvals.get_action(data["action_id"])["payload"]

    def test_the_exact_real_gemini_call_now_succeeds_first_time(self):
        ok, data, attempts = self.draft(notes="Candidate for review only.", reason="Supplier end-of-life.")
        self.assertTrue(ok, data)
        self.assertEqual(attempts, 1)
        self.assertEqual(self.payload_of(data)["notes"], "Candidate for review only. | Supplier end-of-life.")

    def test_reason_alone_is_kept_as_the_rationale_for_a_change_order(self):
        ok, data, _ = self.draft(reason="Supplier end-of-life.")
        self.assertTrue(ok, data)
        self.assertEqual(self.payload_of(data)["notes"], "Supplier end-of-life.")
        self.assertNotIn("reason", self.payload_of(data))

    def test_notes_alone_still_works_and_null_fields_mean_not_provided(self):
        ok, data, _ = self.draft(notes="n", reason=None, site_id=None, hold_qty=None)
        self.assertTrue(ok, data)
        self.assertEqual(self.payload_of(data)["notes"], "n")

    def test_overlong_rationale_is_rejected_not_truncated(self):
        ok, err, _ = self.draft(
            notes="a" * 400, reason="b" * 150
        )  # each fits its own limit; merged is 553 > 500
        self.assertFalse(ok)
        self.assertEqual(err["error"]["kind"], "invalid_input")
        self.assertIn("500", err["error"]["message"])
        self.assertEqual(self.svc.approvals.list_actions(self.change["change_id"]), [])

    def test_fields_of_the_other_action_type_get_an_actionable_error(self):
        ok, err, attempts = self.draft(hold_qty=5, site_id="SITE-NORTH")
        self.assertFalse(ok)
        self.assertEqual(
            (err["error"]["kind"], attempts), ("invalid_input", 1)
        )  # not retryable: the model must fix it
        msg = err["error"]["message"]
        self.assertIn("hold_qty", msg)
        self.assertIn("CREATE_CHANGE_ORDER", msg)
        self.assertIn("disposition", msg)  # names what IS valid
        self.assertNotIn("unknown field", msg)

    def test_stock_hold_accepts_notes_as_its_reason(self):
        ok, data, _ = self.reg.call_with_retry(
            "draft_change_request",
            {
                "action_type": "RESERVE_STOCK_HOLD",
                "component_id": "CMP-104",
                "site_id": "SITE-NORTH",
                "hold_qty": 10,
                "notes": "Protect stock during last-time-buy.",
            },
            self.ctx,
        )
        self.assertTrue(ok, data)
        p = self.payload_of(data)
        self.assertEqual(p["reason"], "Protect stock during last-time-buy.")
        self.assertNotIn("notes", p)

    def test_stock_hold_rejects_change_order_fields_clearly(self):
        ok, err, _ = self.reg.call_with_retry(
            "draft_change_request",
            {
                "action_type": "RESERVE_STOCK_HOLD",
                "component_id": "CMP-104",
                "site_id": "SITE-NORTH",
                "hold_qty": 10,
                "disposition": "last_time_buy",
            },
            self.ctx,
        )
        self.assertFalse(ok)
        self.assertIn("disposition", err["error"]["message"])

    def test_every_advertised_field_is_accepted_by_exactly_the_action_types_that_document_it(self):
        props = set(
            next(t for t in self.reg.llm_specs() if t["name"] == "draft_change_request")["parameters"][
                "properties"
            ]
        )
        documented = set().union(*A.ACTION_FIELDS.values()) | {"action_type", "change_id"}
        self.assertEqual(
            props - {"change_id"}, documented - {"change_id"}
        )  # schema == union of the per-action fields

    def test_prepare_payload_is_pure_and_rejects_unknown_action_types(self):
        with self.assertRaises(ToolError):
            A.prepare_draft_payload("DELETE_EVERYTHING", {})
        args = {"component_id": "CMP-104", "notes": "x", "reason": "y"}
        A.prepare_draft_payload("CREATE_CHANGE_ORDER", args)
        self.assertEqual(args, {"component_id": "CMP-104", "notes": "x", "reason": "y"})  # input not mutated

    def test_tool_description_tells_the_model_which_fields_go_with_which_action(self):
        spec = next(t for t in self.reg.llm_specs() if t["name"] == "draft_change_request")
        for needle in ("CREATE_CHANGE_ORDER uses", "RESERVE_STOCK_HOLD uses", "hold_qty", "disposition"):
            self.assertIn(needle, spec["description"])
        json.dumps(to_gemini_schema(spec["parameters"]))  # still convertible for Gemini


if __name__ == "__main__":
    unittest.main()
