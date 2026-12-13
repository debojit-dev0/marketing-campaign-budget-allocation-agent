"""Run the campaign agent over marketing_requests.csv and write output.csv.

Usage: python3 code/main.py [--sample] [--out PATH] [--limit N]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent.data import Dataset  # noqa: E402
from agent.planner import Planner  # noqa: E402
from agent.llm import LLM, make_validator, merge, usage_report  # noqa: E402

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def dumps(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--dataset", default=None)
    ap.add_argument("--use-llm", action="store_true", help="refine text fields with the LLM layer (needs ANTHROPIC_API_KEY)")
    ap.add_argument("--price-in", type=float, default=None, help="USD per 1M input tokens (operator supplied)")
    ap.add_argument("--price-out", type=float, default=None, help="USD per 1M output tokens (operator supplied)")
    a = ap.parse_args()
    ds = Dataset(a.dataset)
    planner = Planner(ds)
    reqs = ds.requests(sample=a.sample)[: a.limit]
    eval_dir = Path(__file__).resolve().parent / "evaluation"
    log_path = eval_dir / "llm_calls.jsonl"
    llm = LLM(log_path) if a.use_llm else None
    if a.use_llm and not llm.enabled:
        sys.exit("--use-llm needs ANTHROPIC_API_KEY; refusing to continue silently without it")
    if a.use_llm and log_path.exists():
        log_path.unlink()
    traces = eval_dir.parent / "traces"
    traces.mkdir(exist_ok=True)
    trace_f = open(traces / "agent_traces.jsonl", "w", encoding="utf-8")
    out = Path(a.out) if a.out else Path(__file__).resolve().parents[1] / ("output_sample.csv" if a.sample else "output.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(COLUMNS)
        for r in reqs:
            p = planner.plan(r)
            audit = p.pop("_audit", None)
            trace_f.write(json.dumps({"case_id": r["case_id"], "as_of": r["as_of"], "audit": audit, "plan": p}, ensure_ascii=False, separators=(",", ":")) + "\n")
            if llm:
                valid = {e["source_id"] for e in p["evidence_refs_json"]}
                outst = {o["id"] for o in (audit or {}).get("coverage", {}).get("outstanding", [])}
                validator = make_validator(p, r, valid, outst)
                p = merge(p, llm.refine(r["case_id"], {"request": r, "plan": p, "coverage": {"outstanding": sorted(outst)}}, validator))
            w.writerow([p["case_id"], dumps(p["allocations_json"]), p["unallocated_budget_usd"],
                        dumps(p["decision_metrics_json"]), dumps(p["creative_recommendations_json"]),
                        dumps(p["comparisons_json"]), dumps(p["evidence_refs_json"]), p["rationale"]])
    trace_f.close()
    if not a.sample and a.limit is None:
        (eval_dir / "usage_report.md").write_text(usage_report(log_path, len(reqs), a.price_in, a.price_out), encoding="utf-8")
    print(f"wrote {len(reqs)} rows to {out}")


if __name__ == "__main__":
    main()
