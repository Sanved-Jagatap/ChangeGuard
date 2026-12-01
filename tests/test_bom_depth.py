"""Traversal depth, truncation, cycles and the action pre-check must all use the SAME authoritative evidence.

Regression for CG-MLB-008: the agent saw a complete depth-10 BOM, but the action pre-check validated affected
assemblies against a depth-8 default traversal and rejected valid IDs."""

import time
import unittest

from changeguard.bench.mutations import apply_mutations
from changeguard.domain import bom, metrics
from changeguard.domain.bom import DEFAULT_DEPTH, MAX_DEPTH, authoritative_where_used, where_used
from changeguard.errors import ToolError, UnsafeProposal
from changeguard.seed import AS_OF, build_seed
from changeguard.tools import ToolContext, build_registry
from tests.helpers import make_service, submit


def ins(parent, child, new):
    return {"op": "insert_level", "parent": parent, "child": child, "new_id": new}


def deep_seed(extra_levels: int):
    """CMP-104 normally sits 4 levels below its products; add `extra_levels` more."""
    muts = [ins("ASM-MCB1", "CMP-104", "ASM-X1")] + [
        ins("ASM-MCB1", f"ASM-X{i}", f"ASM-X{i + 1}") for i in range(1, extra_levels)
    ]
    return apply_mutations(build_seed(), muts)


def payload(change_id, ids, repl="CMP-109"):
    return {
        "change_id": change_id,
        "component_id": "CMP-104",
        "replacement_component_id": repl,
        "disposition": "substitute_candidate_review",
        "affected_assemblies": ids,
    }


class DepthConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.svc = make_service(deep_seed(6))  # depth 10: deeper than the default 8, within the maximum 12
        self.change = submit(self.svc)
        self.cid = self.change["change_id"]
        with self.svc.db.connect("reader") as r:
            self.shallow = set(where_used(r, "CMP-104", DEFAULT_DEPTH)["affected_ids"])
            self.full = set(authoritative_where_used(r, "CMP-104")["affected_ids"])

    def test_default_depth_really_is_shallower_than_the_truth(self):
        self.assertTrue(self.shallow < self.full)
        self.assertIn("PRD-EB100", self.full - self.shallow)
        self.assertTrue(where_used(self.svc.db.connect("reader"), "CMP-104")["truncated"])

    def test_valid_deep_affected_items_are_accepted(self):
        action = self.svc.approvals.propose(
            self.cid, None, "CREATE_CHANGE_ORDER", payload(self.cid, sorted(self.full)), "t"
        )
        self.assertEqual(action["status"], "proposed")  # a proposal, never approved or executed
        self.assertEqual(action["execution"], None)

    def test_acceptance_does_not_depend_on_a_depth_the_agent_asked_for(self):
        reg = build_registry(self.svc.settings)
        with self.svc.db.connect("reader") as r:
            ctx = ToolContext(
                r, self.svc.settings, self.svc.get_change(self.cid), approvals=self.svc.approvals
            )
            ok, data, _ = reg.call_with_retry(
                "get_bom_impact", {"component_id": "CMP-104", "depth_limit": 2}, ctx
            )
            self.assertTrue(ok and data["truncated"])  # the agent looked shallowly...
            ok, res, _ = reg.call_with_retry(
                "draft_change_request",
                {
                    "action_type": "CREATE_CHANGE_ORDER",
                    "component_id": "CMP-104",
                    "replacement_component_id": "CMP-109",
                    "disposition": "substitute_candidate_review",
                    "affected_assemblies": sorted(self.full),
                },
                ctx,
            )
        self.assertTrue(ok, res)  # ...but validation used the authoritative traversal

    def test_unrelated_and_nonexistent_items_are_still_rejected_not_filtered(self):
        for bad in ("PRD-CH10", "ASM-DSP1", "ASM-NOPE", "CMP-210"):
            with self.subTest(bad=bad), self.assertRaises(UnsafeProposal) as cm:
                self.svc.approvals.propose(
                    self.cid, None, "CREATE_CHANGE_ORDER", payload(self.cid, sorted(self.full) + [bad]), "t"
                )
            self.assertIn(bad, str(cm.exception))
        self.assertEqual(
            self.svc.approvals.list_actions(self.cid), []
        )  # nothing was created from a partly-valid list

    def test_metrics_use_the_authoritative_depth_and_are_complete(self):
        with self.svc.db.connect("reader") as r:
            m = metrics.impact_metrics(r, "CMP-104", None, "EU", None, None, AS_OF)
        self.assertEqual(set(m["affected_ids"]), self.full)
        self.assertTrue(m["traversal"]["complete"])
        self.assertEqual(m["affected_count"]["total"], len(self.full))
        self.assertEqual(
            (m["exposure"]["units"], m["shortage_units"]), (3600, 2200)
        )  # same as the shallow BOM

    def test_the_model_cannot_choose_the_metrics_depth(self):
        reg = build_registry(self.svc.settings)
        with self.svc.db.connect("reader") as r:
            ctx = ToolContext(
                r, self.svc.settings, self.svc.get_change(self.cid), approvals=self.svc.approvals
            )
            ok, err, _ = reg.call_with_retry(
                "calculate_impact_metrics", {"component_id": "CMP-104", "depth_limit": 2}, ctx
            )
        self.assertFalse(ok)
        self.assertEqual(err["error"]["kind"], "invalid_input")


class TruncationFailsClosedTests(unittest.TestCase):
    def setUp(self):
        self.svc = make_service(deep_seed(9))  # depth 13: beyond even the maximum
        self.cid = submit(self.svc)["change_id"]

    def test_truncation_is_reported_with_its_reason(self):
        with self.svc.db.connect("reader") as r:
            res = where_used(r, "CMP-104", 50)  # asking for more than the maximum is clamped, not honoured
        self.assertEqual(res["depth_limit"], MAX_DEPTH)
        self.assertTrue(res["truncated"])
        self.assertEqual(res["truncation_reasons"], ["depth_limit"])

    def test_metrics_never_present_a_lower_bound_as_complete(self):
        with self.svc.db.connect("reader") as r:
            m = metrics.impact_metrics(r, "CMP-104", None, "EU", None, None, AS_OF)
        self.assertFalse(m["traversal"]["complete"])
        self.assertEqual(m["exposure"]["status"], "partial")
        self.assertTrue(m["exposure"]["incomplete_traversal"])

    def test_no_change_order_can_be_drafted_on_an_incomplete_traversal(self):
        for ids in ([], ["ASM-MCB1"]):  # even a subset of valid IDs, even an empty list
            with self.subTest(ids=ids), self.assertRaises(UnsafeProposal) as cm:
                self.svc.approvals.propose(self.cid, None, "CREATE_CHANGE_ORDER", payload(self.cid, ids), "t")
            self.assertIn("incomplete", str(cm.exception))
        self.assertEqual(self.svc.approvals.list_actions(self.cid), [])

    def test_a_recommendation_cannot_rest_on_an_incomplete_traversal(self):
        from changeguard.agent.report import enforce_constraints

        steps = []
        reg = build_registry(self.svc.settings)
        with self.svc.db.connect("reader") as r:
            ctx = ToolContext(
                r, self.svc.settings, self.svc.get_change(self.cid), approvals=self.svc.approvals
            )
            for args in ({"component_id": "CMP-104", "candidate_component_id": "CMP-109"},):
                ok, data, _ = reg.call_with_retry("calculate_impact_metrics", args, ctx)
                steps.append(
                    {
                        "idx": len(steps) + 1,
                        "kind": "tool",
                        "name": "calculate_impact_metrics",
                        "status": "ok",
                        "output": data,
                    }
                )
        rep = {"outcome": "recommendation", "recommended_component_id": "CMP-109", "option_assessments": []}
        self.assertTrue(any("incomplete" in v for v in enforce_constraints(rep, steps, "CMP-104")))


class BoundedWorkTests(unittest.TestCase):
    def test_exploding_bom_is_capped_quickly_and_flagged(self):
        seed = build_seed()
        layers = 11
        for k in range(1, layers + 1):
            for j in "ABC":
                seed.components.append(
                    {
                        "component_id": f"ASM-L{k}{j}",
                        "description": "layer",
                        "kind": "assembly",
                        "lifecycle_status": "active",
                        "criticality": None,
                    }
                )
        for j in "ABC":
            seed.bom.append({"parent_id": f"ASM-L1{j}", "child_id": "CMP-104", "qty_per": 1})
        for k in range(1, layers):
            for j in "ABC":
                for j2 in "ABC":
                    seed.bom.append(
                        {"parent_id": f"ASM-L{k + 1}{j2}", "child_id": f"ASM-L{k}{j}", "qty_per": 1}
                    )
        svc = make_service(seed)
        t0 = time.perf_counter()
        with svc.db.connect("reader") as r:
            res = authoritative_where_used(r, "CMP-104")
        self.assertLess(time.perf_counter() - t0, 5.0)
        self.assertTrue(res["truncated"])
        self.assertIn("path_cap", res["truncation_reasons"])
        cid = submit(svc)["change_id"]
        with self.assertRaises(UnsafeProposal):
            svc.approvals.propose(cid, None, "CREATE_CHANGE_ORDER", payload(cid, []), "t")


class CycleTests(unittest.TestCase):
    def setUp(self):
        seed = build_seed()
        seed.bom.append(
            {"parent_id": "CMP-104", "child_id": "PRD-EB100", "qty_per": 1}
        )  # PRD-EB100 -> ... -> CMP-104 -> PRD-EB100
        self.svc = make_service(seed)
        self.cid = submit(self.svc)["change_id"]

    def test_cycle_terminates_is_flagged_and_is_not_truncation(self):
        with self.svc.db.connect("reader") as r:
            res = authoritative_where_used(r, "CMP-104")
        self.assertTrue(any(i["code"] == "cycle_detected" for i in res["issues"]))
        self.assertFalse(res["truncated"])
        self.assertEqual(len(res["affected_ids"]), 7)  # the cycle adds nothing that is not a real ancestor

    def test_cycle_cannot_smuggle_in_unrelated_ids(self):
        ok_ids = ["ASM-DRV1", "ASM-MCB1", "PRD-EB100"]
        self.assertEqual(
            self.svc.approvals.propose(self.cid, None, "CREATE_CHANGE_ORDER", payload(self.cid, ok_ids), "t")[
                "status"
            ],
            "proposed",
        )
        with self.assertRaises(
            UnsafeProposal
        ) as cm:  # same eligible replacement: the unrelated ID is the ONLY defect
            self.svc.approvals.propose(
                self.cid, None, "CREATE_CHANGE_ORDER", payload(self.cid, ok_ids + ["PRD-CH10"]), "t"
            )
        self.assertIn("PRD-CH10", str(cm.exception))
        self.assertIn("affected_assemblies", str(cm.exception))

    def test_clamp_rejects_nonsense_depths(self):
        with self.svc.db.connect("reader") as r:
            for bad in (0, -1, True, "8"):
                with self.subTest(bad=bad), self.assertRaises(ToolError):
                    bom.where_used(r, "CMP-104", bad)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
