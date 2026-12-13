"""Independent evaluator for generated campaign plans.

Deliberately does NOT import the agent package: every check recomputes its
numbers straight from the supplied SQLite/CSV files so a bug in the agent's
evidence layer cannot hide itself.

Usage: python3 code/evaluation/main.py [--output output.csv] [--requests PATH]
                                       [--report code/evaluation/evaluation.md]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "dataset"
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = HEADER[1:2] + HEADER[3:7]
TOL = 0.011


def conn(name):
    c = sqlite3.connect(f"file:{DATA / (name + '.sqlite')}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


DB = {n: conn(n) for n in ["ads", "case_scopes", "ad_limits", "delivery_report", "outcome_reports",
                           "secondary_reports", "ab_tests", "video_segment_metrics"]}


def rows(db, sql, args=()):
    return [dict(r) for r in DB[db].execute(sql, args)]


def cents(x):
    return int(round(float(x) * 100))


class Verdict:
    def __init__(self, case_id):
        self.case_id, self.issues, self.warnings, self.checks, self.evidence = case_id, [], [], {}, []

    def check(self, name, ok, detail=""):
        self.checks[name] = bool(ok)
        if not ok:
            self.issues.append(f"{name}: {detail}")

    def warn(self, msg):
        self.warnings.append(msg)

    @property
    def verdict(self):
        return "FAIL" if self.issues else ("PASS_WITH_WARNINGS" if self.warnings else "PASS")


# ---------------------------------------------------------------- recomputation
def latest(rs, as_of):
    vis = [r for r in rs if r["reported_on"] <= as_of]
    if not vis:
        return None
    vis.sort(key=lambda r: (r["reported_on"], r.get("settles_on") is None))
    return vis[-1]


def recompute_cell(req, ad, scope):
    """Pooled spend / outcomes / secondary for one (ad, scope) from raw tables."""
    as_of = req["as_of"]
    dels = rows("delivery_report", "select * from delivery_report where ad_id=? and scope_id=? and delivery_date<=?", (ad, scope, as_of))
    spend, outs, sn, sd, o_ok, s_ok = 0.0, 0, 0, 0, bool(dels), bool(dels)
    o_pending = s_pending = False
    for d in dels:
        spend += d["spend_usd"]
        o = latest(rows("outcome_reports", "select * from outcome_reports where delivery_id=? and event=?", (d["delivery_id"], req["success_event"])), as_of)
        if o is None:
            o_ok = False
        elif o["count"] is None:
            o_ok, o_pending = False, True
        else:
            outs += o["count"]
        s = latest(rows("secondary_reports", "select * from secondary_reports where delivery_id=? and metric=?", (d["delivery_id"], req["secondary_metric"])), as_of)
        if s is None:
            s_ok = False
        elif s["numerator"] is None:
            s_ok, s_pending = False, True
        else:
            sn += s["numerator"]
            sd += s["denominator"]
    return {"n_del": len(dels), "spend": spend, "outcomes": outs if o_ok else None, "o_pending": o_pending,
            "sec_rate": (sn / sd * 100) if (s_ok and sd) else None, "s_pending": s_pending, "sn": sn, "sd": sd,
            "sec_known": s_ok and sd > 0}


def meets(req, rate):
    if rate is None:
        return None
    lim = float(req["secondary_limit_pct"])
    return rate <= lim + 1e-9 if req["secondary_operator"] == "<=" else rate >= lim - 1e-9


def current_ad_limit(req, scope, ad):
    ls = [l for l in rows("ad_limits", "select * from ad_limits where scope_id=? and ad_id=?", (scope, ad))
          if l["reported_on"] <= req["as_of"] and l["effective_on"] <= req["as_of"]]
    ls.sort(key=lambda l: (l["effective_on"], l["reported_on"], l["limit_id"]))
    return ls[-1] if ls else None


ID_TABLES = [
    (re.compile(r"^scope_\d+$"), "case_scopes", "scope_id"),
    (re.compile(r"^delivery_\d+$"), "delivery_report", "delivery_id"),
    (re.compile(r"^outcome-report_\d+$"), "outcome_reports", "report_id"),
    (re.compile(r"^secondary-report_\d+$"), "secondary_reports", "report_id"),
    (re.compile(r"^ad-limit_\d+$"), "ad_limits", "limit_id"),
    (re.compile(r"^ab-test_\d+$"), "ab_tests", "comparison_id"),
    (re.compile(r"^video-segment_\d+$"), "video_segment_metrics", "segment_report_id"),
    (re.compile(r"^ad_\d+$"), "ads", "ad_id"),
]


def evaluate_case(req, out):
    v = Verdict(req["case_id"])
    as_of, budget = req["as_of"], float(req["budget_usd"])
    scopes = {s["scope_id"]: s for s in rows("case_scopes", "select * from case_scopes where case_id=?", (req["case_id"],))}
    parsed = {}
    for c in JSON_COLS:
        try:
            parsed[c] = json.loads(out[c])
            if not isinstance(parsed[c], list):
                raise ValueError("not an array")
        except Exception as e:  # noqa: BLE001
            v.check(f"json:{c}", False, str(e))
            parsed[c] = []
    v.check("single_line_cells", all("\n" not in out[c] for c in JSON_COLS))
    allocs = parsed["allocations_json"]

    # --- C. allocation ------------------------------------------------
    total = sum(cents(a.get("allocation_usd", 0)) for a in allocs)
    v.check("budget_reconciles", total + cents(out["unallocated_budget_usd"]) == cents(budget),
            f"allocated {total/100} + unallocated {out['unallocated_budget_usd']} != {budget}")
    v.check("no_overspend", total <= cents(budget))
    per_scope, per_cell = defaultdict(int), defaultdict(int)
    camp_ads = {a["ad_id"]: a for a in rows("ads", "select * from ads where campaign_id=?", (req["campaign_id"],))}
    for a in allocs:
        ad, sc, amt = a.get("ad_variant_id"), a.get("scope", {}).get("scope_id"), cents(a.get("allocation_usd", 0))
        per_scope[sc] += amt
        per_cell[(ad, sc)] += amt
        v.check(f"scope_belongs_to_case:{sc}", sc in scopes, "scope not listed for this case")
        v.check(f"scope_eligible:{sc}", sc in scopes and scopes[sc]["eligible"] == 1, "ineligible scope funded")
        v.check(f"ad_in_campaign:{ad}", ad in camp_ads and camp_ads[ad]["ad_source"] == "campaign", "ad is not a client campaign ad")
        v.check(f"positive_amount:{ad}/{sc}", amt > 0)
        if sc in scopes and ad in camp_ads:
            rc = recompute_cell(req, ad, sc)
            v.check(f"has_confirmed_result:{ad}/{sc}", rc["outcomes"] is not None and rc["outcomes"] > 0,
                    "funded without a confirmed positive outcome at the cutoff")
            mt = meets(req, rc["sec_rate"])
            v.check(f"secondary_limit_met:{ad}/{sc}", mt is True,
                    f"secondary rate {rc['sec_rate']} vs {req['secondary_operator']} {req['secondary_limit_pct']} (pending={rc['s_pending']})")
            lim = current_ad_limit(req, sc, ad)
            if lim and lim["max_spend_usd"] is not None:
                v.check(f"ad_limit:{ad}/{sc}", amt <= cents(lim["max_spend_usd"]), f"{amt/100} > ad limit {lim['max_spend_usd']}")
    for sc, amt in per_scope.items():
        cap = scopes.get(sc, {}).get("max_spend_usd")
        if cap is not None:
            v.check(f"scope_cap:{sc}", amt <= cents(cap), f"{amt/100} > cap {cap}")

    # --- B. metrics ---------------------------------------------------
    metrics_checked = 0
    for m in parsed["decision_metrics_json"]:
        ad, sc = m.get("ad_variant_id"), m.get("scope", {}).get("scope_id")
        if sc not in scopes:
            v.check(f"metric_scope:{sc}", False, "metric references a scope outside this case")
            continue
        rc = recompute_cell(req, ad, sc)
        p, s = m["primary"], m["secondary"]
        if rc["outcomes"] is not None and req["objective"] == "cost_per_outcome" and rc["outcomes"]:
            exp = rc["spend"] / rc["outcomes"]
            v.check(f"primary_value:{ad}/{sc}", p.get("value") is not None and abs(p["value"] - exp) <= TOL, f"{p.get('value')} vs recomputed {exp:.4f}")
            v.check(f"spend_value:{ad}/{sc}", abs(m.get("spend_usd", rc["spend"]) - rc["spend"]) <= TOL)
        if rc["outcomes"] is not None and req["objective"] == "max_confirmed_outcomes":
            v.check(f"primary_value:{ad}/{sc}", p.get("value") == rc["outcomes"])
        if rc["outcomes"] is None:
            v.check(f"primary_not_confirmed:{ad}/{sc}", p.get("status") != "confirmed" or p.get("value") is None, "reported confirmed primary where none exists at cutoff")
        if rc["sec_rate"] is not None:
            v.check(f"secondary_value:{ad}/{sc}", s.get("value") is not None and abs(s["value"] - rc["sec_rate"]) <= TOL, f"{s.get('value')} vs {rc['sec_rate']:.4f}")
            v.check(f"secondary_meets_flag:{ad}/{sc}", s.get("meets_limit") == meets(req, rc["sec_rate"]))
            v.check(f"secondary_status:{ad}/{sc}", s.get("status") == "confirmed")
        else:
            v.check(f"secondary_unknown:{ad}/{sc}", s.get("meets_limit") is None and s.get("value") is None,
                    "value or pass/fail claimed without a settled report at cutoff")
            if rc["s_pending"]:
                v.check(f"secondary_pending_status:{ad}/{sc}", s.get("status") == "pending")
        v.check(f"operator_limit:{ad}/{sc}", s.get("operator") == req["secondary_operator"] and abs(float(s.get("limit", -1)) - float(req["secondary_limit_pct"])) < 1e-9)
        metrics_checked += 1
    v.checks["metrics_checked"] = metrics_checked > 0 or not allocs

    # --- independent optimum for linear objectives -------------------------
    if req["objective"] in ("cost_per_outcome", "max_confirmed_outcomes") and not re.search(r"complete block|full-budget alternatives|No partial|at least \d+ confirmed outcomes", req["question"], re.I):
        opt = independent_optimum(req, scopes, camp_ads, budget)
        got = 0.0
        for (ad, sc), amt in per_cell.items():
            rc = recompute_cell(req, ad, sc)
            if rc["outcomes"] and rc["spend"]:
                got += amt / 100 * rc["outcomes"] / rc["spend"]
        v.check("allocation_optimal", got >= opt - 1e-6, f"projected outcomes {got:.3f} < independent optimum {opt:.3f}")

    # --- A. evidence ---------------------------------------------------
    delivery_ids_case = {d["delivery_id"] for d in rows("delivery_report", f"select delivery_id from delivery_report where scope_id in ({','.join('?'*len(scopes))})", tuple(scopes))} if scopes else set()
    bad = []
    for e in parsed["evidence_refs_json"]:
        sid = e.get("source_id", "")
        if sid == req["case_id"]:
            continue
        hit = False
        for pat, tbl, col in ID_TABLES:
            if pat.match(sid):
                hit = bool(rows(tbl, f"select 1 from {tbl} where {col}=? limit 1", (sid,)))
                if hit:
                    if tbl == "outcome_reports":
                        r = rows(tbl, "select delivery_id, reported_on from outcome_reports where report_id=?", (sid,))[0]
                        if r["reported_on"] > as_of or r["delivery_id"] not in delivery_ids_case:
                            bad.append(f"{sid} post-cutoff or outside case")
                    if tbl == "secondary_reports":
                        r = rows(tbl, "select delivery_id, reported_on from secondary_reports where report_id=?", (sid,))[0]
                        if r["reported_on"] > as_of or r["delivery_id"] not in delivery_ids_case:
                            bad.append(f"{sid} post-cutoff or outside case")
                    if tbl == "delivery_report" and sid not in delivery_ids_case:
                        d = rows(tbl, "select ad_id, delivery_date from delivery_report where delivery_id=?", (sid,))[0]
                        peer = rows("ads", "select 1 from ads where ad_id=? and campaign_id=? and ad_source='peer'", (d["ad_id"], req["campaign_id"]))
                        if not (peer and d["delivery_date"] <= as_of):
                            bad.append(f"{sid} outside case (not a peer delivery of this campaign before the cutoff)")
                    if tbl == "case_scopes":
                        r = rows(tbl, "select case_id from case_scopes where scope_id=?", (sid,))[0]
                        if r["case_id"] != req["case_id"]:
                            bad.append(f"{sid} belongs to {r['case_id']}")
                break
        if not hit:
            bad.append(f"{sid} unknown")
    v.check("evidence_refs_valid_and_cutoff_safe", not bad, "; ".join(bad[:4]))
    v.check("evidence_cites_case", any(e.get("source_id") == req["case_id"] for e in parsed["evidence_refs_json"]))
    v.evidence = [e["source_id"] for e in parsed["evidence_refs_json"]][:8]

    # --- D. creative -----------------------------------------------------
    for c in parsed["creative_recommendations_json"]:
        ad = c.get("ad_variant_id")
        if ad is not None:
            v.check(f"creative_ad_exists:{ad}", ad in camp_ads or bool(rows("ads", "select 1 from ads where ad_id=?", (ad,))))
        sid = c.get("source_id", "")
        if sid.startswith("video-segment_"):
            seg = rows("video_segment_metrics", "select * from video_segment_metrics where segment_report_id=?", (sid,))
            ok = bool(seg) and seg[0]["reported_on"] <= as_of
            if ok and c.get("reference"):
                a, b = c["reference"].split("–")
                ok = _ts(a) == seg[0]["segment_start_ms"] and _ts(b) == seg[0]["segment_end_ms"]
            v.check(f"creative_timestamp:{sid}", ok, "timestamp does not match the cited segment or segment is post-cutoff")
        if ad is not None:
            v.check(f"creative_cited:{ad}", any(e.get("source_id") in (sid, ad) for e in parsed["evidence_refs_json"]) or not sid)

    # --- A2. coverage statement + funded-cell citations ------------------------------------
    rat = out["rationale"]
    v.check("coverage_statement_present", "Evidence coverage:" in rat, "rationale lacks the evidence-coverage statement")
    if allocs:
        v.check("no_incomplete_plan_funded", "INCOMPLETE" not in rat, "plan funds placements while declaring evidence coverage incomplete")
    ref_ids = {e.get("source_id") for e in parsed["evidence_refs_json"]}
    for (ad, sc) in per_cell:
        dl = {d["delivery_id"] for d in rows("delivery_report", "select delivery_id from delivery_report where ad_id=? and scope_id=? and delivery_date<=?", (ad, sc, as_of))}
        v.check(f"funded_cell_cited:{ad}/{sc}", bool(dl & ref_ids), "funded placement has no delivery citation")
    # independent media verification for creative citations (own ffprobe call, never filename-based)
    import subprocess
    for c in parsed["creative_recommendations_json"]:
        sid = c.get("source_id", "")
        if sid.startswith("video-segment_") and c.get("ad_variant_id"):
            ad_row = rows("ads", "select media_path from ads where ad_id=?", (c["ad_variant_id"],))
            seg = rows("video_segment_metrics", "select segment_end_ms, delivery_id from video_segment_metrics where segment_report_id=?", (sid,))
            f = DATA / ad_row[0]["media_path"].splitlines()[0] if ad_row and ad_row[0]["media_path"] else None
            ok = bool(f and f.exists() and seg)
            if ok:
                p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True)
                try:
                    ok = seg[0]["segment_end_ms"] / 1000 <= float(p.stdout.strip()) + 0.05
                except ValueError:
                    ok = False
            v.check(f"creative_video_window_inside_real_video:{sid}", ok, "cited window is not inside the real video file, or the file cannot be probed")

    # --- E. comparisons -------------------------------------------------------
    unalloc = float(out["unallocated_budget_usd"])
    for c in parsed["comparisons_json"]:
        if c.get("status") == "analyzed":
            tid = c.get("comparison_id")
            ab = rows("ab_tests", "select * from ab_tests where comparison_id=?", (tid,))
            v.check(f"ab_exists:{tid}", bool(ab))
            v.check(f"ab_cutoff:{tid}", all(r["reported_on"] <= as_of for r in ab) if ab else False, "comparison published after cutoff")
            v.check(f"ab_scoped:{tid}", all(r["delivery_id"] in delivery_ids_case for r in ab) if ab else False, "comparison arms outside this case")
        elif c.get("status") == "proposed":
            v.check("proposed_no_id", c.get("comparison_id") is None)
            v.check("proposed_has_rule", bool(c.get("decision_rule")) and len(c.get("arms", [])) >= 2 and bool(c.get("varied")) and bool(c.get("held_fixed")))
            if "estimated_cost_usd" in c:
                v.check("test_available_matches_unallocated", abs(c["available_for_test_usd"] - unalloc) <= TOL)
                v.check("test_fits_budget_consistent", c["fits_budget"] == (c["estimated_cost_usd"] <= unalloc + 1e-9))
        else:
            v.check("comparison_status", False, f"unknown status {c.get('status')}")
    if re.search(r"at least \$\d+(\.\d+)? of media per arm|\$\d+(\.\d+)? of media for each arm|\$\d+(\.\d+)?-per-arm minimum", req["question"]):
        v.check("test_cost_present", any("estimated_cost_usd" in c for c in parsed["comparisons_json"]), "request gives test prices but no cost estimate")
    # --- warnings (quality, not hard errors) ----------------------------------------
    if not allocs and unalloc == budget:
        v.warn("nothing funded: confirm no eligible placement passes the secondary limit")
    if len(out["rationale"]) < 40:
        v.warn("rationale very short")
    return v


def _ts(t):
    m, s = t.split(":")
    return int(round((int(m) * 60 + float(s)) * 1000))


def independent_optimum(req, scopes, camp_ads, budget):
    """Fractional-knapsack optimum written separately from the agent's greedy."""
    cells = []
    for (ad, sc) in {(d["ad_id"], d["scope_id"]) for d in rows("delivery_report", f"select ad_id, scope_id from delivery_report where scope_id in ({','.join('?'*len(scopes))})", tuple(scopes))} if scopes else []:
        if ad not in camp_ads or camp_ads[ad]["ad_source"] != "campaign" or scopes[sc]["eligible"] != 1:
            continue
        rc = recompute_cell(req, ad, sc)
        if not rc["outcomes"] or not rc["spend"] or meets(req, rc["sec_rate"]) is not True:
            continue
        caps = [x for x in [scopes[sc]["max_spend_usd"], (current_ad_limit(req, sc, ad) or {}).get("max_spend_usd")] if x is not None]
        cells.append((rc["outcomes"] / rc["spend"], ad, sc, min(caps) if caps else budget))
    cells.sort(reverse=True)
    left, scope_left, total = budget, {s: scopes[s]["max_spend_usd"] for s in scopes}, 0.0
    for eff, ad, sc, cap in cells:
        room = min(left, cap, scope_left[sc] if scope_left[sc] is not None else left)
        if room <= 0:
            continue
        room = int(room * 100 + 1e-6) / 100
        total += room * eff
        left -= room
        if scope_left[sc] is not None:
            scope_left[sc] -= room
    return total


# ---------------------------------------------------------------- driver
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(ROOT / "output.csv"))
    ap.add_argument("--requests", default=str(DATA / "marketing_requests.csv"))
    ap.add_argument("--report", default=str(Path(__file__).resolve().parent / "evaluation.md"))
    a = ap.parse_args()
    reqs = list(csv.DictReader(open(a.requests, newline="", encoding="utf-8")))
    with open(a.output, newline="", encoding="utf-8") as f:
        rd = csv.reader(f)
        header = next(rd)
        outs = [dict(zip(header, r)) for r in rd]
    raw = Path(a.output).read_bytes()
    global_checks = {
        "header_exact": header == HEADER,
        "row_count": len(outs) == len(reqs),
        "case_coverage": [o["case_id"] for o in outs] == [r["case_id"] for r in reqs],
        "unique_case_ids": len({o["case_id"] for o in outs}) == len(outs),
        "lf_line_endings": b"\r\n" not in raw,
        "utf8": True,
    }
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        global_checks["utf8"] = False
    by = {o["case_id"]: o for o in outs}
    verdicts = []
    for r in reqs:
        if r["case_id"] not in by:
            v = Verdict(r["case_id"]); v.check("row_present", False, "missing row"); verdicts.append(v); continue
        verdicts.append(evaluate_case(r, by[r["case_id"]]))
    cnt = Counter(v.verdict for v in verdicts)
    fail_kinds = Counter(i.split(":")[0] for v in verdicts for i in v.issues)
    lines = ["# Evaluation report", "",
             f"Output evaluated: `{Path(a.output).name}` against `{Path(a.requests).name}` ({len(reqs)} requests).",
             "The evaluator (`code/evaluation/main.py`) recomputes every metric from the raw SQLite tables and does not import the agent.", "",
             "## Global checks", ""]
    lines += [f"- {k}: {'PASS' if ok else 'FAIL'}" for k, ok in global_checks.items()]
    lines += ["", "## Summary", "", f"- PASS: {cnt['PASS']}", f"- PASS_WITH_WARNINGS: {cnt['PASS_WITH_WARNINGS']}", f"- FAIL: {cnt['FAIL']}", ""]
    if fail_kinds:
        lines += ["Most common failing checks: " + ", ".join(f"{k} ({n})" for k, n in fail_kinds.most_common(8)), ""]
    lines += ["## Per-case verdicts", "",
              "Each verdict lists the checks run (evidence, metrics, allocation, creative, comparison), issues, and the evidence ids relied on.", ""]
    for v in verdicts:
        n_ok = sum(1 for k, ok in v.checks.items() if ok is True)
        n = sum(1 for ok in v.checks.values() if isinstance(ok, bool))
        reason = ("all recomputed values, caps, cutoff and schema checks agree with the plan" if v.verdict == "PASS"
                  else "; ".join(v.issues[:3] + v.warnings[:2]))
        lines.append(f"- **{v.case_id}** — {v.verdict} ({n_ok}/{n} checks). Issues: {'; '.join(v.issues[:3]) or 'none'}. "
                     f"Warnings: {'; '.join(v.warnings) or 'none'}. Evidence: {', '.join(v.evidence[:5])}. Reason: {reason}.")
    Path(a.report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(dict(cnt), global_checks)
    return 0 if all(global_checks.values()) and not cnt["FAIL"] else 1


if __name__ == "__main__":
    sys.exit(main())
