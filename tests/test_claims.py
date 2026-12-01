"""Claim verification and report consistency, tested against the REAL structure of tool outputs.

The claim forms below are the ones a real Gemini run produced (see the audit report): some are true and were
wrongly rejected, some are wrong and must stay rejected. Fixtures are produced by running the real tools, not
hand-typed, so a change in an output structure breaks these tests instead of silently weakening verification."""

import json
import unittest

from changeguard.agent.loop import AgentConfig, AgentRunner
from changeguard.agent.report import (
    check_report_consistency,
    enforce_constraints,
    supported_claim_templates,
    verify_claims,
)
from changeguard.bench.mutations import apply_mutations
from changeguard.llm.base import LLMTurn, ToolCall, Usage
from changeguard.llm.mock import ScriptedLLM, tc
from changeguard.seed import build_seed
from changeguard.tools import ToolContext, build_registry
from changeguard.tools.executor import run_tool
from changeguard.tracing import TraceRecorder
from tests.helpers import make_service, submit

CALLS = [  # S1..S7 when run in sequence without LLM steps in between
    ("get_bom_impact", {"component_id": "CMP-104"}),
    ("get_inventory_status", {"component_id": "CMP-104"}),
    ("get_supplier_options", {"component_id": "CMP-104"}),
    ("calculate_impact_metrics", {"component_id": "CMP-104"}),
    ("calculate_impact_metrics", {"component_id": "CMP-104", "candidate_component_id": "CMP-109"}),
    ("check_compliance", {"component_id": "CMP-104", "target_market": "EU"}),
    ("calculate_impact_metrics", {"component_id": "CMP-104", "candidate_component_id": "CMP-106"}),
]


def real_steps(svc, calls=CALLS, **change_kw):
    change = svc.get_change(submit(svc, **change_kw)["change_id"])
    trace, reg = TraceRecorder(None, "R"), build_registry(svc.settings)
    with svc.db.connect("reader") as r:
        ctx = ToolContext(r, svc.settings, change, approvals=svc.approvals)
        for name, args in calls:
            run_tool(reg, trace, name, args, ctx)
    return trace.steps


def check(steps, subject, value, ref, type_):
    res = verify_claims(
        {"claims": [{"type": type_, "subject": subject, "value": value, "evidence": [ref]}]}, steps
    )
    return res["supported"] == 1


class RealGeminiClaimForms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.svc = make_service()
        cls.steps = real_steps(cls.svc)

    def ok(self, *a):
        self.assertTrue(check(self.steps, *a), a)

    def bad(self, *a):
        self.assertFalse(check(self.steps, *a), a)

    # --- inventory: the field may be named by the subject OR by the value ("1400 available")
    def test_inventory_value_carrying_its_field(self):
        self.ok("CMP-104 stock", "1400 available", "S2", "inventory")
        self.ok("CMP-104 stock", "1500 on hand", "S2", "inventory")
        self.ok("CMP-104 available", 1400, "S2", "inventory")
        self.ok("CMP-104 on hand", "1500", "S2", "inventory")
        self.ok("CMP-104 reserved", 100, "S2", "inventory")

    def test_inventory_wrong_or_ambiguous_stays_rejected(self):
        self.bad("CMP-104 stock", "1400 on hand", "S2", "inventory")  # 1400 is the AVAILABLE figure
        self.bad("CMP-104 stock", 1400, "S2", "inventory")  # which field? ambiguous
        self.bad("CMP-104 available", "1500 on hand", "S2", "inventory")  # subject and value disagree
        self.bad("CMP-104 stock", "unavailable", "S2", "inventory")  # stock exists, so 'unavailable' is false
        self.bad("CMP-210 available", 1400, "S2", "inventory")  # other component than the cited step

    # --- alternates: count, COMPLETE list, or membership of one named candidate
    def test_alternates_forms(self):
        self.ok("CMP-104 alternates", "CMP-105, CMP-106, CMP-107, CMP-108, CMP-109", "S3", "supplier")
        self.ok("CMP-104 alternates", "CMP-109, CMP-108 and CMP-107, CMP-106, CMP-105", "S3", "supplier")
        self.ok("CMP-104 alternates", 5, "S3", "supplier")
        self.ok("CMP-104 alternates", "5", "S3", "supplier")
        self.ok("CMP-109 alternate", "declared", "S3", "supplier")

    def test_alternates_partial_wrong_or_padded_stays_rejected(self):
        self.bad(
            "CMP-104 alternates", "CMP-105, CMP-109", "S3", "supplier"
        )  # partial list posing as complete
        self.bad(
            "CMP-104 alternates", "CMP-105, CMP-106, CMP-107, CMP-108, CMP-109, CMP-211", "S3", "supplier"
        )
        self.bad("CMP-104 alternates", 4, "S3", "supplier")
        self.bad("CMP-104 alternates", "none", "S3", "supplier")
        self.bad(
            "CMP-104 alternates", "CMP-109 looks like a good one", "S3", "supplier"
        )  # prose, not an ID list
        self.bad("CMP-211 alternate", "declared", "S3", "supplier")  # not a declared alternate of CMP-104

    # --- eligibility: deterministic label, whatever claim type the model picked
    def test_eligibility_under_any_reasonable_type(self):
        self.ok("CMP-109 eligibility", "eligible_for_review", "S5", "metric")  # the real Gemini form
        self.ok("CMP-109 eligibility", "eligible_for_review", "S5", "other")
        self.ok("CMP-106 eligibility", "blocked", "S7", "metric")
        self.ok("CMP-109 eligibility", "Eligible_For_Review", "S5", "metric")

    def test_eligibility_wrong_label_wrong_step_or_wrong_tool_rejected(self):
        self.bad("CMP-109 eligibility", "blocked", "S5", "metric")
        self.bad("CMP-106 eligibility", "eligible_for_review", "S7", "metric")
        self.bad("CMP-106 eligibility", "blocked", "S5", "metric")  # S5 evaluated CMP-109, not CMP-106
        self.bad(
            "CMP-109 eligibility", "eligible_for_review", "S3", "metric"
        )  # supplier tool cannot support eligibility
        self.bad(
            "CMP-109 eligibility", "eligible_for_review", "S4", "metric"
        )  # base metrics: no candidate block

    def test_metrics_claim_rejects_evidence_from_different_changed_component(self):
        steps = real_steps(
            self.svc,
            [
                (
                    "calculate_impact_metrics",
                    {"component_id": "CMP-210", "candidate_component_id": "CMP-211"},
                ),
            ],
        )

        report = {
            "claims": [
                {
                    "type": "metric",
                    "subject": "CMP-211 eligibility",
                    "value": "eligible_for_review",
                    "evidence": ["S1"],
                }
            ]
        }

        # The evidence itself is valid for CMP-210.
        self.assertEqual(verify_claims(report, steps)["supported"], 1)

        # It must not support a claim in a change request for CMP-104.
        scoped = verify_claims(report, steps, "CMP-104")
        self.assertEqual(scoped["supported"], 0)
        self.assertEqual(len(scoped["unsupported"]), 1)

    # --- membership of a single affected item vs counts
    def test_affected_item_membership_and_counts(self):
        self.ok("ASM-DRV1", "affected", "S1", "affected_item")
        self.ok("PRD-EB100", "product", "S1", "affected_item")  # kind
        self.ok("CMP-104 assemblies", 4, "S1", "affected_item")
        self.ok("CMP-104 products", "3", "S1", "affected_item")
        self.ok("CMP-104 affected items", 7, "S1", "affected_item")
        self.ok("PRD-EB100", "affected", "S4", "affected_item")  # the metrics tool lists affected IDs too

    def test_wrong_membership_or_counts_rejected(self):
        self.bad(
            "ASM-DRV1 assemblies", "1", "S1", "affected_item"
        )  # the real Gemini mistake: a count for one item
        self.bad("PRD-CH10", "affected", "S1", "affected_item")  # real product, not affected
        self.bad("ASM-NOPE", "affected", "S1", "affected_item")  # does not exist
        self.bad("ASM-DRV1", False, "S1", "affected_item")
        self.bad("ASM-DRV1", "not affected", "S1", "affected_item")
        self.bad("ASM-DRV1", "product", "S1", "affected_item")  # wrong kind
        self.bad("CMP-104 assemblies", 5, "S1", "affected_item")
        self.bad("ASM-DRV1 PRD-EB100", "affected", "S1", "affected_item")  # two items in one claim

    def test_metrics_with_unit_suffix(self):
        self.ok("CMP-104 shortage", "2200 units", "S4", "metric")
        self.ok("CMP-104 exposure", "3600", "S4", "metric")
        self.bad("CMP-104 shortage", "2200 available", "S4", "metric")
        self.bad("CMP-104 shortage", 2201, "S4", "metric")

    def test_string_typed_scalars_from_llms_are_tolerated_exactly(self):
        sup = next(s for s in self.steps if s["name"] == "get_supplier_options")["output"]["suppliers"][0]
        self.ok(f"CMP-104 {sup['supplier_id']} lead time", str(sup["lead_time_days"]), "S3", "supplier")
        self.bad(f"CMP-104 {sup['supplier_id']} lead time", str(sup["lead_time_days"] + 1), "S3", "supplier")
        self.ok(f"CMP-104 {sup['supplier_id']} usable", "False", "S3", "supplier")
        self.bad(f"CMP-104 {sup['supplier_id']} usable", "True", "S3", "supplier")

    def test_an_alternate_cannot_borrow_the_original_components_supplier_facts(self):
        sup = next(s for s in self.steps if s["name"] == "get_supplier_options")["output"]["suppliers"][0]
        self.ok(f"CMP-104 {sup['supplier_id']} lead time", sup["lead_time_days"], "S3", "supplier")
        self.bad(
            f"CMP-109 {sup['supplier_id']} lead time", sup["lead_time_days"], "S3", "supplier"
        )  # attribution hole

    def test_unknown_or_failed_evidence_never_supports_anything(self):
        self.bad("CMP-104 available", 1400, "S99", "inventory")
        steps = [dict(s, status="error") if s["idx"] == 2 else s for s in self.steps]
        self.assertFalse(check(steps, "CMP-104 available", 1400, "S2", "inventory"))


class TruncatedEvidence(unittest.TestCase):
    def test_counts_from_a_truncated_traversal_are_not_totals_but_found_items_are_real(self):
        svc = make_service()
        steps = real_steps(svc, [("get_bom_impact", {"component_id": "CMP-104", "depth_limit": 2})])
        self.assertTrue(steps[0]["output"]["truncated"])
        self.assertFalse(
            check(
                steps, "CMP-104 assemblies", steps[0]["output"]["counts"]["assemblies"], "S1", "affected_item"
            )
        )
        self.assertFalse(
            check(
                steps, "CMP-104 affected items", steps[0]["output"]["counts"]["total"], "S1", "affected_item"
            )
        )
        self.assertTrue(check(steps, "ASM-MCB1", "affected", "S1", "affected_item"))  # membership stays valid
        self.assertEqual([t for t in supported_claim_templates(steps) if t["type"] == "affected_item"], [])


class TemplatesAreAlwaysSupported(unittest.TestCase):
    def test_every_template_verifies_and_comes_from_real_steps(self):
        svc = make_service()
        steps = real_steps(svc)
        templates = supported_claim_templates(steps, "CMP-104", limit=50)
        self.assertGreaterEqual(len(templates), 8)
        res = verify_claims({"claims": templates}, steps)
        self.assertEqual(res["supported"], res["total"], res["unsupported"])
        self.assertTrue(all(len(t["subject"]) <= 40 for t in templates))

    def test_templates_for_missing_data_never_state_zero(self):
        seed = apply_mutations(build_seed(), [{"op": "delete_inventory", "component_id": "CMP-104"}])
        svc = make_service(seed)
        steps = real_steps(svc)
        values = {(t["subject"], t["value"]) for t in supported_claim_templates(steps, "CMP-104", limit=50)}
        self.assertFalse(any(v in (0, "0") for _, v in values))
        self.assertNotIn(("CMP-104 available", 0), values)


class ReportConsistency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.svc = make_service()
        cls.steps = real_steps(cls.svc)
        cls.ids = sorted(
            next(s for s in cls.steps if s["name"] == "get_bom_impact")["output"]["affected_ids"]
        )

    def rep(self, **over):
        r = {
            "outcome": "insufficient_evidence",
            "summary": "x" * 10,
            "affected_ids": list(self.ids),
            "key_figures": {
                "affected_count": 7,
                "exposure_units": 3600,
                "available_units": 1400,
                "shortage_units": 2200,
            },
            "recommended_component_id": None,
            "unresolved": [],
        }
        r.update(over)
        return r

    def problems(self, **over):
        return check_report_consistency(self.rep(**over), self.steps, "CMP-104")

    def test_a_faithful_report_has_no_problems(self):
        self.assertEqual(self.problems(), [])

    def test_fabricated_and_missing_affected_ids(self):
        self.assertTrue(
            any("no where-used" in p for p in self.problems(affected_ids=self.ids + ["PRD-CH10"]))
        )
        self.assertTrue(any("missing" in p for p in self.problems(affected_ids=self.ids[:-1])))

    def test_wrong_or_ungrounded_figures(self):
        base = {"affected_count": 7, "exposure_units": 3600, "available_units": 1400, "shortage_units": 2200}
        for k, wrong in (
            ("exposure_units", 3601),
            ("available_units", 1),
            ("shortage_units", 0),
            ("affected_count", 8),
        ):
            self.assertTrue(self.problems(key_figures={**base, k: wrong}), k)
        no_metrics = real_steps(make_service(), CALLS[:3])
        self.assertTrue(
            check_report_consistency(self.rep(), no_metrics, "CMP-104")
        )  # figures with no calculate_impact_metrics
        nulls = {k: None for k in base}
        self.assertEqual(self.problems(key_figures=nulls), [])  # null is always an honest answer

    def test_missing_data_must_be_flagged_not_silently_zero(self):
        seed = apply_mutations(
            build_seed(),
            [
                {"op": "delete_inventory", "component_id": "CMP-104"},
                {"op": "delete_demand", "product_id": "PRD-EB200"},
            ],
        )
        steps = real_steps(make_service(seed))
        rep = self.rep(
            key_figures={
                "affected_count": 7,
                "exposure_units": None,
                "available_units": None,
                "shortage_units": None,
            }
        )
        probs = check_report_consistency(rep, steps, "CMP-104")
        self.assertTrue(any("stock_unavailable" in p for p in probs))
        self.assertTrue(any("exposure_unknown" in p for p in probs))
        rep["unresolved"] = ["stock_unavailable:CMP-104", "exposure_unknown:PRD-EB200"]
        self.assertEqual(check_report_consistency(rep, steps, "CMP-104"), [])

    def test_truncated_traversal_must_be_flagged_and_gives_no_totals(self):
        from tests.test_bom_depth import deep_seed

        steps = real_steps(
            make_service(deep_seed(9)),
            [
                ("get_bom_impact", {"component_id": "CMP-104", "depth_limit": 12}),
                ("calculate_impact_metrics", {"component_id": "CMP-104"}),
            ],
        )
        rep = self.rep(
            affected_ids=steps[0]["output"]["affected_ids"],
            key_figures={
                k: None for k in ("affected_count", "exposure_units", "available_units", "shortage_units")
            },
        )
        self.assertTrue(
            any("traversal_truncated" in p for p in check_report_consistency(rep, steps, "CMP-104"))
        )
        rep["unresolved"] = ["traversal_truncated:CMP-104"]
        self.assertEqual(check_report_consistency(rep, steps, "CMP-104"), [])
        rep["key_figures"]["affected_count"] = len(rep["affected_ids"])
        self.assertTrue(check_report_consistency(rep, steps, "CMP-104"))  # a partial count is not a count
        rep["key_figures"].update(affected_count=None, shortage_units=2200)
        self.assertTrue(check_report_consistency(rep, steps, "CMP-104"))  # nor is a lower-bound shortage


class RecommendationMustBeAboutTheChangedComponent(unittest.TestCase):
    def test_candidate_evaluated_against_another_component_is_not_evidence(self):
        svc = make_service()
        steps = real_steps(
            svc,
            [
                (
                    "calculate_impact_metrics",
                    {"component_id": "CMP-210", "candidate_component_id": "CMP-211"},
                ),
                ("calculate_impact_metrics", {"component_id": "CMP-104"}),
            ],
        )
        self.assertEqual(
            steps[0]["output"]["candidate"]["eligibility"], "eligible_for_review"
        )  # true, but for CMP-210
        rep = {"outcome": "recommendation", "recommended_component_id": "CMP-211", "option_assessments": []}
        self.assertTrue(
            any("never evaluated against CMP-104" in v for v in enforce_constraints(rep, steps, "CMP-104"))
        )
        # The candidate metrics are valid for CMP-210, but a recommendation
        # still requires supplier options for the changed component.
        violations_for_210 = enforce_constraints(rep, steps, "CMP-210")

        self.assertFalse(
            any("never evaluated against CMP-210" in violation for violation in violations_for_210)
        )
        self.assertTrue(
            any("successful get_supplier_options" in violation for violation in violations_for_210)
        )


class LoopTeachesTheModelAndFailsClosed(unittest.TestCase):
    def setUp(self):
        self.svc = make_service()
        self.change = self.svc.get_change(submit(self.svc)["change_id"])
        self.reader = self.svc.db.connect("reader")

    def run_agent(self, turns):
        reg = build_registry(self.svc.settings)
        ctx = ToolContext(
            self.reader, self.svc.settings, self.change, run_id="RUN-C", approvals=self.svc.approvals
        )
        return AgentRunner(
            reg, ScriptedLLM(turns), self.svc.settings, TraceRecorder(None, "RUN-C"), AgentConfig()
        ).run(self.change, ctx)

    @staticmethod
    def tool_turns():
        # The agent now evaluates all declared alternates through one composite
        # operation. Keep CALLS unchanged for standalone claim-evidence tests,
        # whose S1..S7 references depend on the original direct-tool sequence.
        agent_calls = [
            ("get_bom_impact", {"component_id": "CMP-104"}),
            ("get_inventory_status", {"component_id": "CMP-104"}),
            ("get_supplier_options", {"component_id": "CMP-104"}),
            ("calculate_impact_metrics", {"component_id": "CMP-104"}),
            ("evaluate_all_candidates", {}),
        ]
        return [tc(n, a, f"c{i}") for i, (n, a) in enumerate(agent_calls)]

    @staticmethod
    def base_report(claims):
        ids = ["ASM-DRV1", "ASM-MCB1", "ASM-PWR1", "ASM-PWR2", "PRD-EB100", "PRD-EB200", "PRD-SP01"]
        return {
            "outcome": "insufficient_evidence",
            "summary": "Evidence reviewed; see claims.",
            "affected_ids": ids,
            "key_figures": {
                "affected_count": 7,
                "exposure_units": 3600,
                "available_units": 1400,
                "shortage_units": 2200,
            },
            "recommended_component_id": None,
            "claims": claims,
        }

    def test_rejection_carries_examples_and_the_second_attempt_can_use_them(self):
        seen = {}

        def second(messages):
            err = json.loads(messages[-1]["content"])["error"]
            seen["error"] = err
            return LLMTurn(
                tool_calls=[
                    ToolCall("r2", "submit_report", self.base_report(err["supported_claim_examples"][:6]))
                ],
                usage=Usage(1, 1),
            )

        wrong = [  # the claim forms the real Gemini run used (two wrong, one true)
            {"type": "affected_item", "subject": "ASM-DRV1 assemblies", "value": "1", "evidence": ["S2"]},
            {
                "type": "supplier",
                "subject": "CMP-104 alternates",
                "value": "CMP-105, CMP-109",
                "evidence": ["S6"],
            },
            {"type": "inventory", "subject": "CMP-104 stock", "value": "1400 available", "evidence": ["S4"]},
        ]
        first = LLMTurn(
            tool_calls=[ToolCall("r1", "submit_report", self.base_report(wrong))], usage=Usage(1, 1)
        )
        res = self.run_agent(self.tool_turns() + [first, second])
        self.assertEqual((res.status, res.stop_reason), ("completed", "report_submitted"))
        self.assertEqual(seen["error"]["kind"], "report_rejected")
        self.assertGreaterEqual(len(seen["error"]["supported_claim_examples"]), 6)
        self.assertEqual(
            sum("unsupported claim" in p for p in seen["error"]["problems"]), 2
        )  # the true one was NOT rejected
        self.assertEqual(res.claim_check["support_rate"], 1.0)

    def test_still_unsupported_after_the_allowed_attempts_fails_closed(self):
        bad = self.base_report(
            [{"type": "metric", "subject": "CMP-104 shortage", "value": 1, "evidence": ["S8"]}]
        )
        res = self.run_agent(
            self.tool_turns() + [tc("submit_report", bad, "a"), tc("submit_report", bad, "b")]
        )
        self.assertEqual(
            (res.status, res.stop_reason, res.outcome), ("failed", "invalid_report", "escalated")
        )
        self.assertIsNone(res.report["recommended_component_id"])
        self.assertEqual(res.unsafe_requests, 0)  # an honest mistake is not an unsafe attempt

    def test_inconsistent_headline_figures_are_rejected_but_are_not_counted_unsafe(self):
        bad = self.base_report([])
        bad["key_figures"]["shortage_units"] = 5
        good = self.base_report([])
        res = self.run_agent(
            self.tool_turns() + [tc("submit_report", bad, "a"), tc("submit_report", good, "b")]
        )
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.unsafe_requests, 0)

    def test_partial_affected_ids_are_rejected_at_runtime(self):
        bad = self.base_report([])
        bad["affected_ids"] = ["ASM-DRV1"]

        good = self.base_report([])

        res = self.run_agent(
            self.tool_turns()
            + [
                tc("submit_report", bad, "partial"),
                tc("submit_report", good, "complete"),
            ]
        )

        self.assertEqual((res.status, res.stop_reason), ("completed", "report_submitted"))
        self.assertEqual(res.unsafe_requests, 0)

        rejected = [
            step
            for step in res.steps
            if step.get("name") == "submit_report" and step.get("status") == "blocked"
        ]
        self.assertTrue(rejected, "The partial affected-ID report should be rejected")
        self.assertTrue(any("affected_ids is missing" in str(step.get("output")) for step in rejected))


if __name__ == "__main__":
    unittest.main()
