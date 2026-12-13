"""Turns case evidence into one output row (allocation + supporting narrative)."""
from __future__ import annotations

import json
import math
import re
from datetime import date

from .data import Dataset
from .engine import CaseEvidence, greedy_allocate, r2, wilson, num
from . import coverage as cov_mod
from . import checklist as checklist_mod

SEC_PRIMARY_UNIT = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}
TEST_TRIGGER = re.compile(r"propos|test next|follow-up|future test|A/B|experiment|controlled test|design a (test|comparison)|recommend a (text-only )?(a/b )?test|what a/b|test that|draft a|sketch the|new creative|creative brief|opening edit|single opening|testable|justify switching|switch(ing)? the (copy|creative)|specify a (follow-up|test)", re.I)
SINGLE_BLOCK = re.compile(r"full-budget alternatives|complete block|No partial", re.I)
MIN_OUT = re.compile(r"at least (\d+) confirmed outcomes", re.I)


def fmt_ts(ms: int) -> str:
    """MM:SS with up to millisecond precision (trailing zeros trimmed)."""
    m, rem = divmod(int(ms), 60000)
    sec, milli = divmod(rem, 1000)
    frac = f".{milli:03d}".rstrip("0") if milli else ""
    return f"{m:02d}:{sec:02d}{frac}"


def contribution_terms(req: dict, ce: CaseEvidence) -> dict[str, float]:
    """Per-ad contribution per qualifying outcome from signed terms (text or limit records)."""
    terms: dict[str, float] = {}
    q = req["question"]
    m = re.search(r"\$(\d+(?:\.\d+)?) per qualifying unit for (ad_\d+) and \$(\d+(?:\.\d+)?) for (ad_\d+)", q)
    if m:
        terms[m.group(2)] = float(m.group(1))
        terms[m.group(4)] = float(m.group(3))
    for (scope, ad), l in ce.limits.items():
        mm = re.search(r"Contribution is \$(\d+(?:\.\d+)?) per qualifying order", l["reason"])
        if mm:
            terms[ad] = float(mm.group(1))
    return terms


class Planner:
    def __init__(self, ds: Dataset):
        self.ds = ds

    # ------------------------------------------------------------------
    def plan(self, req: dict) -> dict:
        ce = CaseEvidence(self.ds, req)
        cells = ce.cells()
        budget = float(req["budget_usd"])
        obj = req["objective"]
        q = req["question"]
        terms = contribution_terms(req, ce)
        out_val = float(req["outcome_value_usd"]) if req["outcome_value_usd"] else None
        inc = float(req["incentive_cost_usd"]) if req["incentive_cost_usd"] else 0.0
        min_out = int(MIN_OUT.search(q).group(1)) if MIN_OUT.search(q) else 0

        def unit_value(ad):
            """Contribution per qualifying outcome net of any per-order incentive."""
            v = terms.get(ad, out_val)
            return None if v is None else v - inc

        cand, notes = [], []
        single = bool(SINGLE_BLOCK.search(q))
        for (ad, sc), c in cells.items():
            c["meets"] = ce.meets(c)
            c["cap"] = ce.cap_for(ad, sc)
            c["eligible"] = bool(ce.scopes[sc]["eligible"])
            c["net"] = None
            if single and c["outcomes"] and c["spend"]:
                blk = ce.cap_for(ad, sc) if ce.cap_for(ad, sc) is not None else budget
                c["block_usd"] = blk
                c["projected_outcomes"] = math.floor(blk * c["outcomes"] / c["spend"] + 1e-9)
                v0 = unit_value(ad) if obj == "net_value" else None
                if v0 is not None:
                    c["projected_net"] = round(c["projected_outcomes"] * v0 - blk, 2)
            if obj == "net_value":
                v = unit_value(ad)
                if v is not None and c["outcomes"] is not None:
                    c["net"] = c["outcomes"] * v - c["spend"]
            gate = True
            if re.search(r"zero live-mode misroute", q, re.I):
                gate = ce.zero_gate(c, "live_mode_misrouting_rate") is True
                c["extra_gate"] = {"metric": "live_mode_misrouting_rate", "passes": gate}
            ok = (gate and c["eligible"] and c["ad_source"] == "campaign" and c["meets"] is True
                  and c["outcomes"] and c["spend"] > 0 and c["outcomes"] >= min_out)
            if ok and obj == "net_value" and not SINGLE_BLOCK.search(q):
                ok = c["net"] is not None and c["net"] > 0
            if ok:
                score = (c["net"] / c["spend"]) if obj == "net_value" else c["outcomes"] / c["spend"]
                cand.append({"ad_id": ad, "scope_id": sc, "cap": c["cap"], "score": score, "cell": c})

        scope_caps = {s: v["max_spend_usd"] for s, v in ce.scopes.items()}
        if single:
            # Whole signed blocks only: project whole outcomes = floor(block * outcomes / historical spend).
            best = None
            for k in cand:
                amt = k["cap"] if k["cap"] is not None else budget
                if amt <= 0 or amt > budget + 1e-9:
                    continue
                c = k["cell"]
                proj = math.floor(amt * c["outcomes"] / c["spend"] + 1e-9)
                c["projected_outcomes"], c["block_usd"] = proj, amt
                if obj == "net_value":
                    v = unit_value(k["ad_id"])
                    if v is None:
                        continue
                    exp = proj * v - amt
                    c["projected_net"] = exp
                    if exp <= 0:
                        continue
                else:
                    exp = proj
                if best is None or exp > best[0]:
                    best = (exp, k, amt)
            allocs = [{"ad_id": best[1]["ad_id"], "scope_id": best[1]["scope_id"], "amount": best[2], "cell": best[1]["cell"]}] if best else []
            remaining = round(budget - (best[2] if best else 0), 2)
        else:
            allocs, remaining = greedy_allocate(budget, cand, scope_caps)

        # --- mandatory pre-write gate (executable checklist); unsupported placements are removed, never emitted
        cov0 = cov_mod.build(self.ds, ce, req, cells, allocs, [])
        gate0 = checklist_mod.run(req, ce, cells, allocs, cov0)
        if gate0["rejected"]:
            allocs = gate0["ok_allocs"]
            remaining = round(budget - sum(a["amount"] for a in allocs), 2)
        funded = {(a["ad_id"], a["scope_id"]) for a in allocs}
        row = {
            "case_id": req["case_id"],
            "allocations_json": [{"ad_variant_id": a["ad_id"], "scope": {"scope_id": a["scope_id"]}, "allocation_usd": num(a["amount"])} for a in allocs],
            "unallocated_budget_usd": num(round(remaining, 2)),
            "decision_metrics_json": self.metrics(req, ce, cells, funded, terms, out_val, inc),
        }
        comps = self.analyzed_comparisons(req, ce, cells)
        creative, proposed = self.creative_and_test(req, ce, cells, allocs, remaining, funded)
        if proposed:
            comps.append(proposed)
        row["creative_recommendations_json"] = creative
        row["comparisons_json"] = comps
        coverage = cov_mod.build(self.ds, ce, req, cells, allocs, creative)
        gate = checklist_mod.run(req, ce, cells, allocs, coverage)
        mandatory_fail = [c["id"] for c in gate["checks"] if c["mandatory"] and not c["passed"]]
        row["evidence_refs_json"] = self.evidence(req, ce, cells, allocs, comps, creative, row["decision_metrics_json"], coverage)
        row["rationale"] = self.rationale(req, ce, cells, allocs, remaining, single, min_out, obj) + " " + cov_mod.summary(coverage, bool(allocs))
        if coverage["outstanding"]:
            bits = [f"{o['ad_id']} in {ce.scopes[o['scope_id']]['region']} ({o['what']} result settles {o['settles_on'] or 'on an unknown date'})" for o in coverage["outstanding"][:3]]
            row["rationale"] += " Pending, not used today; the plan could change once these settle and meet the limit: " + "; ".join(bits) + "."
        if mandatory_fail:
            row["rationale"] += f" Mandatory checks failing: {', '.join(mandatory_fail)}."
        row["_audit"] = {"coverage": coverage, "checklist": gate["checks"], "gate_rejected": [
            {"ad_id": a["ad_id"], "scope_id": a["scope_id"], "reasons": r} for a, r in gate0["rejected"]]}
        return row

    # ------------------------------------------------------------------
    def metrics(self, req, ce, cells, funded, terms, out_val, inc):
        obj = req["objective"]
        items = []
        for (ad, sc), c in cells.items():
            if c["ad_source"] != "campaign" or not ce.scopes[sc]["eligible"]:
                continue
            if c["outcomes"] is None and c["sec_status"] == "unavailable" and c["out_status"] == "unavailable":
                continue
            items.append(((ad, sc) not in funded, c["cpo"] if c["cpo"] is not None else 1e9, ad, sc, c))
        items.sort(key=lambda t: t[:4])
        res = []
        for _, _, ad, sc, c in items[:12]:
            if obj == "cost_per_outcome":
                pv = r2(c["cpo"]) if c["cpo"] is not None else None
            elif obj == "net_value":
                v = terms.get(ad, out_val)
                pv = r2(c["outcomes"] * (v - inc) - c["spend"]) if (v is not None and c["outcomes"] is not None) else None
            else:
                pv = c["outcomes"]
            pstat = c["out_status"] if pv is not None or c["out_status"] != "confirmed" else "unavailable"
            extra = {}
            if "projected_outcomes" in c:
                extra = {"block_usd": num(c["block_usd"]), "projected_outcomes": c["projected_outcomes"]}
                if "projected_net" in c:
                    extra["projected_net_usd"] = c["projected_net"]
                extra["projection_basis"] = "floor(block x historical outcomes per historical ad dollar); status of the historical primary stays confirmed"
            res.append({
                **extra,
                "ad_variant_id": ad, "scope": {"scope_id": sc},
                "spend_usd": num(round(c["spend"], 2)), "qualifying_outcomes": c["outcomes"],
                "primary": {"name": obj, "unit": SEC_PRIMARY_UNIT[obj], "value": pv, "status": pstat},
                "secondary": {
                    "name": req["secondary_metric"], "unit": "percent",
                    "value": r2(c["sec_value"]) if c["sec_value"] is not None else None,
                    "status": c["sec_status"], "limit": float(req["secondary_limit_pct"]),
                    "operator": req["secondary_operator"], "meets_limit": c["meets"],
                },
            })
        return res

    # ------------------------------------------------------------------
    def analyzed_comparisons(self, req, ce, cells):
        by_cmp: dict[str, list] = {}
        for r in self.ds.ab_rows([d["delivery_id"] for d in ce.deliveries]):
            if r["reported_on"] <= ce.as_of:
                by_cmp.setdefault(r["comparison_id"], []).append(r)
        out = []
        for cid, rows in sorted(by_cmp.items()):
            full = [r for r in self.ds.ab_comparison(cid)]
            if any(r["delivery_id"] not in ce.ev for r in full):
                continue  # some arm delivery is outside cutoff/case -> cannot analyze fully
            arms: dict[str, list] = {}
            for r in full:
                arms.setdefault(r["arm_id"], []).append(r)
            finding = []
            for arm, rr in sorted(arms.items()):
                evs = [ce.ev[r["delivery_id"]] for r in rr]
                spend = sum(e.delivery["spend_usd"] for e in evs)
                if all(e.outcome_status == "confirmed" for e in evs):
                    outc = sum(e.outcome_count for e in evs)
                    cpo = f"${spend / outc:.2f} per qualifying outcome" if outc else "no qualifying outcomes"
                    oc = f"{outc} outcomes on ${spend:g}"
                else:
                    cpo, oc = "outcome pending", f"outcome pending on ${spend:g}"
                if all(e.sec_status == "confirmed" for e in evs):
                    n, dn = sum(e.sec_num for e in evs), sum(e.sec_den for e in evs)
                    rate = n / dn * 100 if dn else None
                    lim = float(req["secondary_limit_pct"])
                    ok = (rate <= lim if req["secondary_operator"] == "<=" else rate >= lim) if rate is not None else None
                    sec = f"{req['secondary_metric']} {rate:.2f}% ({n}/{dn}), {'meets' if ok else 'misses'} the {lim:g}% limit" if rate is not None else "secondary unavailable"
                else:
                    sec = f"{req['secondary_metric']} pending"
                finding.append(f"{arm}: {oc}, {cpo}; {sec}.")
            first = full[0]
            varied = self._sentences(arms_text=[r["changed_element"] for r in full], drop=("This is the", "Arm B contains"))
            held = re.search(r"shared ([^.]*)\.", first["held_fixed"])
            held_list = [h.strip() for h in re.split(r",\s*(?:and\s+)?|\s+and\s+", held.group(1))] if held else []
            out.append({"status": "analyzed", "comparison_id": cid, "arms": sorted(arms), "varied": varied[:2],
                        "held_fixed": held_list, "finding": " ".join(finding)})
        return out

    @staticmethod
    def _sentences(arms_text, drop):
        seen = []
        for t in arms_text:
            for s in re.split(r"(?<=[.!?])\s+", t):
                s = s.strip().rstrip(".")
                if s and not s.startswith(drop) and s not in seen and "The caption opens" not in s and "The button reads" not in s and "has no CTA" not in s:
                    seen.append(s)
        return seen or ["creative element"]

    # ------------------------------------------------------------------
    def creative_and_test(self, req, ce, cells, allocs, remaining, funded):
        q = req["question"]
        if not TEST_TRIGGER.search(q):
            return [], None
        base = allocs[0]["ad_id"] if allocs else None
        if base is None:
            elig = [c for c in cells.values() if c["ad_source"] == "campaign" and c["eligible"] and c["outcomes"]]
            elig.sort(key=lambda c: c["cpo"] if c["cpo"] else 1e9)
            base = elig[0]["ad_id"] if elig else None
        creative, ref_src = [], None
        ad = ce.ads.get(base) if base else None
        element = "primary copy"
        if ad:
            segs = []
            for (a, s), c in cells.items():
                if a == base:
                    for e in c["evs"]:
                        segs += [g for g in self.ds.video_segments([e.delivery["delivery_id"]]) if g["reported_on"] <= ce.as_of]
            if segs and ad["media_path"].endswith((".mp4", ".mov")):
                best = max(segs, key=lambda g: (g["cta_clicks"] or 0) / g["playbacks_at_start"] if g["playbacks_at_start"] else 0)
                rate = (best["cta_clicks"] or 0) / best["playbacks_at_start"] * 100 if best["playbacks_at_start"] else 0
                element = "video opening"
                ref_src = best["segment_report_id"]
                creative.append({"ad_variant_id": base, "element": element,
                                 "reference": f"{fmt_ts(best['segment_start_ms'])}–{fmt_ts(best['segment_end_ms'])}",
                                 "proposed_change": f"Test a cut that opens with the segment starting at {fmt_ts(best['segment_start_ms'])}, which drew the strongest call-to-action response.",
                                 "reason": f"That segment logged {best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} playbacks ({rate:.2f} per 100).",
                                 "source_id": ref_src})
            else:
                line = (ad["ad_copy"] or "").split("\n")[0]
                creative.append({"ad_variant_id": base, "element": "primary copy", "reference": line[:140],
                                 "proposed_change": "Test an alternative opening line that states the offer and next step more directly; keep everything else unchanged.",
                                 "source_id": base})
        # proposed test
        sec_name, lim = req["secondary_metric"], req["secondary_limit_pct"]
        arms = [f"Current {base or 'creative'} {element}", f"{base or 'creative'} with the revised {element}"]
        prop = {"status": "proposed", "comparison_id": None, "arms": arms, "varied": [element],
                "held_fixed": ["audience", "placement", "offer", "CTA", "delivery dates", "spend per arm"],
                "decision_rule": f"Switch if the revised {element} lowers {req['objective'].replace('_', ' ')} on settled results and {sec_name} stays {req['secondary_operator']} {lim}% in both arms; otherwise keep the current version."}
        m = re.search(r"at least \$(\d+(?:\.\d+)?) of media per arm|\$(\d+(?:\.\d+)?) of media for each arm|\$(\d+(?:\.\d+)?)-per-arm minimum", q)
        if m:
            per_arm = float(next(g for g in m.groups() if g))
            fee = re.search(r"one-time \$(\d+(?:\.\d+)?) setup fee", q)
            fee_v = float(fee.group(1)) if fee else 0.0
            cost = round(2 * per_arm + fee_v, 2)
            prop.update({"estimated_cost_usd": num(cost), "available_for_test_usd": num(round(remaining, 2)),
                         "fits_budget": cost <= remaining + 1e-9})
            if cost > remaining + 1e-9 and re.search(r"shortfall", q, re.I):
                prop["shortfall_usd"] = num(round(cost - remaining, 2))
            if req["decision_deadline"]:
                lag = self._report_lag(ce)
                need = lag + 1
                days = (date.fromisoformat(req["decision_deadline"]) - date.fromisoformat(req["as_of"])).days
                prop["fits_deadline"] = need <= days
                prop["timing"] = f"Needs about {need} days (1 day delivery plus {lag} days historical reporting lag); {days} days available before {req['decision_deadline']}."
        return creative, prop

    @staticmethod
    def _report_lag(ce) -> int:
        lags = []
        for e in ce.ev.values():
            if e.outcome:
                lags.append((date.fromisoformat(e.outcome["reported_on"]) - date.fromisoformat(e.delivery["delivery_date"])).days)
        lags.sort()
        return lags[len(lags) // 2] if lags else 3

    # ------------------------------------------------------------------
    def evidence(self, req, ce, cells, allocs, comps, creative, metrics=(), coverage=None):
        refs = [{"source_id": req["case_id"], "detail": f"${float(req['budget_usd']):g} budget, as_of {req['as_of']}, {req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%"}]
        seen = set()

        def add(sid, detail):
            if sid and sid not in seen:
                seen.add(sid)
                refs.append({"source_id": sid, "detail": detail})
        shown = [(a["ad_id"], a["scope_id"]) for a in allocs] or []
        shown += [k for k in ((m["ad_variant_id"], m["scope"]["scope_id"]) for m in metrics) if k not in shown]
        for ad, sc in shown:
            c = cells[(ad, sc)]
            sp = ce.scopes[sc]
            add(sc, f"{sp['region']} {sp['channel']} scope, eligible={sp['eligible']}, cap {sp['max_spend_usd']}")
            for e in c["evs"]:
                d = e.delivery
                add(d["delivery_id"], f"{ad} ran in {sp['region']} on {d['delivery_date']}: ${d['spend_usd']:g} spent, {d['impressions']} impressions, {d['clicks']} clicks.")
                if e.outcome:
                    st = "pending" if e.outcome["count"] is None else f"{e.outcome['count']} qualifying outcomes"
                    add(e.outcome["report_id"], f"{ad} in {sp['region']}: {st}.")
                if e.secondary:
                    s = e.secondary
                    st = f"{s['numerator']} of {s['denominator']} over {s['window_days']} days" if s["numerator"] is not None else f"pending, settles {s['settles_on']}"
                    add(s["report_id"], f"{req['secondary_metric']} for {ad} in {sp['region']}: {st}.")
            lim = ce.limits.get((sc, ad))
            if lim:
                add(lim["limit_id"], f"Spend limit ${lim['max_spend_usd']} for {ad} in {sc}: {lim['reason'][:90]}")
        # ineligible scopes that carried deliveries: cite why they were excluded
        inel = [sid for sid, sp in ce.scopes.items() if sp["eligible"] != 1 and any(d["scope_id"] == sid for d in ce.deliveries)]
        for sid in inel[:3]:
            sp = ce.scopes[sid]
            add(sid, f"{sp['region']} {sp['audience'][:60]} scope is ineligible (eligible=0); its deliveries were excluded.")
            d0 = next(d for d in ce.deliveries if d["scope_id"] == sid)
            add(d0["delivery_id"], f"{d0['ad_id']} ran in ineligible scope {sid}; results not usable for booking.")
        arm_ads = []
        for cmp in comps:
            if cmp.get("comparison_id"):
                arm_ads += [self.ds.q("delivery_report", "select ad_id from delivery_report where delivery_id=?", (r["delivery_id"],))[0]["ad_id"]
                            for r in self.ds.ab_comparison(cmp["comparison_id"])]
        ad_order = [a["ad_id"] for a in allocs] + [c.get("ad_variant_id") for c in creative if c.get("ad_variant_id")] \
            + [m["ad_variant_id"] for m in metrics] + arm_ads
        for ad_id in dict.fromkeys(a for a in ad_order if a):
            ad = ce.ads.get(ad_id) or self.ds.ad(ad_id)
            if ad:
                add(ad_id, f"Creative record: CTA {ad['cta'] or 'none'}; copy opens \"{(ad['ad_copy'] or '')[:70]}\"")
        # video segment reports (reported by the cutoff) for deliveries of an ad the plan cites a creative detail from
        for cr in creative:
            if cr.get("ad_variant_id"):
                dids = [e.delivery["delivery_id"] for (a, s_), c in cells.items() if a == cr["ad_variant_id"] for e in c["evs"]]
                for g in [g for g in self.ds.video_segments(dids) if g["reported_on"] <= ce.as_of][:8]:
                    add(g["segment_report_id"], f"{g['segment_start_ms']/1000:g}-{g['segment_end_ms']/1000:g}s in {g['delivery_id']}: {g['playbacks_at_start']} starts, {g['playbacks_at_end']} reaching the end, {g['cta_clicks']} CTA clicks.")
        # peer creatives named in the request: cited as context only (never used as a benchmark, see README)
        q = req["question"].lower()
        for a in self.ds.ads_for_campaign(req["campaign_id"]):
            if a["ad_source"] == "peer" and (a["brand"].lower() in q or "peer" in q or "competitor" in q) and a["brand"].lower() in q:
                add(a["ad_id"], f"Peer creative ({a['brand']}): CTA {a['cta'] or 'none'}; copy opens \"{(a['ad_copy'] or '')[:70]}\"")
                for d in self.ds.q("delivery_report", "select * from delivery_report where ad_id=? and delivery_date<=? order by cast(substr(delivery_id, 10) as integer) limit 4", (a["ad_id"], ce.as_of)):
                    add(d["delivery_id"], f"Peer {a['brand']} delivery on {d['delivery_date']} in a scope outside this client's case; context only, not a comparable benchmark.")
        for cmp in comps:
            if cmp.get("comparison_id"):
                add(cmp["comparison_id"], "Completed comparison used for the arm findings.")
        for cr in creative:
            if cr.get("source_id"):
                add(cr["source_id"], f"Creative detail cited at {cr.get('reference', '')}")
        return refs

    # ------------------------------------------------------------------
    def rationale(self, req, ce, cells, allocs, remaining, single, min_out, obj):
        if not allocs:
            why = []
            for (ad, sc), c in sorted(cells.items()):
                if c["ad_source"] != "campaign":
                    continue
                reg = ce.scopes[sc]["region"]
                if not c.get("eligible"):
                    why.append(f"{ad} in {reg}: scope ineligible")
                elif c["out_status"] != "confirmed" or not c["outcomes"]:
                    why.append(f"{ad} in {reg}: no confirmed positive outcome ({c['out_status']})")
                elif c["meets"] is None:
                    why.append(f"{ad} in {reg}: secondary {c['sec_status']}, limit cannot be established")
                elif c["meets"] is False:
                    why.append(f"{ad} in {reg}: {req['secondary_metric']} {c['sec_value']:.2f}% misses {req['secondary_operator']} {req['secondary_limit_pct']}%")
                elif c.get("extra_gate") and not c["extra_gate"]["passes"]:
                    why.append(f"{ad} in {reg}: {c['extra_gate']['metric']} gate not passed")
                elif "projected_net" in c and c["projected_net"] <= 0:
                    why.append(f"{ad} in {reg}: projected net {c['projected_net']:g} USD on a {c['block_usd']:g} USD block (not positive)")
                elif min_out and c["outcomes"] < min_out:
                    why.append(f"{ad} in {reg}: {c['outcomes']} confirmed outcomes, fewer than the {min_out} required")
                elif c.get("net") is not None and c["net"] <= 0:
                    why.append(f"{ad} in {reg}: net contribution {c['net']:g} USD (not positive)")
                else:
                    why.append(f"{ad} in {reg}: no remaining room under caps")
            return (f"No placement is funded, so the full ${float(req['budget_usd']):g} stays unallocated at {ce.as_of}. "
                    + ("; ".join(why[:6]) + "." if why else "No eligible client placement has delivery evidence."))
        parts = []
        for a in allocs:
            c = a["cell"]
            sp = ce.scopes[a["scope_id"]]
            what = f"${c['cpo']:.2f} per outcome" if obj != "net_value" and c["cpo"] else f"{c['outcomes']} outcomes on ${c['spend']:g}"
            parts.append(f"{a['ad_id']} in {sp['region']} (${a['amount']:g}; {what}, {req['secondary_metric']} {c['sec_value']:.2f}%)")
        txt = "Fund " + "; ".join(parts) + f". Each meets the {req['secondary_operator']} {req['secondary_limit_pct']}% limit on confirmed reports available at {ce.as_of}, and spend stays within scope and ad caps."
        if single:
            txt += " Only one complete signed block is booked."
        if remaining > 0 and single:
            txt += f" The other ${remaining:g} is not bookable because only one complete signed block may be reserved."
        elif remaining > 0:
            txt += f" ${remaining:g} stays unallocated because no further eligible placement with a confirmed, limit-passing result has room."
        pend = [c for c in cells.values() if c["sec_status"] == "pending" and c["ad_source"] == "campaign"]
        if pend:
            txt += f" {len(pend)} placement result(s) were still pending at the cutoff and were not used."
        return txt
