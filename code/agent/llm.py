"""Optional LLM refinement layer (Anthropic Messages API over HTTPS, stdlib only).

Disabled unless ANTHROPIC_API_KEY is set. Numeric fields (allocations, amounts, metric values,
unallocated budget) are never taken from the model: the deterministic plan stays authoritative and the
model may only rewrite the rationale, creative recommendations and the proposed-test wording. Every call
is appended to a JSONL log with real token counts from the API response so the usage report is
computed from actual usage.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from pathlib import Path

PROMPT = Path(__file__).resolve().parents[1] / "prompts" / "refine_plan.md"
DEFAULT_MODEL = os.environ.get("CAMPAIGN_AGENT_MODEL", "claude-sonnet-5-5")


class LLM:
    def __init__(self, log_path: Path, model: str = DEFAULT_MODEL, transport=None, max_retries: int = 2):
        self.key = os.environ.get("ANTHROPIC_API_KEY")
        self.base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        self.model, self.log_path, self.max_retries = model, Path(log_path), max_retries
        self._transport = transport or self._http
        self.system = PROMPT.read_text(encoding="utf-8")

    @property
    def enabled(self) -> bool:
        return bool(self.key) or self._transport is not self._http

    def _http(self, payload: dict) -> dict:
        req = urllib.request.Request(f"{self.base}/v1/messages", data=json.dumps(payload).encode(),
                                     headers={"x-api-key": self.key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())

    def refine(self, case_id: str, digest: dict, validator=None) -> dict | None:
        """Call the model; accept the answer only if ``validator(obj)`` returns no errors. Retries are limited."""
        payload = {"model": self.model, "max_tokens": 1200, "system": self.system,
                   "messages": [{"role": "user", "content": json.dumps(digest, separators=(",", ":"))}]}
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._transport(payload)
                text = "".join(b.get("text", "") for b in resp.get("content", []))
                usage = resp.get("usage", {})
                self._log({"case_id": case_id, "model": self.model, "provider": "anthropic",
                           "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"), "attempt": attempt})
                start, end = text.find("{"), text.rfind("}")
                obj = json.loads(text[start:end + 1])
                errs = validator(obj) if validator else []
                if errs:
                    self._log({"case_id": case_id, "model": self.model, "validation_failed": errs[:5], "attempt": attempt})
                    continue
                return obj
            except Exception as e:  # noqa: BLE001 - recorded, then retried a limited number of times
                self._log({"case_id": case_id, "model": self.model, "error": str(e)[:200], "attempt": attempt})
        return None

    def _log(self, rec: dict):
        rec["ts"] = time.time()
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")


TOP_KEYS = {"rationale", "creative_recommendations", "proposed_test", "next_actions"}
CREATIVE_KEYS = {"ad_variant_id", "element", "proposed_change", "reference", "reason", "source_id"}
TEST_KEYS = {"arms", "varied", "held_fixed", "decision_rule"}
_NUM = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in _NUM.findall(text)}


def make_validator(plan: dict, request: dict, valid_sources: set[str], outstanding_ids: set[str]):
    """Strict structural + grounding validation for a model answer. Unknown fields are rejected."""
    ad_ids = {a["ad_variant_id"] for a in plan["allocations_json"]} | {m["ad_variant_id"] for m in plan["decision_metrics_json"]}
    known_numbers = _numbers(json.dumps(plan) + " " + json.dumps(request))
    sec = request["secondary_metric"]

    def validate(obj) -> list[str]:
        errs = []
        if not isinstance(obj, dict):
            return ["response is not a JSON object"]
        extra = set(obj) - TOP_KEYS
        if extra:
            errs.append(f"unexpected keys {sorted(extra)}")
        r = obj.get("rationale")
        if r is None:
            errs.append("missing required key 'rationale'")
        else:
            if not isinstance(r, str) or not 40 <= len(r) <= 1200:
                errs.append("rationale must be a string of 40-1200 chars")
            else:
                bad = _numbers(r) - known_numbers
                if bad:
                    errs.append(f"rationale contains numbers not in the evidence: {sorted(bad)[:4]}")
        recs = obj.get("creative_recommendations")
        if recs is not None:
            if not isinstance(recs, list):
                errs.append("creative_recommendations must be an array")
            else:
                for i, c in enumerate(recs):
                    if not isinstance(c, dict):
                        errs.append(f"creative[{i}] not an object"); continue
                    if set(c) - CREATIVE_KEYS:
                        errs.append(f"creative[{i}] unexpected keys {sorted(set(c) - CREATIVE_KEYS)}")
                    if not isinstance(c.get("element"), str) or not isinstance(c.get("proposed_change"), str):
                        errs.append(f"creative[{i}] needs string element and proposed_change")
                    if c.get("source_id") not in valid_sources:
                        errs.append(f"creative[{i}] source_id not an evidence id of this case")
                    if c.get("ad_variant_id") is not None and c.get("ad_variant_id") not in ad_ids:
                        errs.append(f"creative[{i}] ad_variant_id not part of this case")
        pt = obj.get("proposed_test")
        if pt is not None:
            if not isinstance(pt, dict) or set(pt) - TEST_KEYS:
                errs.append("proposed_test must be an object with only arms/varied/held_fixed/decision_rule")
            else:
                for k in ("arms", "varied", "held_fixed"):
                    if k in pt and not (isinstance(pt[k], list) and pt[k] and all(isinstance(x, str) for x in pt[k])):
                        errs.append(f"proposed_test.{k} must be a non-empty array of strings")
                if len(pt.get("arms", [])) < 2:
                    errs.append("proposed_test needs at least two arms")
                if not isinstance(pt.get("decision_rule"), str) or sec not in pt.get("decision_rule", ""):
                    errs.append("decision_rule must be a string naming the secondary metric")
        na = obj.get("next_actions")
        if na is not None:
            if not isinstance(na, list):
                errs.append("next_actions must be an array")
            else:
                for i, a in enumerate(na):
                    if not isinstance(a, dict) or set(a) != {"for", "action"} or not isinstance(a.get("action"), str) or len(a["action"]) > 300:
                        errs.append(f"next_actions[{i}] must be {{for, action}} with action <= 300 chars")
                    elif a["for"] not in outstanding_ids:
                        errs.append(f"next_actions[{i}] refers to an unknown open question {a['for']!r}")
        return errs
    return validate


def merge(plan: dict, refined: dict | None, valid_sources: set[str] | None = None) -> dict:
    """Apply an ALREADY VALIDATED model answer. Numeric fields (allocations, metrics, budget) are never touched."""
    if not refined:
        return plan
    if isinstance(refined.get("rationale"), str):
        cov = plan["rationale"][plan["rationale"].find("Evidence coverage:"):] if "Evidence coverage:" in plan["rationale"] else ""
        plan["rationale"] = (refined["rationale"].rstrip() + " " + cov).strip()
    recs = refined.get("creative_recommendations")
    if isinstance(recs, list) and recs and plan["creative_recommendations_json"]:
        plan["creative_recommendations_json"] = recs
    pt = refined.get("proposed_test")
    if isinstance(pt, dict):
        for c in plan["comparisons_json"]:
            if c.get("status") == "proposed":
                c.update({k: pt[k] for k in TEST_KEYS if k in pt})
    na = refined.get("next_actions")
    if isinstance(na, list) and na:
        plan["rationale"] += " Next evidence to request: " + "; ".join(a["action"] for a in na[:2])
    return plan


def usage_report(log_path: Path, n_requests: int, price_in: float | None, price_out: float | None) -> str:
    """Render usage_report.md from the real call log. Prices (USD per 1M tokens) must be supplied by the caller."""
    calls = []
    if Path(log_path).exists():
        with open(log_path, encoding="utf-8") as f:
            calls = [json.loads(l) for l in f if l.strip()]
    ok = [c for c in calls if c.get("input_tokens") is not None]
    lines = ["# Token usage and cost report", ""]
    if not ok:
        lines += ["No model calls were made in the run that produced the submitted `output.csv`.",
                  "The run used the deterministic engine only (SQLite retrieval, exact metric recomputation, constrained allocation, rule-based text).",
                  "", "| Provider | Model | Calls | Input tokens | Output tokens | Total tokens |", "| --- | --- | --- | --- | --- | --- |",
                  "| none | none | 0 | 0 | 0 | 0 |", "", f"Requests in run: {n_requests}. Average tokens per request: 0. Estimated total cost: $0.00. Estimated cost per request: $0.00.",
                  "", "The optional LLM layer (`code/agent/llm.py`, enabled by `ANTHROPIC_API_KEY`) was not exercised against a live API in this run."]
        return "\n".join(lines) + "\n"
    by: dict[tuple, list] = {}
    for c in ok:
        by.setdefault((c["provider"], c["model"]), []).append(c)
    lines += ["| Provider | Model | Calls | Input tokens | Output tokens | Total tokens |", "| --- | --- | --- | --- | --- | --- |"]
    ti = to = 0
    for (p, m), cs in by.items():
        i, o = sum(c["input_tokens"] for c in cs), sum(c["output_tokens"] for c in cs)
        ti, to = ti + i, to + o
        lines.append(f"| {p} | {m} | {len(cs)} | {i} | {o} | {i + o} |")
    lines += ["", f"Requests in run: {n_requests}. Total calls: {len(ok)} (failed calls logged: {len(calls) - len(ok)}).",
              f"Total tokens: {ti + to}. Average tokens per request: {(ti + to) / max(n_requests, 1):.1f}."]
    if price_in is not None and price_out is not None:
        cost = ti / 1e6 * price_in + to / 1e6 * price_out
        lines.append(f"Estimated total cost: ${cost:.4f} (at ${price_in}/M input, ${price_out}/M output tokens, supplied by the operator). Per request: ${cost / max(n_requests, 1):.5f}.")
    else:
        lines.append("Estimated cost: not computed because no prices were supplied (set --price-in/--price-out).")
    return "\n".join(lines) + "\n"
