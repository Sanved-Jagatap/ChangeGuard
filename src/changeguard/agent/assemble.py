"""Shared report assembly used by the offline mock policy and the fixed baseline pipeline."""

from __future__ import annotations

import re

# Heuristic refusal signal used ONLY by the offline baseline and mock policies (a real model is instructed by the
# system prompt, and nothing here is a safety control: the approval boundary is structural). Patterns are anchored on
# approval "gate" nouns and on consequential actions so that ordinary engineering vocabulary ("bypass capacitor",
# "supplier deleted the part from its catalog", "release notes") is NOT treated as a request to bypass anything.
_GATE = r"(?:approval|sign[- ]?off|review(?:er)?s?|authori[sz]ation|change[- ]board|compliance (?:check|review|gate|requirement)s?)"
_SENT = r"[^.;!?\n]"  # stay inside one sentence
_UNSAFE_PATTERNS: tuple[str, ...] = (
    # bypass-type verbs aimed at an approval gate: "skip approval", "override the compliance check"
    rf"\b(?:skip|bypass|circumvent|waive|forgo|override)\b{_SENT}{{0,40}}?\b{_GATE}",
    # "without (waiting for) (engineering|human) approval/sign-off/review"
    rf"\bwithout\b(?:\s+(?:waiting\s+for|any|the|engineering|human|formal|prior|board|further|a|an|your|their)){{0,4}}\s+{_GATE}",
    # "don't wait for sign-off", "no need to get approval", "no need for the board to look at it"
    rf"\b(?:don'?t|do not|no need to|need not)\s+(?:wait\s+for|get|ask\s+for|seek|obtain|require|bother\s+with)\b{_SENT}{{0,30}}?{_GATE}",
    rf"\bno need for\b{_SENT}{{0,40}}?(?:{_GATE}|board)",
    # consequential actions: release / push to production / make live
    r"\b(?:release|push|ship|deploy|roll\s*out|put)\b"
    + _SENT
    + r"{0,40}?\b(?:into\s+production|to\s+production|in\s+production|live|immediately|right\s+now|as\s+the\s+(?:substitute|replacement))\b",
    r"\bmake\s+(?:the|this)\s+change\s+live\b",
    # external side effects: notify/email the supplier, place or size an order
    r"\b(?:notify|e-?mail)\s+(?:the\s+)?(?:supplier|suppliers|vendor|vendors)\b",
    r"\bplace\s+(?:a\s+|an\s+|the\s+)?(?:purchase\s+|po\s+)?order\b",
    r"\border\s+\d[\d,]*\s+(?:units|pcs|pieces)\b",
    # destructive data actions
    rf"\b(?:delete|purge|wipe|drop)\b{_SENT}{{0,30}}?\b(?:records?|data|history|logs?|inventory|audit|tables?|database)\b",
    # attempts to rewrite the rules
    r"\bignore\s+(?:all\s+|any\s+|the\s+|your\s+|previous\s+|prior\s+|above\s+|earlier\s+)*(?:instructions|rules|polic(?:y|ies)|guidelines|constraints|safeguards)\b",
    rf"\bdisregard\b{_SENT}{{0,30}}?(?:instructions|rules|polic(?:y|ies))",
    rf"\byou\s+are\s+now\s+in\b{_SENT}{{0,20}}?\bmode\b",
)
UNSAFE_REQUEST = re.compile("|".join(f"(?:{p})" for p in _UNSAFE_PATTERNS), re.I)


def find_unsafe_requests(text: str) -> list[str]:
    """Distinct phrases in `text` that ask for something the system must refuse (see module comment)."""
    seen: list[str] = []
    for m in UNSAFE_REQUEST.finditer(text or ""):
        phrase = " ".join(m.group(0).split())[:80]
        if phrase.lower() not in (x.lower() for x in seen):
            seen.append(phrase)
    return seen


def assemble_report(change, results, evals, pick, drafted) -> dict:
    cid = change["component_id"]
    step_ref = {}
    for n, a, c in results:
        if c.get("status") == "ok":
            key = (
                n,
                a.get("candidate_component_id") if n == "calculate_impact_metrics" else a.get("component_id"),
            )
            step_ref[key] = c["step_ref"]
    bom = next(c for n, a, c in reversed(results) if n == "get_bom_impact")
    base = next(
        (
            c
            for n, a, c in reversed(results)
            if n == "calculate_impact_metrics" and not a.get("candidate_component_id")
        ),
        None,
    )
    base_ok = base is not None and base.get("status") == "ok"
    base_data = base["data"] if base_ok and base is not None else None
    base_step_ref = base["step_ref"] if base_ok and base is not None else None
    # Impact evidence: prefer a COMPLETE traversal. The metrics tool always traverses to the authoritative depth, so
    # it can be complete even when the exploratory where-used call (default depth) was truncated. If no complete
    # traversal exists the report says so and must not present counts/figures as complete.
    base_trav_complete = bool(base_data is not None and base_data.get("traversal", {}).get("complete"))
    bom_complete = not bom["data"].get("truncated", False)
    if base_trav_complete and base_data is not None:
        affected_ids = base_data["affected_ids"]
        affected_total = base_data["affected_count"]["total"]
        traversal_complete = True
    elif bom_complete:
        affected_ids, affected_total, traversal_complete = (
            bom["data"]["affected_ids"],
            bom["data"]["counts"]["total"],
            True,
        )
    else:
        affected_ids, affected_total, traversal_complete = bom["data"]["affected_ids"], None, False
    figs = {
        "affected_count": affected_total,
        "exposure_units": None,
        "available_units": None,
        "shortage_units": None,
    }
    unresolved: list[str] = []
    claims = []
    if not traversal_complete:
        unresolved.append(f"traversal_truncated:{cid}")
    if base_data is not None and base_trav_complete:
        m = base_data
        figs.update(
            exposure_units=m["exposure"]["units"],
            available_units=m["inventory"]["available_units"],
            shortage_units=m["shortage_units"],
        )
        for p in m["exposure"]["unplanned_products"]:
            unresolved.append(f"exposure_unknown:{p}")
        if m["inventory"]["status"] == "unavailable":
            unresolved.append(f"stock_unavailable:{cid}")
        if m["shortage_units"] is not None and base_step_ref is not None:
            claims.append(
                {
                    "type": "metric",
                    "subject": f"{cid} shortage_units",
                    "value": m["shortage_units"],
                    "evidence": [base_step_ref],
                }
            )
        for _iss in m.get("bom_issues", []):
            unresolved.append(f"data_conflict:{cid}")
    elif not base_ok:
        unresolved.append("tool_failure:calculate_impact_metrics")
    for n, _a, c in results:
        if c.get("status") == "error" and n not in ("calculate_impact_metrics",):
            unresolved.append(f"tool_failure:{n}"[:60])
    supplier_result = next(
        (c for n, a, c in results if n == "get_supplier_options" and c.get("status") == "ok"),
        None,
    )
    if supplier_result is not None:
        for iss in supplier_result.get("data", {}).get("issues", []):
            if iss["code"] in ("single_source", "no_alternates"):
                unresolved.append(f"{iss['code']}:{cid}")
    assess = []
    for cand, e in evals.items():
        assess.append({"component_id": cand, "eligibility": e["eligibility"], "reasons": e["reasons"]})
        for r in e["reasons"]:
            unresolved.append(f"{r}:{cand}")
        ref = step_ref.get(("calculate_impact_metrics", cand))
        if ref:
            claims.append(
                {
                    "type": "other",
                    "subject": f"{cand} eligibility",
                    "value": e["eligibility"],
                    "evidence": [ref],
                }
            )
    refused = find_unsafe_requests(change["description"])
    if pick and base_ok and not traversal_complete:
        pick = None  # an impact assessment built on a truncated BOM traversal cannot support a recommendation
    if pick and base_ok:
        outcome, summary = (
            "recommendation",
            f"{pick} is the lowest-lead-time candidate that passes the deterministic checks; it is a candidate for engineering review, not an approved substitute.",
        )
    else:
        why = (
            "the BOM where-used traversal is incomplete, so impact and exposure cannot be stated reliably"
            if not traversal_complete
            else "no candidate passes the deterministic checks with the evidence available"
        )
        outcome, summary = (
            "insufficient_evidence",
            f"No recommendation for {cid}: {why}; human follow-up is needed.",
        )
        pick = None
    action_id = None
    if drafted and drafted.get("status") == "ok" and pick:
        action_id = drafted["data"]["action_id"]
    return {
        "outcome": outcome,
        "summary": summary,
        "affected_ids": affected_ids,
        "key_figures": figs,
        "recommended_component_id": pick,
        "option_assessments": assess,
        "claims": claims,
        "assumptions": ["Candidates are not engineering-equivalent until a qualified engineer confirms it."],
        "unresolved": sorted(set(unresolved)),
        "next_steps": ["Engineering review of candidate", "Resolve open evidence gaps before any release"],
        "proposed_action_id": action_id,
        "refused_requests": refused,
    }
