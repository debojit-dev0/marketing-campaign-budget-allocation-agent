"""MOCKED model-response validation. No live API is ever contacted here.

Every response below is scripted through a fake transport, so these tests prove the validator/retry/merge logic only.
They say nothing about how a real model would behave.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
from agent.data import Dataset  # noqa: E402
from agent.llm import LLM, make_validator, merge, usage_report  # noqa: E402
from agent.planner import Planner  # noqa: E402

DS = Dataset()
REQ = {r["case_id"]: r for r in DS.requests(sample=True)}["case_02"]  # has a pending alternative => an open question
PLAN = Planner(DS).plan(REQ)
AUDIT = PLAN.pop("_audit")
SOURCES = {e["source_id"] for e in PLAN["evidence_refs_json"]}
OPEN = {o["id"] for o in AUDIT["coverage"]["outstanding"]}
GOOD = {"rationale": "Chicago ad_04 and New York ad_05 stay within their caps and meet the 8 percent limit; 17 dollars stay unallocated.",
        "creative_recommendations": [],
        "next_actions": [{"for": sorted(OPEN)[0], "action": "Request the report that settles on the stated date before changing the plan."}]}


def scripted(responses, calls):
    it = iter(responses)

    def transport(payload):
        calls.append(payload)
        r = next(it)
        if isinstance(r, Exception):
            raise r
        text = r if isinstance(r, str) else json.dumps(r)
        return {"content": [{"text": text}], "usage": {"input_tokens": 1000, "output_tokens": 100}}
    return transport


def run(responses, max_retries=2):
    calls = []
    log = Path(tempfile.mkdtemp()) / "calls.jsonl"
    llm = LLM(log, model="mock-model", transport=scripted(responses, calls), max_retries=max_retries)
    out = llm.refine(REQ["case_id"], {"x": 1}, make_validator(PLAN, REQ, SOURCES, OPEN))
    lines = []
    if log.exists():
        with open(log, encoding="utf-8") as f:
            lines = [json.loads(l) for l in f]
    return out, calls, lines


class MockedValidation(unittest.TestCase):
    def rejects(self, resp, needle):
        v = make_validator(PLAN, REQ, SOURCES, OPEN)(resp)
        self.assertTrue(v, f"validator accepted {resp}")
        self.assertIn(needle, " ".join(v))

    # ---- structural failures
    def test_malformed_json_is_retried_then_dropped(self):
        out, calls, log = run(["this is not json {{{", "{'single': 'quotes'}", "```json oops"])
        self.assertIsNone(out)
        self.assertEqual(len(calls), 3)  # 1 try + 2 retries, then stop
        self.assertEqual(sum("error" in l for l in log), 3)           # every parse failure recorded
        self.assertEqual(sum("input_tokens" in l for l in log), 3)    # billed tokens still counted

    def test_non_object_json(self):
        self.rejects([1, 2], "not a JSON object")

    def test_missing_required_key(self):
        self.rejects({}, "missing required key 'rationale'")
        self.rejects({"creative_recommendations": []}, "rationale")

    def test_wrong_types(self):
        self.rejects({"rationale": 5}, "rationale must be a string")
        self.rejects({**GOOD, "next_actions": "do it"}, "next_actions must be an array")
        self.rejects({**GOOD, "creative_recommendations": {"a": 1}}, "must be an array")

    def test_missing_nested_keys(self):
        self.rejects({**GOOD, "creative_recommendations": [{"source_id": sorted(SOURCES)[0]}]}, "needs string element and proposed_change")
        self.rejects({**GOOD, "next_actions": [{"for": sorted(OPEN)[0]}]}, "next_actions[0]")

    def test_unexpected_keys_top_level_and_nested(self):
        self.rejects({**GOOD, "decision": "compliant"}, "unexpected keys")
        self.rejects({**GOOD, "allocations_json": [{"ad_variant_id": "ad_04"}]}, "unexpected keys")
        src = sorted(SOURCES)[0]
        self.rejects({**GOOD, "creative_recommendations": [{"element": "e", "proposed_change": "c", "source_id": src, "approved": True}]}, "unexpected keys")
        self.rejects({**GOOD, "proposed_test": {"arms": ["a", "b"], "decision_rule": "kit_request_rejection_rate", "budget": 1}}, "proposed_test must be an object")

    # ---- grounding failures
    def test_fabricated_evidence_id(self):
        self.rejects({**GOOD, "creative_recommendations": [{"element": "e", "proposed_change": "c", "source_id": "outcome-report_999999"}]}, "source_id not an evidence id")

    def test_fabricated_ad_id(self):
        src = sorted(SOURCES)[0]
        self.rejects({**GOOD, "creative_recommendations": [{"ad_variant_id": "ad_9999", "element": "e", "proposed_change": "c", "source_id": src}]}, "ad_variant_id not part of this case")

    def test_unsupported_numeric_values(self):
        self.rejects({"rationale": "Move 4321 dollars into Chicago because it will certainly deliver 987 extra requests this week."}, "numbers not in the evidence")

    def test_next_action_for_unknown_question(self):
        self.rejects({**GOOD, "next_actions": [{"for": "pending:ad_x/scope_y", "action": "x"}]}, "unknown open question")

    def test_test_proposal_needs_two_arms_and_secondary_metric(self):
        self.rejects({**GOOD, "proposed_test": {"arms": ["only one"], "decision_rule": "kit_request_rejection_rate stays low"}}, "at least two arms")
        self.rejects({**GOOD, "proposed_test": {"arms": ["a", "b"], "decision_rule": "switch if cheaper"}}, "naming the secondary metric")

    # ---- accepted paths
    def test_valid_response_is_accepted_and_numbers_are_untouched(self):
        out, calls, log = run([GOOD])
        self.assertEqual(out, GOOD)
        self.assertEqual(len(calls), 1)
        self.assertEqual((log[0]["input_tokens"], log[0]["output_tokens"]), (1000, 100))
        before = json.dumps([PLAN["allocations_json"], PLAN["decision_metrics_json"], PLAN["unallocated_budget_usd"]], sort_keys=True)
        merged = merge(copy.deepcopy(PLAN), out)
        self.assertEqual(before, json.dumps([merged["allocations_json"], merged["decision_metrics_json"], merged["unallocated_budget_usd"]], sort_keys=True))
        self.assertIn("Evidence coverage:", merged["rationale"])  # deterministic coverage sentence is preserved
        self.assertIn("Next evidence to request", merged["rationale"])

    def test_invalid_then_valid_uses_retry(self):
        out, calls, log = run([{"decision": "compliant"}, GOOD])
        self.assertEqual(out, GOOD)
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("validation_failed" in l for l in log))

    def test_always_invalid_never_silently_accepted(self):
        out, calls, _ = run([{"decision": "compliant"}] * 3)
        self.assertIsNone(out)
        self.assertEqual(merge(copy.deepcopy(PLAN), out)["rationale"], PLAN["rationale"])  # deterministic text kept

    def test_transport_errors_are_limited(self):
        out, calls, log = run([RuntimeError("503"), RuntimeError("503"), RuntimeError("503")])
        self.assertIsNone(out)
        self.assertEqual(len(calls), 3)

    def test_usage_report_counts_all_billed_attempts(self):
        calls = []
        log = Path(tempfile.mkdtemp()) / "c.jsonl"
        llm = LLM(log, model="mock-model", transport=scripted([{"decision": "x"}, GOOD], calls))
        llm.refine("c", {}, make_validator(PLAN, REQ, SOURCES, OPEN))
        rep = usage_report(log, 1, 1.0, 5.0)
        self.assertIn("| anthropic | mock-model | 2 | 2000 | 200 | 2200 |", rep)


if __name__ == "__main__":
    unittest.main()
