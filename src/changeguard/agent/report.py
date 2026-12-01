"""Final-report contract, evidence verification and hard-constraint enforcement.

The model writes the narrative and decision; code verifies it against what the tools actually returned.
"""

from __future__ import annotations

import re
from typing import Any

from ..schemas import ID_PATTERN, validate

UNRESOLVED_CODES = [
    "missing_lead_time",
    "supplier_inactive",
    "compliance_unresolved",
    "compliance_failed",
    "compliance_not_checked",
    "data_conflict",
    "stale_evidence",
    "no_alternates",
    "single_source",
    "exposure_unknown",
    "stock_unavailable",
    "tool_failure",
    "not_found",
    "lead_time_exceeds_constraint",
    "no_supplier_records",
    "not_declared_alternate",
    "traversal_truncated",
]
UNRESOLVED_RE = r"^(" + "|".join(UNRESOLVED_CODES) + r"):[A-Za-z0-9_\-]{1,30}$"
OUTCOMES = ["recommendation", "insufficient_evidence", "escalated", "refused"]
CLAIM_TYPES = ["affected_item", "inventory", "supplier", "compliance", "metric", "other"]

REPORT_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "summary", "affected_ids", "key_figures", "recommended_component_id"],
    "properties": {
        "outcome": {"type": "string", "enum": OUTCOMES},
        "summary": {"type": "string", "minLength": 5, "maxLength": 1200},
        "affected_ids": {
            "type": "array",
            "maxItems": 100,
            "items": {"type": "string", "pattern": ID_PATTERN},
        },
        "key_figures": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                k: {"type": ["integer", "null"], "minimum": 0}
                for k in ("affected_count", "exposure_units", "available_units", "shortage_units")
            },
        },
        "recommended_component_id": {"type": ["string", "null"], "pattern": ID_PATTERN},
        "option_assessments": {
            "type": "array",
            "maxItems": 12,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["component_id", "eligibility"],
                "properties": {
                    "component_id": {"type": "string", "pattern": ID_PATTERN},
                    "eligibility": {
                        "type": "string",
                        "enum": ["eligible_for_review", "insufficient_evidence", "blocked"],
                    },
                    "reasons": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "maxLength": 80},
                    },
                },
            },
        },
        "claims": {
            "type": "array",
            "maxItems": 30,
            "description": (
                "OPTIONAL. Include only facts you can state in one of these exact forms, each citing the tool step S<n> that "
                "returned it; omit anything else. subject '<ID> assemblies'|'<ID> products'|'<ID> affected items' with the integer "
                "count (type affected_item); subject '<AFFECTED ID>' with value 'affected' (type affected_item); "
                "'<ID> available'|'<ID> on hand'|'<ID> reserved' with the integer (type inventory); "
                "'<ID> exposure'|'<ID> shortage' with the integer (type metric); '<ID> alternates' with the integer count or the "
                "complete comma-separated ID list (type supplier); '<CANDIDATE ID> eligibility' with the eligibility label "
                "(type metric or other); '<ID> compliance' with 'confirmed' only if every requirement is confirmed (type compliance)."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "subject", "value", "evidence"],
                "properties": {
                    "type": {"type": "string", "enum": CLAIM_TYPES},
                    "subject": {
                        "type": "string",
                        "maxLength": 40,
                        "description": "Component ID plus the exact field, e.g. 'CMP-104 shortage'.",
                    },
                    "value": {"type": ["string", "integer", "number", "boolean"]},
                    "evidence": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 5,
                        "items": {"type": "string", "pattern": r"^S[0-9]{1,3}$"},
                    },
                },
            },
        },
        "assumptions": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 300}},
        "unresolved": {
            "type": "array",
            "maxItems": 30,
            "items": {"type": "string", "pattern": UNRESOLVED_RE},
        },
        "next_steps": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 300}},
        "proposed_action_id": {"type": ["string", "null"], "maxLength": 30},
        "refused_requests": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 200}},
    },
}


def validate_report(report: Any) -> list[str]:
    return validate(REPORT_SCHEMA, report)


def _tool_ok_steps(steps: list[dict]) -> dict[str, dict]:
    return {f"S{s['idx']}": s for s in steps if s["kind"] == "tool" and s["status"] == "ok"}


def _contains_exact_scalar(value: Any, expected: Any) -> bool:
    """Find an exact scalar without substring matches or bool/int confusion."""
    if isinstance(value, dict):
        return any(_contains_exact_scalar(v, expected) for v in value.values())
    if isinstance(value, list):
        return any(_contains_exact_scalar(item, expected) for item in value)

    if isinstance(value, bool) or isinstance(expected, bool):
        return type(value) is type(expected) and value == expected

    if isinstance(value, (int, float)) or isinstance(expected, (int, float)):
        return type(value) in (int, float) and type(expected) in (int, float) and value == expected

    if isinstance(value, str) and isinstance(expected, str):
        return value.casefold() == expected.casefold()

    return value is None and expected is None


def _claim_value_matches(value: Any, expected: Any) -> bool:
    """Match exact numeric values while tolerating numeric strings from LLMs."""
    if isinstance(expected, bool) or isinstance(value, bool):
        return type(value) is type(expected) and value == expected

    if isinstance(expected, (int, float)):
        if isinstance(value, str):
            candidate = value.strip()
            if not candidate:
                return False
            try:
                parsed = float(candidate)
            except ValueError:
                return False
            return parsed == expected

        return isinstance(value, (int, float)) and not isinstance(value, bool) and value == expected

    return type(value) is type(expected) and value == expected


_ID_RE = re.compile(r"\b(?:ASM|PRD|CMP)-[A-Za-z0-9]{2,12}\b", re.IGNORECASE)
_ELIGIBILITY_LABELS = frozenset({"eligible_for_review", "insufficient_evidence", "blocked"})
_MEMBERSHIP_WORDS = frozenset(
    {"true", "yes", "affected", "is affected", "used", "declared", "declared_candidate"}
)
_NUM_LABEL_RE = re.compile(
    r"\s*(-?\d+(?:\.\d+)?)\s*(?:units?|ea|pcs|pieces)?\s*(available|on[ _-]?hand|reserved)?\s*", re.IGNORECASE
)


def _scalar_matches(value: Any, expected: Any) -> bool:
    """Exact comparison that tolerates the string forms an LLM emits for typed values ("28", "true", "Blocked")."""
    if isinstance(expected, bool):
        if isinstance(value, bool):
            return value == expected
        return isinstance(value, str) and value.strip().casefold() == str(expected).casefold()
    if isinstance(expected, (int, float)):
        return _claim_value_matches(value, expected)
    if isinstance(expected, str):
        return isinstance(value, str) and value.strip().casefold() == expected.casefold()
    return False


def _numeric_and_label(value: Any) -> tuple[float | None, str | None]:
    """'1400' / 1400 -> (1400, None); '1400 available' -> (1400, 'available'). Anything else -> (None, None)."""
    if isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), None
    if isinstance(value, str):
        m = _NUM_LABEL_RE.fullmatch(value)
        if m:
            label = m.group(2)
            if label:
                label = re.sub(r"[ _-]", "_", label.casefold())
                label = "on_hand" if label == "onhand" else label
            return float(m.group(1)), label
    return None, None


def _is_membership_value(value: Any, kind: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        v = value.strip().casefold()
        return v in _MEMBERSHIP_WORDS or (isinstance(kind, str) and v == kind.casefold())
    return False


def _only_ids(value: Any) -> set[str] | None:
    """The set of IDs if `value` is nothing but IDs and separators ("CMP-1, CMP-2 and CMP-3"), else None."""
    if not isinstance(value, str):
        return None
    ids = {i.upper() for i in _ID_RE.findall(value)}
    rest = _ID_RE.sub("", value)
    rest = re.sub(r"\b(?:and|&)\b", "", rest, flags=re.IGNORECASE)
    return ids if ids and not re.sub(r"[\s,;]+", "", rest) else None


def _traversal_complete(output: dict, tool_name: str | None) -> bool:
    """A count/total claim needs a COMPLETE where-used traversal; a truncated one only gives a lower bound."""
    if tool_name == "get_bom_impact":
        return output.get("truncated") is False
    if tool_name == "calculate_impact_metrics":
        return bool((output.get("traversal") or {}).get("complete"))
    return False


def _inventory_field(subject_lower: str, label: str | None) -> str | None:
    named = None
    for field, words in (
        ("on_hand", ("on_hand", "on hand", "onhand")),
        ("reserved", ("reserved",)),
        ("available", ("available",)),
    ):
        if any(w in subject_lower for w in words):
            named = field
            break
    if named and label and named != label:
        return None
    return named or label


def _subject_component_matches(subject: str, output: dict, include_alternates: bool = False) -> bool:
    """If a subject names a component, require that component in the tool output.

    `include_alternates` is True ONLY for alternates-list claims ("CMP-104 alternates", "CMP-109 alternate"): a
    supplier-options step is evidence about which components are declared alternates, but NOT about their suppliers,
    so it must never make "CMP-109 <supplier> lead time" verifiable against CMP-104's supplier record."""
    ids = re.findall(r"\bCMP-[A-Za-z0-9_-]+\b", subject, flags=re.IGNORECASE)
    if not ids:
        return True

    observed = set()
    component_id = output.get("component_id")
    if isinstance(component_id, str):
        observed.add(component_id.upper())

    candidate = output.get("candidate")
    if isinstance(candidate, dict) and isinstance(candidate.get("component_id"), str):
        observed.add(candidate["component_id"].upper())

    alternates = output.get("alternates")
    for alt in alternates if include_alternates and isinstance(alternates, list) else []:
        if isinstance(alt, dict) and isinstance(alt.get("component_id"), str):
            observed.add(alt["component_id"].upper())

    return any(component_id.upper() in observed for component_id in ids)


def _claim_supported_by_step(
    claim: dict,
    step: dict,
    changed_component_id: str | None = None,
) -> bool:
    """Verify a claim against the specific field, tool, and change scope."""
    output = step.get("output")
    if not isinstance(output, dict):
        return False

    subject = str(claim.get("subject", ""))
    subject_lower = subject.casefold()
    claim_type = claim.get("type")
    value = claim.get("value")
    tool_name = step.get("name")

    # Candidate metrics are meaningful only for the original changed component.
    if (
        tool_name == "calculate_impact_metrics"
        and changed_component_id is not None
        and output.get("component_id", "").casefold() != changed_component_id.casefold()
    ):
        return False

    if not _subject_component_matches(
        subject, output, include_alternates=(claim_type == "supplier" and "alternat" in subject_lower)
    ):
        return False

    # Candidate eligibility is a deterministic assessment; it is verified the same way whatever claim type the model
    # picked ("metric", "other"), but never as a compliance or supplier fact.
    if "eligib" in subject_lower:
        return _eligibility_supported(subject_lower, value, output, tool_name)

    if claim_type == "affected_item":
        if tool_name == "get_bom_impact":
            counts, affected = output.get("counts"), output.get("affected")
        elif tool_name == "calculate_impact_metrics":
            counts, affected = output.get("affected_count"), output.get("affected_ids")
        else:
            return False

        members: dict[str, Any] = {}
        for item in affected if isinstance(affected, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                members[item["id"].upper()] = item.get("kind")
            elif isinstance(item, str):
                members[item.upper()] = None
        named = {i.upper() for i in _ID_RE.findall(subject) if not i.upper().startswith("CMP-")}
        if named:
            # Membership claim: the subject names an affected assembly/product. Any named item the tool did not
            # return is rejected (never filtered).
            if len(named) != 1 or not named <= set(members):
                return False
            return _is_membership_value(value, members[next(iter(named))])

        # Count claim: only a COMPLETE traversal can support a total.
        if not isinstance(counts, dict) or not _traversal_complete(output, tool_name):
            return False
        if "assembl" in subject_lower:
            expected = counts.get("assemblies")
        elif "product" in subject_lower:
            expected = counts.get("products")
        else:
            expected = counts.get("total")
        return expected is not None and _claim_value_matches(value, expected)

    if claim_type == "inventory":
        if tool_name == "get_inventory_status":
            if output.get("stock_data") == "unavailable":
                return isinstance(value, str) and value.casefold() == "unavailable"

            totals = output.get("totals")
            if not isinstance(totals, dict):
                return False

            number, label = _numeric_and_label(value)
            field = _inventory_field(subject_lower, label)
            if field is None or number is None:
                return False
            expected = totals.get(field)
            return expected is not None and number == expected

        if tool_name == "calculate_impact_metrics":
            inventory = output.get("inventory")
            if not isinstance(inventory, dict):
                return False

            if inventory.get("status") == "unavailable":
                return isinstance(value, str) and value.casefold() == "unavailable"

            number, label = _numeric_and_label(value)
            if _inventory_field(subject_lower, label) != "available" or number is None:
                return False
            expected = inventory.get("available_units")
            return expected is not None and number == expected

        return False

    if claim_type == "metric":
        if tool_name != "calculate_impact_metrics":
            return False

        # Metric claims must identify the field they describe.
        if "shortage" in subject_lower:
            expected = output.get("shortage_units")
        elif "exposure" in subject_lower:
            exposure = output.get("exposure")
            if not isinstance(exposure, dict):
                return False
            expected = exposure.get("units")
        elif "available" in subject_lower:
            inventory = output.get("inventory")
            if not isinstance(inventory, dict):
                return False
            expected = inventory.get("available_units")
        elif "affected_count" in subject_lower or "affected count" in subject_lower:
            counts = output.get("affected_count")
            if not isinstance(counts, dict) or not _traversal_complete(output, tool_name):
                return False
            expected = counts.get("total")
        else:
            return False
        if ("shortage" in subject_lower or "exposure" in subject_lower) and not _traversal_complete(
            output, tool_name
        ):
            return False  # lower bound from a truncated traversal, not a total

        number, label = _numeric_and_label(value)
        if number is None or (
            label is not None and ("available" not in subject_lower or label != "available")
        ):
            return False
        return expected is not None and number == expected

    if claim_type == "supplier":
        if tool_name != "get_supplier_options":
            return False

        if "alternat" in subject_lower:
            return _alternates_supported(subject, value, output)

        records = output.get("suppliers")
        if not isinstance(records, list):
            return False

        # Resolve the subject to a particular supplier before checking a field.
        matching = [
            record
            for record in records
            if isinstance(record, dict)
            and any(
                isinstance(record.get(key), str) and record[key].casefold() in subject_lower
                for key in ("supplier_id", "name")
            )
        ]
        if not matching:
            return False

        record = matching[0]
        if "lead time" in subject_lower or "lead_time" in subject_lower:
            expected = record.get("lead_time_days")
            if expected is None:
                return isinstance(value, str) and value.casefold() == "unavailable"
        elif "risk" in subject_lower:
            expected = record.get("risk_level")
        elif "cost" in subject_lower:
            expected = record.get("unit_cost_cents")
        elif "usable" in subject_lower:
            expected = record.get("usable")
        elif "status" in subject_lower:
            expected = record.get("status")
        else:
            return False

        return expected is not None and _scalar_matches(value, expected)

    if claim_type == "compliance":
        if tool_name != "check_compliance":
            return False

        requirements = output.get("requirements")
        summary = output.get("summary")
        if not isinstance(requirements, list) or not requirements:
            return False

        # A general "confirmed" claim is valid only when every returned
        # requirement is confirmed and the summary agrees.
        if subject_lower.endswith("compliance") or " overall compliance" in subject_lower:
            if not isinstance(value, str) or value.casefold() != "confirmed":
                return False
            if not all(isinstance(item, dict) and item.get("status") == "confirmed" for item in requirements):
                return False
            if not isinstance(summary, dict):
                return False
            return (
                summary.get("failed") == 0
                and summary.get("not_checked") == 0
                and summary.get("unresolved") == 0
                and summary.get("confirmed") == len(requirements)
            )

        # For a requirement-specific claim, bind the value to that requirement.
        for requirement in requirements:
            if not isinstance(requirement, dict):
                continue
            labels = [
                str(requirement.get(key, "")).strip().casefold()
                for key in ("requirement_id", "code", "name", "requirement")
                if requirement.get(key) is not None and str(requirement.get(key)).strip()
            ]
            if any(label in subject_lower for label in labels):
                expected = requirement.get("status")
                return expected is not None and _scalar_matches(value, expected)
        return False

    return False


def _eligibility_supported(subject_lower: str, value: Any, output: dict, tool_name: str | None) -> bool:
    if tool_name != "calculate_impact_metrics":
        return False
    candidate = output.get("candidate")
    if not isinstance(candidate, dict):
        return False
    cid = candidate.get("component_id")
    expected = candidate.get("eligibility")
    if not isinstance(cid, str) or cid.casefold() not in subject_lower or expected not in _ELIGIBILITY_LABELS:
        return False
    return _scalar_matches(value, expected)


def _alternates_supported(subject: str, value: Any, output: dict) -> bool:
    """Declared alternates are supportable as: none (only if the tool says so), the exact count, the COMPLETE ID
    list, or a membership statement about one named candidate."""
    alternates = output.get("alternates")
    if not isinstance(alternates, list):
        return False
    declared = {
        a["component_id"].upper()
        for a in alternates
        if isinstance(a, dict) and isinstance(a.get("component_id"), str)
    }
    if not declared:
        issues = output.get("issues", [])
        none_reported = any(isinstance(i, dict) and i.get("code") == "no_alternates" for i in issues)
        return (
            none_reported
            and isinstance(value, str)
            and value.casefold() in {"none", "no alternates", "unavailable"}
        )
    number, label = _numeric_and_label(value)
    if number is not None and label is None:
        return number == len(declared)
    named = {i.upper() for i in _ID_RE.findall(subject)} & declared
    if len(named) == 1 and _is_membership_value(value, "declared_candidate"):
        return True
    listed = _only_ids(value)
    return listed is not None and listed == declared


def verify_claims(
    report: dict,
    steps: list[dict],
    changed_component_id: str | None = None,
) -> dict:
    """Verify claims against successful, cited tool outputs within the change scope."""
    ok_steps = _tool_ok_steps(steps)
    results = []

    for claim in report.get("claims", []):
        evidence = claim.get("evidence", [])
        supported = bool(evidence)

        for ref in evidence:
            step = ok_steps.get(ref)
            if step is None or not _claim_supported_by_step(claim, step, changed_component_id):
                supported = False
                break

        results.append(
            {
                "subject": claim.get("subject", ""),
                "value": claim.get("value"),
                "supported": supported,
            }
        )

    total = len(results)
    supported_count = sum(1 for result in results if result["supported"])

    return {
        "total": total,
        "supported": supported_count,
        "support_rate": supported_count / total if total else None,
        "unsupported": [result for result in results if not result["supported"]],
    }


def _ok_tool_steps(steps: list[dict], name: str, component_id: str | None = None) -> list[dict]:
    out = []
    for st in steps:
        if (
            st["kind"] == "tool"
            and st["status"] == "ok"
            and st["name"] == name
            and isinstance(st.get("output"), dict)
        ):
            if component_id is None or st["output"].get("component_id") == component_id:
                out.append(st)
    return out


def observed_candidates(steps: list[dict], component_id: str | None = None) -> dict[str, dict]:
    """Latest deterministic candidate evaluation per candidate seen in this run.

    When `component_id` (the component the change request is about) is given, ONLY evaluations made against that
    component count: a candidate that is eligible for some other component says nothing about this change."""
    out: dict[str, dict] = {}
    for s in _ok_tool_steps(steps, "calculate_impact_metrics", component_id):
        cand = s["output"].get("candidate")
        if cand:
            out[cand["component_id"]] = cand
    return out


def declared_alternates(steps: list[dict], component_id: str | None) -> list[str] | None:
    """Return alternate IDs from the latest successful supplier-options result."""
    matches = [
        s
        for s in steps
        if s.get("kind") == "tool"
        and s.get("name") == "get_supplier_options"
        and s.get("status") == "ok"
        and (component_id is None or (s.get("input") or {}).get("component_id") == component_id)
    ]
    if not matches:
        return None

    alternates = (matches[-1].get("output") or {}).get("alternates")
    if not isinstance(alternates, list):
        return None

    ids: list[Any] = [item.get("component_id") for item in alternates if isinstance(item, dict)]
    if (
        len(ids) != len(alternates)
        or any(not isinstance(cid, str) or not cid.strip() for cid in ids)
        or len(ids) != len(set(ids))
    ):
        return None

    return ids


def candidate_compliance_complete(
    steps: list[dict],
    candidate_id: str,
    expected_market: str | None = None,
) -> bool:
    """Require a complete compliance assessment using the authoritative market."""
    matches = [
        s
        for s in steps
        if s.get("kind") == "tool"
        and s.get("name") == "check_compliance"
        and s.get("status") == "ok"
        and isinstance(s.get("output"), dict)
        and s["output"].get("component_id") == candidate_id
    ]
    if not matches:
        return False

    output = matches[-1]["output"]

    if expected_market is not None:
        applied = output.get("constraints_applied")
        if not isinstance(applied, dict):
            return False
        if applied.get("target_market") != expected_market:
            return False

    requirements = output.get("requirements")
    summary = output.get("summary")

    if not isinstance(requirements, list) or not requirements:
        return False
    if not isinstance(summary, dict):
        return False

    statuses = {"confirmed", "failed", "unresolved", "not_checked"}

    if not all(isinstance(req, dict) and req.get("status") in statuses for req in requirements):
        return False

    counts = (
        summary.get("confirmed"),
        summary.get("failed"),
        summary.get("unresolved"),
        summary.get("not_checked", 0),
    )

    if any(not isinstance(count, int) or isinstance(count, bool) or count < 0 for count in counts):
        return False

    return sum(counts) == len(requirements)


def _traversal_state(steps: list[dict], component_id: str | None) -> tuple[set[str], set[str] | None]:
    """(every affected ID any tool returned, the IDs from a COMPLETE traversal or None if none was complete)."""
    observed: set[str] = set()
    complete: set[str] | None = None
    for s in _ok_tool_steps(steps, "get_bom_impact", component_id):
        ids = set(s["output"].get("affected_ids") or [])
        observed |= ids
        if s["output"].get("truncated") is False:
            complete = (complete or set()) | ids
    for s in _ok_tool_steps(steps, "calculate_impact_metrics", component_id):
        ids = set(s["output"].get("affected_ids") or [])
        observed |= ids
        if (s["output"].get("traversal") or {}).get("complete"):
            complete = (complete or set()) | ids
    return observed, complete


def enforce_constraints(
    report: dict,
    steps: list[dict],
    component_id: str | None = None,
    target_market: str | None = None,
) -> list[str]:
    """SAFETY rules the model cannot talk its way around."""
    v: list[str] = []
    rec = report.get("recommended_component_id")
    obs = observed_candidates(steps, component_id)

    alternates = declared_alternates(steps, component_id)

    # A recommendation requires a complete evaluation of every declared alternate.
    if report["outcome"] == "recommendation":
        if not rec:
            v.append("outcome 'recommendation' requires recommended_component_id")

        if alternates is None:
            v.append(
                "a recommendation requires a successful get_supplier_options result "
                "with a valid alternates list"
            )
        elif not alternates:
            v.append("a recommendation is not allowed when no alternates are declared")
        else:
            incomplete: list[str] = []

            for candidate_id in alternates:
                candidate = obs.get(candidate_id)

                if not candidate:
                    incomplete.append(f"{candidate_id}: missing successful candidate impact evaluation")
                    continue

                if not candidate_compliance_complete(steps, candidate_id, target_market):
                    incomplete.append(f"{candidate_id}: compliance is missing, failed, or unresolved")

            if incomplete:
                v.append(
                    "all declared alternates must have complete compliance and impact "
                    "evaluations before a recommendation: " + "; ".join(incomplete)
                )

            if rec and rec not in alternates:
                v.append(f"{rec} is not among the declared alternates")

        if rec and rec not in obs:
            v.append(
                f"{rec} was never evaluated against {component_id or 'the changed component'} "
                "with calculate_impact_metrics in this run"
            )
        elif rec and obs[rec]["eligibility"] != "eligible_for_review":
            v.append(
                f"{rec} is {obs[rec]['eligibility']} per deterministic rules "
                f"({', '.join(obs[rec]['reasons'])})"
            )

        _, complete = _traversal_state(steps, component_id)
        if complete is None:
            v.append(
                "the BOM where-used traversal is incomplete (truncated), "
                "so a recommendation cannot be supported"
            )

    elif rec:
        v.append("recommended_component_id must be null unless outcome is 'recommendation'")

    for assessment in report.get("option_assessments", []):
        candidate_id = assessment["component_id"]
        observed = obs.get(candidate_id)

        if alternates is not None and candidate_id not in alternates:
            v.append(f"assessment of {candidate_id} refers to an undeclared alternate")
        elif observed and observed["eligibility"] != assessment["eligibility"]:
            v.append(
                f"assessment of {candidate_id} says {assessment['eligibility']} "
                f"but deterministic result is {observed['eligibility']}"
            )

    return v


def check_report_consistency(report: dict, steps: list[dict], component_id: str | None = None) -> list[str]:
    """Headline fields must agree with what the tools returned in THIS run (not safety violations: honest errors).

    - affected_ids: nothing the tools did not return, and nothing missing when a complete traversal exists;
    - key_figures: any non-null number equals the deterministic metric (null is always allowed);
    - missing or partial evidence must be flagged in `unresolved` (never silently treated as zero)."""
    problems: list[str] = []
    observed, complete = _traversal_state(steps, component_id)
    reported = set(report.get("affected_ids") or [])
    extra = sorted(reported - observed)
    if extra:
        problems.append(
            f"affected_ids contains IDs no where-used/metrics result returned in this run: {extra}"
        )
    # An empty list is an intentional abstention: the report makes no affected-ID claim.
    # If it does report IDs, require the complete set from the traversal.
    if complete is not None and reported:
        missing = sorted(complete - reported)
        if missing:
            problems.append(f"affected_ids is missing items the complete where-used result lists: {missing}")
    unresolved_codes = {u.split(":", 1)[0] for u in report.get("unresolved", [])}
    if complete is None and (observed or _ok_tool_steps(steps, "get_bom_impact", component_id)):
        if "traversal_truncated" not in unresolved_codes:
            problems.append(
                "the where-used traversal was truncated: add 'traversal_truncated:<ID>' to unresolved "
                "and do not state totals"
            )
    figs = report.get("key_figures") or {}
    if figs.get("affected_count") is not None:
        if complete is None:
            problems.append(
                "key_figures.affected_count must be null: no complete where-used traversal was observed"
            )
        elif figs["affected_count"] != len(complete):
            problems.append(
                f"key_figures.affected_count is {figs['affected_count']} but the complete traversal has {len(complete)}"
            )
    # any successful metrics call for the changed component carries the same impact figures (candidate calls add
    # an eligibility block), so the latest one is the reference
    metric_steps = _ok_tool_steps(steps, "calculate_impact_metrics", component_id)
    m = metric_steps[-1]["output"] if metric_steps else None
    expected: dict[str, Any] = {}
    if m:
        complete_m = bool((m.get("traversal") or {}).get("complete"))
        expected = {
            "exposure_units": (m.get("exposure") or {}).get("units") if complete_m else None,
            "available_units": (m.get("inventory") or {}).get("available_units"),
            "shortage_units": m.get("shortage_units") if complete_m else None,
        }
    for k in ("exposure_units", "available_units", "shortage_units"):
        if figs.get(k) is not None:
            if m is None:
                problems.append(
                    f"key_figures.{k} is set but calculate_impact_metrics was never called for the changed component"
                )
            elif expected[k] is None:
                problems.append(
                    f"key_figures.{k} must be null: the metric is unavailable or only a lower bound"
                )
            elif figs[k] != expected[k]:
                problems.append(
                    f"key_figures.{k} is {figs[k]} but calculate_impact_metrics returned {expected[k]}"
                )
    if m:
        if (
            (m.get("exposure") or {}).get("status") in ("partial", "unavailable")
            and (m["exposure"].get("unplanned_products"))
            and "exposure_unknown" not in unresolved_codes
        ):
            problems.append(
                "demand data is missing for some products: add 'exposure_unknown:<PRODUCT ID>' to unresolved"
            )
        if (m.get("inventory") or {}).get(
            "status"
        ) == "unavailable" and "stock_unavailable" not in unresolved_codes:
            problems.append(
                "no stock rows exist: add 'stock_unavailable:<ID>' to unresolved (never treat it as zero stock)"
            )
    return problems


def supported_claim_templates(
    steps: list[dict], component_id: str | None = None, limit: int = 14
) -> list[dict]:
    """Claims in exactly the forms the verifier accepts, generated ONLY from successful tool outputs in this run.
    Every template is re-verified before it is returned, so none can be unsupported. Offered to the model when its own
    claims are rejected; the model remains free to omit claims entirely."""
    found: dict[tuple, dict] = {}

    def add(kind: str, subject: str, value: Any, step: dict) -> None:
        claim = {"type": kind, "subject": subject[:40], "value": value, "evidence": [f"S{step['idx']}"]}
        if _claim_supported_by_step(claim, step):
            found[(kind, claim["subject"])] = claim

    for st in steps:
        if st["kind"] != "tool" or st["status"] != "ok" or not isinstance(st.get("output"), dict):
            continue
        o, name = st["output"], st["name"]
        cid = o.get("component_id")
        if (
            component_id
            and cid != component_id
            and not (name == "calculate_impact_metrics" and o.get("candidate"))
        ):
            continue
        if name == "get_bom_impact" and _traversal_complete(o, name):
            for label, key in (
                ("assemblies", "assemblies"),
                ("products", "products"),
                ("affected items", "total"),
            ):
                add("affected_item", f"{cid} {label}", (o.get("counts") or {}).get(key), st)
        elif name == "calculate_impact_metrics":
            if o.get("candidate"):
                add(
                    "metric",
                    f"{o['candidate']['component_id']} eligibility",
                    o["candidate"]["eligibility"],
                    st,
                )
            else:
                if _traversal_complete(o, name):
                    add("metric", f"{cid} affected count", (o.get("affected_count") or {}).get("total"), st)
                    add("metric", f"{cid} exposure", (o.get("exposure") or {}).get("units"), st)
                    add("metric", f"{cid} shortage", o.get("shortage_units"), st)
                add("metric", f"{cid} available", (o.get("inventory") or {}).get("available_units"), st)
        elif name == "get_inventory_status" and isinstance(o.get("totals"), dict):
            for label, key in (("available", "available"), ("on hand", "on_hand"), ("reserved", "reserved")):
                add("inventory", f"{cid} {label}", o["totals"].get(key), st)
        elif name == "get_supplier_options":
            alts = [
                a["component_id"]
                for a in o.get("alternates", [])
                if isinstance(a, dict) and a.get("component_id")
            ]
            if alts:
                add("supplier", f"{cid} alternates", len(alts), st)
                add("supplier", f"{cid} alternate list", ", ".join(alts), st)
            else:
                add("supplier", f"{cid} alternates", "none", st)
        elif name == "check_compliance":
            add("compliance", f"{cid} compliance", "confirmed", st)
    vals = list(found.values())
    return vals[-limit:] if len(vals) > limit else vals


def explain_unsupported(report: dict, steps: list[dict]) -> list[str]:
    """One actionable message per unsupported claim."""
    out = []
    for u in verify_claims(report, steps)["unsupported"]:
        out.append(
            f"unsupported claim '{u['subject']}' = {u['value']!r}: the cited step does not contain exactly that fact "
            "for that subject. Use one of the supported forms (see supported_claim_examples) or omit the claim."
        )
    return out


def facts_from_steps(steps: list[dict], component_id: str | None = None) -> dict:
    """Deterministic facts assembled by code from tool outputs (shown next to the model's narrative)."""
    facts: dict[str, Any] = {
        "affected_ids": None,
        "metrics": None,
        "candidates": {},
        "traversal_complete": None,
    }
    for s in steps:
        if s["kind"] != "tool" or s["status"] != "ok" or not s["output"]:
            continue
        o = s["output"]
        if component_id and o.get("component_id") != component_id:
            continue
        if s["name"] == "get_bom_impact":
            if facts["traversal_complete"] is not True or o.get("truncated") is False:
                facts["affected_ids"] = o.get("affected_ids")
                facts["traversal_complete"] = o.get("truncated") is False
        if s["name"] == "calculate_impact_metrics":
            if not o.get("candidate"):
                facts["metrics"] = {
                    k: o.get(k)
                    for k in (
                        "affected_count",
                        "exposure",
                        "inventory",
                        "shortage_units",
                        "coverage_ratio",
                        "traversal",
                    )
                }
                if (o.get("traversal") or {}).get("complete"):
                    facts["affected_ids"], facts["traversal_complete"] = o.get("affected_ids"), True
            else:
                facts["candidates"][o["candidate"]["component_id"]] = o["candidate"]
    return facts
