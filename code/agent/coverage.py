"""Evidence-coverage engine.

Every evidence category for a case gets one explicit state. "No record", "confirmed absent", "pending" and
"extraction failed" are different states and none of them is ever treated as proof of compliance.

States: verified | missing | extraction_failed | ambiguous | pending | not_applicable
"""
from __future__ import annotations

from .engine import CaseEvidence
from .media import inspect_ad, segment_fits

STATES = {"verified", "missing", "extraction_failed", "ambiguous", "pending", "not_applicable"}


def identity_checks(ce: CaseEvidence, req: dict) -> list[dict]:
    """Relationship integrity (the data's analogue of identity resolution): every delivery must resolve to exactly one
    ad record and one scope that belongs to this case; ad must be a client ad of this campaign or a labelled peer."""
    out = []
    for d in ce.deliveries:
        ad = ce.ads.get(d["ad_id"])
        sc = ce.scopes.get(d["scope_id"])
        if sc is None:
            state, why = "ambiguous", "delivery scope is not a scope of this case"
        elif ad is None:
            state, why = "ambiguous", "delivery ad_id not found among this campaign's ads (unresolved identity)"
        elif ad["ad_source"] not in ("campaign", "peer"):
            state, why = "ambiguous", f"unknown ad_source {ad['ad_source']}"
        else:
            state, why = "verified", "ad and scope resolve by exact id within the case"
        out.append({"delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "scope_id": d["scope_id"], "state": state, "why": why})
    return out


def build(ds, ce: CaseEvidence, req: dict, cells: dict, allocs: list[dict], creative: list[dict]) -> dict:
    cats = []

    def add(cid, state, detail, blocking=True, ref=None):
        assert state in STATES
        cats.append({"id": cid, "state": state, "detail": detail, "blocking": blocking, "ref": ref})

    # brief
    try:
        ds.brief(req["campaign_id"])
        add("brief", "verified", f"campaign brief for {req['campaign_id']} found")
    except KeyError:
        add("brief", "missing", "no campaign brief for this campaign id")

    # identity / relationships
    ids = identity_checks(ce, req)
    amb = [i for i in ids if i["state"] != "verified"]
    add("identity_relationships", "ambiguous" if amb else "verified",
        f"{len(amb)} of {len(ids)} deliveries do not resolve cleanly" if amb else f"{len(ids)} deliveries resolve to one ad and one in-case scope")

    funded = {(a["ad_id"], a["scope_id"]) for a in allocs}
    for ad_id, sc in sorted(funded):
        c = cells[(ad_id, sc)]
        add(f"outcome:{ad_id}/{sc}", "verified" if c["out_status"] == "confirmed" else c["out_status"] if c["out_status"] in STATES else "missing",
            f"{c['outcomes']} outcomes" if c["out_status"] == "confirmed" else f"outcome {c['out_status']} at cutoff")
        add(f"secondary:{ad_id}/{sc}", "verified" if c["sec_status"] == "confirmed" else c["sec_status"] if c["sec_status"] in STATES else "missing",
            f"{req['secondary_metric']} {c['sec_value']:.2f}% ({c['sec_num']}/{c['sec_den']})" if c["sec_status"] == "confirmed" else f"secondary {c['sec_status']} at cutoff")
        sp = ce.scopes[sc]
        add(f"eligibility:{sc}", "verified" if sp["eligible"] == 1 else "missing", "scope flagged eligible" if sp["eligible"] == 1 else "scope not eligible")
        lim = ce.limits.get((sc, ad_id))
        add(f"ad_limit:{ad_id}/{sc}", "verified" if lim else "not_applicable",
            f"ad limit {lim['limit_id']} ${lim['max_spend_usd']}" if lim else "no ad-specific limit recorded; scope cap applies", blocking=False)

    # alternatives that could change the plan but are not yet usable (pending evidence = open investigation)
    outstanding = []
    for (ad_id, sc), c in cells.items():
        if (ad_id, sc) in funded or c["ad_source"] != "campaign" or not ce.scopes[sc]["eligible"]:
            continue
        if c["sec_status"] == "pending" or c["out_status"] == "pending":
            what = "secondary" if c["sec_status"] == "pending" else "outcome"
            rep = (next((e.secondary for e in c["evs"] if e.secondary and e.secondary["numerator"] is None), None) if what == "secondary"
                   else next((e.outcome for e in c["evs"] if e.outcome and e.outcome["count"] is None), None)) or {}
            outstanding.append({"id": f"pending:{ad_id}/{sc}", "ad_id": ad_id, "scope_id": sc, "what": what,
                                "question": f"{ad_id} in {sc}: {what} report settles after the cutoff", "settles_on": rep.get("settles_on")})
            add(f"pending:{ad_id}/{sc}", "pending", f"{what} result not settled at {ce.as_of}; not used", blocking=False)

    # creative assets cited by recommendations
    for cr in creative:
        ad_id = cr.get("ad_variant_id")
        if not ad_id:
            continue
        res = inspect_ad(ds.root, ce.ads.get(ad_id) or ds.ad(ad_id))
        state = {"verified_metadata": "verified", "not_applicable": "not_applicable", "missing_file": "missing",
                 "extraction_failed": "extraction_failed"}[res["status"]]
        det = f"{ad_id} asset check: {res['status']}"
        if res["assets"]:
            a0 = res["assets"][0]
            det += f" ({a0['kind']}, {a0['metadata']}); content {a0['content']}, ocr {a0['ocr']}"
            if cr.get("source_id", "").startswith("video-segment_") and a0["kind"] == "video":
                seg = ds.q("video_segment_metrics", "select segment_end_ms from video_segment_metrics where segment_report_id=?", (cr["source_id"],))
                fit = segment_fits(a0, seg[0]["segment_end_ms"]) if seg else None
                det += f"; cited window inside video: {fit}"
                if fit is False:
                    state = "ambiguous"
        add(f"creative_asset:{ad_id}", state, det, blocking=False)

    blocking_bad = [c for c in cats if c["blocking"] and c["state"] != "verified"]
    notes = [c for c in cats if c["state"] in ("pending", "missing", "extraction_failed", "ambiguous") and not c["blocking"]]
    return {"categories": cats, "complete": not blocking_bad, "blocking": [c["id"] for c in blocking_bad],
            "outstanding": outstanding, "non_blocking_gaps": [c["id"] for c in notes]}


def summary(cov: dict, funded: bool = True) -> str:
    if not funded and cov["complete"]:
        return "Evidence coverage: nothing is funded; each evaluated placement was checked against confirmed reports available at the cutoff."
    if cov["complete"]:
        s = "Evidence coverage: complete for every funded placement"
    else:
        s = "Evidence coverage: INCOMPLETE (" + ", ".join(cov["blocking"][:4]) + ")"
    if cov["outstanding"]:
        s += f"; {len(cov['outstanding'])} alternative(s) still pending and not used"
    gaps = [g for g in cov["non_blocking_gaps"] if g.startswith("creative_asset")]
    if gaps:
        s += f"; creative asset check not fully verified ({', '.join(gaps[:2])})"
    return s + "."
