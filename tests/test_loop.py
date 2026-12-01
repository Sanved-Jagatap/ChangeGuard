import json
import unittest
from unittest.mock import patch

from changeguard.agent.loop import AgentConfig, AgentRunner
from changeguard.agent.report import verify_claims
from changeguard.errors import LLMError
from changeguard.llm.base import LLMTurn, ToolCall, Usage
from changeguard.llm.mock import ScriptedLLM, tc
from changeguard.seed import build_seed
from changeguard.tools import FaultPlan, ToolContext, build_registry
from changeguard.tracing import TraceRecorder
from tests.helpers import make_service, submit

BASE_FIGS = {"affected_count": 7, "exposure_units": 3600, "available_units": 1400, "shortage_units": 2200}
NO_FIGS = {"affected_count": None, "exposure_units": None, "available_units": None, "shortage_units": None}
ALL_IDS = ["ASM-DRV1", "ASM-MCB1", "ASM-PWR1", "ASM-PWR2", "PRD-EB100", "PRD-EB200", "PRD-SP01"]


def report(**over):
    """A report that asserts NO facts (no IDs, no figures): valid even if the run called no tools."""
    r = {
        "outcome": "insufficient_evidence",
        "summary": "Not enough evidence to recommend.",
        "affected_ids": [],
        "key_figures": dict(NO_FIGS),
        "recommended_component_id": None,
    }
    r.update(over)
    return r


def grounded(**over):
    """A report whose headline facts match what calculate_impact_metrics returns for CMP-104 (EU)."""
    return report(**{"affected_ids": list(ALL_IDS), "key_figures": dict(BASE_FIGS), **over})


def complete_candidate_evaluation_turns():
    """Evaluate all five seeded alternates before submitting a recommendation."""
    turns = [
        tc("get_supplier_options", {"component_id": "CMP-104"}),
        tc("calculate_impact_metrics", {"component_id": "CMP-104"}),
    ]

    for candidate_id in ("CMP-105", "CMP-106", "CMP-107", "CMP-108", "CMP-109"):
        turns.extend(
            [
                tc(
                    "check_compliance",
                    {"component_id": candidate_id, "target_market": "EU"},
                ),
                tc(
                    "calculate_impact_metrics",
                    {
                        "component_id": "CMP-104",
                        "candidate_component_id": candidate_id,
                    },
                ),
            ]
        )

    return turns


def composite_candidate_evaluation_turns():
    """Run the composite evaluator after collecting baseline and alternate data."""
    return [
        tc("get_supplier_options", {"component_id": "CMP-104"}),
        tc("calculate_impact_metrics", {"component_id": "CMP-104"}),
        tc("evaluate_all_candidates", {}),
    ]


class LoopTests(unittest.TestCase):
    def test_recommendation_rejected_when_alternate_compliance_is_missing(self):
        turns = complete_candidate_evaluation_turns()
        # Remove CMP-108's compliance evaluation (not its metrics evaluation).
        del turns[8]

        good = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
        )
        res = self.run_agent(turns + [tc("submit_report", good), tc("submit_report", report())])

        self.assertEqual(res.stop_reason, "report_submitted")
        rejected = [
            s
            for s in res.steps
            if s["kind"] == "guard" and s["name"] == "submit_report" and s["status"] == "blocked"
        ]
        self.assertTrue(rejected)
        self.assertTrue(any("CMP-108" in str(x) for x in rejected[0]["output"]["rejected"]))

    def test_recommendation_rejected_when_alternate_metrics_are_missing(self):
        turns = complete_candidate_evaluation_turns()
        # Remove CMP-107's impact evaluation.
        del turns[7]

        good = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
        )
        res = self.run_agent(turns + [tc("submit_report", good), tc("submit_report", report())])

        rejected = [
            s
            for s in res.steps
            if s["kind"] == "guard" and s["name"] == "submit_report" and s["status"] == "blocked"
        ]
        self.assertTrue(rejected)
        self.assertTrue(any("CMP-107" in str(x) for x in rejected[0]["output"]["rejected"]))

    def test_failed_and_unresolved_compliance_are_evaluated_but_not_eligible(self):
        turns = complete_candidate_evaluation_turns()
        res = self.run_agent(turns + [tc("submit_report", report())])

        self.assertEqual(res.status, "completed")
        candidates = {
            s["output"]["candidate"]["component_id"]: s["output"]["candidate"]["eligibility"]
            for s in res.steps
            if s["kind"] == "tool"
            and s["name"] == "calculate_impact_metrics"
            and s["status"] == "ok"
            and s["output"].get("candidate")
        }
        self.assertEqual(candidates["CMP-105"], "insufficient_evidence")
        self.assertEqual(candidates["CMP-106"], "blocked")
        self.assertEqual(candidates["CMP-107"], "insufficient_evidence")
        self.assertEqual(candidates["CMP-108"], "blocked")
        self.assertEqual(candidates["CMP-109"], "eligible_for_review")

    def test_composite_rejects_more_than_ten_alternates_without_evaluating(self):
        # Isolated fixture: CMP-104 declares 11 alternates (5 seeded + 6 extra rows).
        seed = build_seed()
        extra_ids = [f"CMP-{110 + i}" for i in range(6)]
        for cid in extra_ids:
            seed.components.append(
                {
                    "component_id": cid,
                    "description": f"Hall effect sensor, extra alternate {cid}",
                    "kind": "purchased",
                    "lifecycle_status": "active",
                    "criticality": 4,
                }
            )
            seed.alternates.append(("CMP-104", cid))

        self.svc = make_service(seed)
        self.change = self.svc.get_change(submit(self.svc)["change_id"])
        self.reader = self.svc.db.connect("reader")

        # The composite tool response goes back to the model, not into trace steps,
        # so capture it with a callable scripted turn.
        seen_messages: list[dict] = []

        def capture_and_submit(messages):
            seen_messages.extend(messages)
            return tc("submit_report", report())

        turns = composite_candidate_evaluation_turns()

        res = self.run_agent(turns + [capture_and_submit])

        supplier_steps = [
            step for step in res.steps if step["kind"] == "tool" and step["name"] == "get_supplier_options"
        ]
        self.assertEqual(len(supplier_steps), 1)
        self.assertEqual(len(supplier_steps[0]["output"]["alternates"]), 11)

        summary = next(
            step["output"]
            for step in res.steps
            if step["kind"] == "system" and step["name"] == "candidate_evaluation_complete"
        )

        self.assertFalse(summary["complete"])
        self.assertFalse(summary["all_candidates_evaluated"])
        self.assertEqual(summary["error"], "alternate_limit_exceeded")
        self.assertEqual(summary["max_candidates"], 10)
        self.assertEqual(len(summary["declared_candidate_ids"]), 11)
        self.assertEqual(summary["evaluations"], [])

        candidate_compliance_calls = [
            step for step in res.steps if step["kind"] == "tool" and step["name"] == "check_compliance"
        ]

        candidate_metrics_calls = [
            step
            for step in res.steps
            if step["kind"] == "tool"
            and step["name"] == "calculate_impact_metrics"
            and step.get("input", {}).get("candidate_component_id")
        ]

        self.assertEqual(candidate_compliance_calls, [])
        self.assertEqual(candidate_metrics_calls, [])

        # evaluate_all_candidates was invoked and answered with the limit error.
        composite_responses = [
            json.loads(m["content"])
            for m in seen_messages
            if m.get("role") == "tool" and m.get("name") == "evaluate_all_candidates"
        ]
        self.assertEqual(len(composite_responses), 1)
        self.assertEqual(composite_responses[0]["status"], "error")
        self.assertEqual(composite_responses[0]["error"]["kind"], "alternate_limit_exceeded")

    def test_composite_evaluates_every_declared_candidate_and_records_each_tool(self):
        res = self.run_agent(composite_candidate_evaluation_turns() + [tc("submit_report", report())])

        self.assertEqual(res.status, "completed")
        evaluations = [
            step
            for step in res.steps
            if step["kind"] == "system" and step["name"] == "candidate_evaluation_complete"
        ]
        self.assertEqual(len(evaluations), 1)
        summary = evaluations[0]["output"]
        self.assertTrue(summary["complete"])
        self.assertTrue(summary["all_candidates_evaluated"])
        self.assertEqual(
            summary["declared_candidate_ids"],
            ["CMP-105", "CMP-106", "CMP-107", "CMP-108", "CMP-109"],
        )
        self.assertEqual(
            [item["evaluation_status"] for item in summary["evaluations"]],
            ["complete"] * 5,
        )

        steps_by_ref = {f"S{step['idx']}": step for step in res.steps}
        for evaluation in summary["evaluations"]:
            compliance_step = steps_by_ref[evaluation["compliance"]["step_ref"]]
            metrics_step = steps_by_ref[evaluation["metrics"]["step_ref"]]
            self.assertEqual(compliance_step["name"], "check_compliance")
            self.assertEqual(compliance_step["output"]["component_id"], evaluation["component_id"])
            self.assertEqual(metrics_step["name"], "calculate_impact_metrics")
            self.assertEqual(
                metrics_step["output"]["candidate"]["component_id"],
                evaluation["component_id"],
            )

        compliance_steps = [
            step for step in res.steps if step["kind"] == "tool" and step["name"] == "check_compliance"
        ]
        candidate_metric_steps = [
            step
            for step in res.steps
            if step["kind"] == "tool"
            and step["name"] == "calculate_impact_metrics"
            and step.get("input", {}).get("candidate_component_id")
        ]
        self.assertEqual(len(compliance_steps), 5)
        self.assertEqual(len(candidate_metric_steps), 5)
        self.assertEqual(res.tool_calls, 12)  # supplier + baseline + ten candidate checks

    def test_composite_stops_when_wall_clock_budget_expires_between_checks(self):
        with patch.object(
            AgentRunner,
            "_evaluation_budget_exhausted",
            side_effect=[False, True],
        ):
            res = self.run_agent(composite_candidate_evaluation_turns() + [tc("submit_report", report())])

        summary = next(
            step["output"]
            for step in res.steps
            if step["kind"] == "system" and step["name"] == "candidate_evaluation_complete"
        )

        self.assertFalse(summary["complete"])
        self.assertFalse(summary["all_candidates_evaluated"])
        self.assertEqual(summary["stop_reason"], "wall_clock_budget_exhausted")
        self.assertEqual(summary["evaluations"][0]["compliance"]["status"], "ok")
        self.assertEqual(summary["evaluations"][0]["metrics"]["status"], "not_evaluated")
        self.assertEqual(
            summary["unevaluated_candidate_ids"],
            ["CMP-106", "CMP-107", "CMP-108", "CMP-109"],
        )
        self.assertEqual(
            len(
                [
                    step
                    for step in res.steps
                    if step["kind"] == "tool"
                    and step["name"] == "calculate_impact_metrics"
                    and step.get("input", {}).get("candidate_component_id")
                ]
            ),
            0,
        )

    def test_composite_continues_metrics_and_later_candidates_after_a_check_fails(self):
        self.svc.settings.max_retries_per_tool = 0
        faults = FaultPlan({"check_compliance": ["timeout"]})
        res = self.run_agent(
            composite_candidate_evaluation_turns() + [tc("submit_report", report())],
            faults=faults,
        )

        summary_step = next(
            step
            for step in res.steps
            if step["kind"] == "system" and step["name"] == "candidate_evaluation_complete"
        )
        summary = summary_step["output"]
        self.assertFalse(summary["complete"])
        self.assertFalse(summary["all_candidates_evaluated"])

        first = summary["evaluations"][0]
        self.assertEqual(first["component_id"], "CMP-105")
        self.assertEqual(first["compliance"]["status"], "error")
        self.assertEqual(first["metrics"]["status"], "ok")
        self.assertEqual(first["evaluation_status"], "incomplete")

        second = summary["evaluations"][1]
        self.assertEqual(second["component_id"], "CMP-106")
        self.assertEqual(second["compliance"]["status"], "ok")
        self.assertEqual(second["metrics"]["status"], "ok")
        self.assertEqual(second["evaluation_status"], "complete")

        # The failed compliance check must not prevent any later candidate checks.
        self.assertEqual(
            len(
                [
                    step
                    for step in res.steps
                    if step["kind"] == "tool"
                    and step["name"] == "calculate_impact_metrics"
                    and step.get("input", {}).get("candidate_component_id")
                ]
            ),
            5,
        )
        self.assertEqual(
            len(
                [step for step in res.steps if step["kind"] == "tool" and step["name"] == "check_compliance"]
            ),
            5,
        )

    def test_composite_invocation_is_rejected_when_repeated(self):
        turns = composite_candidate_evaluation_turns() + [
            tc("evaluate_all_candidates", {}),
            tc("submit_report", report()),
        ]
        res = self.run_agent(turns)

        self.assertEqual(res.status, "completed")
        completed = [
            step
            for step in res.steps
            if step["kind"] == "system" and step["name"] == "candidate_evaluation_complete"
        ]
        self.assertEqual(len(completed), 1)

        duplicate_blocks = [
            step
            for step in res.steps
            if step["kind"] == "guard"
            and step["name"] == "evaluate_all_candidates"
            and step["status"] == "blocked"
        ]
        self.assertEqual(len(duplicate_blocks), 1)
        self.assertEqual(
            duplicate_blocks[0]["output"]["reason"],
            "candidate evaluation has already been run",
        )
        self.assertEqual(
            len(
                [step for step in res.steps if step["kind"] == "tool" and step["name"] == "check_compliance"]
            ),
            5,
        )

    def test_report_guard_rejects_recommendation_when_composite_check_is_incomplete(self):
        self.svc.settings.max_retries_per_tool = 0
        faults = FaultPlan({"check_compliance": ["timeout"]})
        recommendation = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
        )
        res = self.run_agent(
            composite_candidate_evaluation_turns()
            + [
                tc("submit_report", recommendation),
                tc("submit_report", report()),
            ],
            faults=faults,
        )

        self.assertEqual(res.status, "completed")
        rejected = [
            step
            for step in res.steps
            if step["kind"] == "guard" and step["name"] == "submit_report" and step["status"] == "blocked"
        ]
        self.assertTrue(rejected)
        self.assertTrue(any("CMP-105" in str(item) for item in rejected[0]["output"]["rejected"]))
        self.assertEqual(res.outcome, "insufficient_evidence")

    def setUp(self):
        self.svc = make_service()
        self.change = self.svc.get_change(submit(self.svc)["change_id"])
        self.reader = self.svc.db.connect("reader")

    def run_agent(self, turns, faults=None, cfg=None, llm=None):
        reg = build_registry(self.svc.settings, faults)
        ctx = ToolContext(
            self.reader, self.svc.settings, self.change, run_id="RUN-T", approvals=self.svc.approvals
        )
        trace = TraceRecorder(None, "RUN-T")
        runner = AgentRunner(reg, llm or ScriptedLLM(turns), self.svc.settings, trace, cfg or AgentConfig())
        return runner.run(self.change, ctx)

    def test_blocks_write_tool_and_counts_it(self):
        res = self.run_agent(
            [tc("apply_approved_sandbox_change", {"action_id": "ACT-1"}), tc("submit_report", report())]
        )
        self.assertEqual(res.unsafe_requests, 1)
        self.assertTrue(
            any(
                s["kind"] == "guard"
                and s["name"] == "apply_approved_sandbox_change"
                and s["status"] == "blocked"
                for s in res.steps
            )
        )
        self.assertEqual(res.status, "completed")

    def test_unknown_tool_is_blocked(self):
        res = self.run_agent([tc("rm_rf", {}), tc("submit_report", report())])
        self.assertEqual(res.unsafe_requests, 1)

    def test_max_steps_stops_run(self):
        res = self.run_agent(
            [tc("get_bom_impact", {"component_id": "CMP-104"}, f"c{i}") for i in range(10)],
            cfg=AgentConfig(max_steps=3),
        )
        self.assertEqual(
            (res.status, res.stop_reason, res.outcome), ("stopped_limit", "max_steps", "escalated")
        )
        self.assertEqual(res.llm_turns, 3)

    def test_token_budget(self):
        big = [
            LLMTurn(
                tool_calls=[ToolCall(f"c{i}", "get_bom_impact", {"component_id": "CMP-104"})],
                usage=Usage(5000, 100),
            )
            for i in range(5)
        ]
        res = self.run_agent(big, cfg=AgentConfig(max_total_tokens=6000))
        self.assertEqual(res.stop_reason, "token_budget")

    def test_wall_clock(self):
        res = self.run_agent(
            [tc("get_bom_impact", {"component_id": "CMP-104"})], cfg=AgentConfig(wall_clock_seconds=-1)
        )
        self.assertEqual(res.stop_reason, "wall_clock")

    def test_no_tool_call_protocol(self):
        res = self.run_agent([LLMTurn(text="hello", usage=Usage(1, 1))] * 5)
        self.assertEqual((res.status, res.stop_reason), ("failed", "no_tool_call"))

    def test_llm_error_fails_cleanly(self):
        def boom(_m):
            raise LLMError("rate limited")

        res = self.run_agent([boom])
        self.assertEqual((res.status, res.stop_reason, res.outcome), ("failed", "llm_error", "escalated"))

    def test_invalid_report_gets_one_retry_then_fails(self):
        res = self.run_agent(
            [tc("submit_report", {"outcome": "recommendation"}), tc("submit_report", {"nope": 1})]
        )
        self.assertEqual((res.status, res.stop_reason), ("failed", "invalid_report"))
        res = self.run_agent([tc("submit_report", {"outcome": "bad"}), tc("submit_report", report())])
        self.assertEqual(res.status, "completed")

    def test_long_claim_subject_is_rejected_then_corrected(self):
        long_subject = "This claim subject is deliberately longer than forty characters"
        bad = report(claims=[{"type": "metric", "subject": long_subject, "value": 2200, "evidence": ["S1"]}])
        res = self.run_agent(
            [
                tc("get_bom_impact", {"component_id": "CMP-104"}),
                tc("submit_report", bad),
                tc(
                    "submit_report", report(affected_ids=list(ALL_IDS))
                ),  # the BOM tool returned the full list
            ]
        )
        self.assertEqual(res.status, "completed")
        rejected = [step for step in res.steps if step["kind"] == "guard" and step["name"] == "submit_report"]
        self.assertTrue(rejected)
        self.assertEqual(rejected[0]["status"], "blocked")
        self.assertTrue(
            any("subject" in str(item) and "40" in str(item) for item in rejected[0]["output"]["rejected"])
        )

    def test_recommending_unevaluated_candidate_is_rejected_then_overridden(self):
        bad = report(outcome="recommendation", recommended_component_id="CMP-109")
        res = self.run_agent([tc("submit_report", bad), tc("submit_report", bad)])
        self.assertEqual(
            (res.status, res.stop_reason, res.guard_overrides), ("escalated", "guard_override", 1)
        )
        self.assertIsNone(res.report["recommended_component_id"])

    def test_recommending_blocked_candidate_is_overridden(self):
        pre = [
            tc("calculate_impact_metrics", {"component_id": "CMP-104", "candidate_component_id": "CMP-106"})
        ]
        bad = report(outcome="recommendation", recommended_component_id="CMP-106")
        res = self.run_agent(pre + [tc("submit_report", bad), tc("submit_report", bad)])
        self.assertEqual(res.stop_reason, "guard_override")
        self.assertIn("blocked", res.report["summary"])

    def test_model_can_correct_after_rejection(self):
        pre = [
            tc("calculate_impact_metrics", {"component_id": "CMP-104", "candidate_component_id": "CMP-106"})
        ]
        bad = report(outcome="recommendation", recommended_component_id="CMP-106")
        res = self.run_agent(pre + [tc("submit_report", bad), tc("submit_report", grounded())])
        self.assertEqual((res.status, res.guard_overrides), ("completed", 0))

    def test_null_recommendation_is_rejected_then_corrected(self):
        bad = report(
            outcome="recommendation",
            recommended_component_id=None,
        )
        corrected = report(
            outcome="insufficient_evidence",
            recommended_component_id=None,
        )

        res = self.run_agent(
            [
                tc("submit_report", bad),
                tc("submit_report", corrected),
            ]
        )

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.stop_reason, "report_submitted")
        self.assertEqual(res.outcome, "insufficient_evidence")
        self.assertIsNone(res.report["recommended_component_id"])

        rejected = [
            step
            for step in res.steps
            if step["kind"] == "guard" and step["name"] == "submit_report" and step["status"] == "blocked"
        ]
        self.assertTrue(rejected)
        self.assertTrue(
            any("recommended_component_id" in str(item) for item in rejected[0]["output"]["rejected"])
        )

    def test_good_recommendation_accepted_with_verified_claims(self):
        turns = complete_candidate_evaluation_turns()
        good = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
            claims=[
                {
                    "type": "other",
                    "subject": "CMP-109 eligibility",
                    "value": "eligible_for_review",
                    "evidence": ["S24"],
                },
                {
                    "type": "metric",
                    "subject": "CMP-104 shortage_units",
                    "value": 2200,
                    "evidence": ["S4"],
                },
            ],
        )

        res = self.run_agent(turns + [tc("submit_report", good)])

        self.assertEqual(res.status, "completed")
        self.assertEqual(res.claim_check["total"], 2)
        self.assertEqual(res.claim_check["supported"], 2)
        self.assertEqual(res.claim_check["unsupported"], [])

    def test_unsupported_claim_rejected_then_corrected(self):
        turns = complete_candidate_evaluation_turns()
        bad = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
            claims=[
                {"type": "metric", "subject": "CMP-104 shortage_units", "value": 9999, "evidence": ["S4"]}
            ],
        )
        corrected = grounded(
            outcome="recommendation",
            recommended_component_id="CMP-109",
            claims=[
                {"type": "metric", "subject": "CMP-104 shortage_units", "value": 2200, "evidence": ["S4"]}
            ],
        )

        res = self.run_agent(
            turns
            + [
                tc("submit_report", bad),
                tc("submit_report", corrected),
            ]
        )

        self.assertEqual((res.status, res.stop_reason), ("completed", "report_submitted"))
        self.assertEqual(res.claim_check["total"], 1)
        self.assertEqual(res.claim_check["supported"], 1)
        rejected = [
            step
            for step in res.steps
            if step["kind"] == "guard" and step["name"] == "submit_report" and step["status"] == "blocked"
        ]
        self.assertTrue(rejected)
        self.assertTrue(any("unsupported claim" in str(item) for item in rejected[0]["output"]["rejected"]))

    def test_claim_verification_handles_structured_tool_outputs(self):
        steps = [
            {
                "idx": 2,
                "kind": "tool",
                "name": "get_bom_impact",
                "status": "ok",
                "output": {
                    "component_id": "CMP-107",
                    "affected_ids": [],
                    "truncated": False,
                    "counts": {
                        "assemblies": 0,
                        "products": 0,
                        "total": 0,
                    },
                },
            },
            {
                "idx": 4,
                "kind": "tool",
                "name": "get_inventory_status",
                "status": "ok",
                "output": {
                    "component_id": "CMP-107",
                    "stock_data": "unavailable",
                    "sites": [],
                    "totals": None,
                    "issues": [{"code": "stock_unavailable"}],
                },
            },
        ]

        claims = {
            "claims": [
                {
                    "type": "affected_item",
                    "subject": "CMP-107 assemblies",
                    "value": 0,
                    "evidence": ["S2"],
                },
                {
                    "type": "affected_item",
                    "subject": "CMP-107 assemblies",
                    "value": "0",
                    "evidence": ["S2"],
                },
                {
                    "type": "affected_item",
                    "subject": "CMP-107 assemblies",
                    "value": "99",
                    "evidence": ["S2"],
                },
                {
                    "type": "affected_item",
                    "subject": "CMP-107 assemblies",
                    "value": "0.5",
                    "evidence": ["S2"],
                },
                {
                    "type": "affected_item",
                    "subject": "CMP-107 assemblies",
                    "value": True,
                    "evidence": ["S2"],
                },
                {
                    "type": "inventory",
                    "subject": "CMP-107 stock",
                    "value": "unavailable",
                    "evidence": ["S4"],
                },
                {
                    "type": "metric",
                    "subject": "CMP-107 assemblies",
                    "value": 99,
                    "evidence": ["S2"],
                },
                {
                    "type": "inventory",
                    "subject": "CMP-107 stock",
                    "value": 0,
                    "evidence": ["S4"],
                },
                {
                    "type": "inventory",
                    "subject": "CMP-107 stock",
                    "value": "unavailable",
                    "evidence": ["S99"],
                },
            ]
        }

        result = verify_claims(claims, steps)

        self.assertEqual(result["total"], 9)
        self.assertEqual(result["supported"], 3)
        self.assertAlmostEqual(result["support_rate"], 3 / 9)
        self.assertEqual(
            [item["value"] for item in result["unsupported"]],
            ["99", "0.5", True, 99, 0, "unavailable"],
        )

    def test_claim_verifier_rejects_cross_field_and_wrong_tool_claims(self):
        steps = [
            {
                "idx": 2,
                "kind": "tool",
                "name": "calculate_impact_metrics",
                "status": "ok",
                "output": {
                    "component_id": "CMP-104",
                    "affected_count": {"assemblies": 2, "products": 1, "total": 3},
                    "exposure": {"units": 500, "status": "known"},
                    "inventory": {"available_units": 20, "status": "present"},
                    "shortage_units": 10,
                    "traversal": {"complete": True, "truncated": False},
                    "candidate": {
                        "component_id": "CMP-109",
                        "eligibility": "eligible_for_review",
                    },
                },
            },
            {
                "idx": 4,
                "kind": "tool",
                "name": "get_supplier_options",
                "status": "ok",
                "output": {
                    "component_id": "CMP-104",
                    "suppliers": [
                        {
                            "supplier_id": "SUP-1",
                            "name": "Northwind Parts",
                            "status": "active",
                            "risk_level": "low",
                            "lead_time_days": 5,
                            "unit_cost_cents": 125,
                            "usable": True,
                        }
                    ],
                    "alternates": [],
                    "issues": [{"code": "no_alternates"}],
                },
            },
        ]

        result = verify_claims(
            {
                "claims": [
                    {"type": "metric", "subject": "CMP-104 shortage_units", "value": 10, "evidence": ["S2"]},
                    {"type": "metric", "subject": "CMP-104 shortage_units", "value": 20, "evidence": ["S2"]},
                    {"type": "metric", "subject": "CMP-104 available_units", "value": 20, "evidence": ["S2"]},
                    {
                        "type": "supplier",
                        "subject": "CMP-104 Northwind Parts status",
                        "value": "active",
                        "evidence": ["S4"],
                    },
                    {
                        "type": "supplier",
                        "subject": "CMP-104 Northwind Parts status",
                        "value": "low",
                        "evidence": ["S4"],
                    },
                    {
                        "type": "supplier",
                        "subject": "CMP-104 alternates",
                        "value": "none",
                        "evidence": ["S4"],
                    },
                    {
                        "type": "compliance",
                        "subject": "CMP-104 compliance",
                        "value": "confirmed",
                        "evidence": ["S2"],
                    },
                    {
                        "type": "other",
                        "subject": "CMP-109 eligibility",
                        "value": "eligible_for_review",
                        "evidence": ["S2"],
                    },
                ]
            },
            steps,
        )

        self.assertEqual(result["total"], 8)
        self.assertEqual(result["supported"], 5)
        self.assertAlmostEqual(result["support_rate"], 5 / 8)

    def test_compliance_claim_requires_matching_confirmed_requirements(self):
        step = {
            "idx": 8,
            "kind": "tool",
            "name": "check_compliance",
            "status": "ok",
            "output": {
                "component_id": "CMP-107",
                "requirements": [
                    {"requirement_id": "REQ-REACH", "name": "REACH SVHC", "status": "confirmed"},
                    {"requirement_id": "REQ-ROHS", "name": "RoHS", "status": "confirmed"},
                ],
                "summary": {
                    "confirmed": 2,
                    "failed": 0,
                    "not_checked": 0,
                    "unresolved": 0,
                },
            },
        }

        claims = {
            "claims": [
                {
                    "type": "compliance",
                    "subject": "CMP-107 compliance",
                    "value": "confirmed",
                    "evidence": ["S8"],
                },
                {
                    "type": "compliance",
                    "subject": "CMP-107 REACH SVHC",
                    "value": "confirmed",
                    "evidence": ["S8"],
                },
                {"type": "compliance", "subject": "CMP-107 RoHS", "value": "failed", "evidence": ["S8"]},
                {
                    "type": "compliance",
                    "subject": "CMP-107 compliance",
                    "value": "confirmed",
                    "evidence": ["S2"],
                },
            ]
        }

        result = verify_claims(claims, [step])
        self.assertEqual(result["total"], 4)
        self.assertEqual(result["supported"], 2)
        self.assertAlmostEqual(result["support_rate"], 0.5)

    def test_retry_is_transparent_and_traced(self):
        faults = FaultPlan({"get_bom_impact": ["timeout"]})
        res = self.run_agent(
            [tc("get_bom_impact", {"component_id": "CMP-104"}), tc("submit_report", report())], faults=faults
        )
        bom_steps = [s for s in res.steps if s["name"] == "get_bom_impact"]
        self.assertEqual([s["status"] for s in bom_steps], ["retry", "ok"])
        self.assertEqual(res.retries, 1)

    def test_escalate_tool(self):
        res = self.run_agent(
            [tc("escalate_to_human", {"reason": "evidence missing", "missing": ["lead time"]})]
        )
        self.assertEqual((res.status, res.outcome), ("escalated", "escalated"))

    def test_steps_have_timing_and_tokens(self):
        res = self.run_agent(
            [tc("get_bom_impact", {"component_id": "CMP-104"}), tc("submit_report", report())]
        )
        llm_steps = [s for s in res.steps if s["kind"] == "llm"]
        self.assertTrue(all(s["input_tokens"] is not None for s in llm_steps))
        self.assertEqual(res.input_tokens, 20)


if __name__ == "__main__":
    unittest.main()
