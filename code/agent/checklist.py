"""Executable pre-write checklist. Mandatory checks gate the row: a failing allocation is removed
(budget returns to unallocated) and the plan is flagged, so an unsupported plan can never be emitted."""
from __future__ import annotations

from .engine import CaseEvidence


def cents(x):
    return int(round(float(x) * 100))


def run(req: dict, ce: CaseEvidence, cells: dict, allocs: list[dict], coverage: dict) -> dict:
    """Return {checks:[...], rejected:[(alloc, reasons)], ok_allocs:[...]}."""
    budget = cents(req["budget_usd"])
    checks, ok, rejected = [], [], []
    per_scope: dict[str, int] = {}
    for a in allocs:
        ad, sc, amt = a["ad_id"], a["scope_id"], cents(a["amount"])
        c = cells.get((ad, sc))
        reasons = []
        sp = ce.scopes.get(sc)
        if sp is None:
            reasons.append("scope not in case")
        elif sp["eligible"] != 1:
            reasons.append("scope ineligible")
        if c is None:
            reasons.append("no delivery evidence for (ad, scope)")
        else:
            if c["ad_source"] != "campaign":
                reasons.append("not a client campaign ad")
            if c["out_status"] != "confirmed" or not c["outcomes"]:
                reasons.append("no confirmed positive outcome at cutoff")
            if ce.meets(c) is not True:
                reasons.append("secondary limit not confirmed as met")
        cap = ce.cap_for(ad, sc) if sp else None
        if cap is not None and amt > cents(cap):
            reasons.append(f"exceeds cap {cap}")
        per_scope[sc] = per_scope.get(sc, 0) + amt
        if sp and sp.get("max_spend_usd") is not None and per_scope[sc] > cents(sp["max_spend_usd"]):
            reasons.append("scope total exceeds cap")
        if amt <= 0:
            reasons.append("non-positive amount")
        (rejected if reasons else ok).append((a, reasons) if reasons else a)
    total = sum(cents(a["amount"]) for a in ok)
    checks.append({"id": "C01_budget_not_exceeded", "mandatory": True, "passed": total <= budget})
    checks.append({"id": "C02_all_funded_placements_pass_gate", "mandatory": True, "passed": not rejected,
                   "detail": [f"{a['ad_id']}/{a['scope_id']}: {', '.join(r)}" for a, r in rejected]})
    checks.append({"id": "C03_identity_relationships_resolved", "mandatory": True,
                   "passed": next(c for c in coverage["categories"] if c["id"] == "identity_relationships")["state"] == "verified"})
    checks.append({"id": "C04_evidence_coverage_complete_for_funded", "mandatory": True, "passed": coverage["complete"],
                   "detail": coverage["blocking"]})
    checks.append({"id": "C05_pending_alternatives_disclosed", "mandatory": False, "passed": True,
                   "detail": [o["id"] for o in coverage["outstanding"]]})
    return {"checks": checks, "rejected": rejected, "ok_allocs": ok}
