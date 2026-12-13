"""Unit + integration tests. Run: python3 -m unittest discover -s code/tests -t code -v"""
import copy
import csv
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
from agent.data import Dataset  # noqa: E402
from agent.engine import CaseEvidence, greedy_allocate, r2, wilson  # noqa: E402
from agent.planner import Planner, fmt_ts  # noqa: E402
from agent.llm import LLM, make_validator, merge, usage_report  # noqa: E402

spec = importlib.util.spec_from_file_location("evaluator", ROOT / "code" / "evaluation" / "main.py")
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)

DS = Dataset()
PLANNER = Planner(DS)
SAMPLE = {r["case_id"]: r for r in DS.requests(sample=True)}
EXPECTED = {r["case_id"]: r for r in csv.DictReader(open(DS.root / "sample_output.csv", encoding="utf-8"))}


def key(allocs):
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])) for a in allocs)


def out_row(plan):
    d = lambda x: json.dumps(x, separators=(",", ":"))  # noqa: E731
    return {"case_id": plan["case_id"], "allocations_json": d(plan["allocations_json"]),
            "unallocated_budget_usd": str(plan["unallocated_budget_usd"]),
            "decision_metrics_json": d(plan["decision_metrics_json"]),
            "creative_recommendations_json": d(plan["creative_recommendations_json"]),
            "comparisons_json": d(plan["comparisons_json"]), "evidence_refs_json": d(plan["evidence_refs_json"]),
            "rationale": plan["rationale"]}


class SampleParity(unittest.TestCase):
    def test_allocations_and_unallocated_match_worked_samples(self):
        for cid, req in SAMPLE.items():
            p = PLANNER.plan(req)
            self.assertEqual(key(p["allocations_json"]), key(json.loads(EXPECTED[cid]["allocations_json"])), cid)
            self.assertAlmostEqual(float(p["unallocated_budget_usd"]), float(EXPECTED[cid]["unallocated_budget_usd"]), 2, cid)

    def test_metric_values_match_worked_samples(self):
        for cid, req in SAMPLE.items():
            mine = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in PLANNER.plan(req)["decision_metrics_json"]}
            for e in json.loads(EXPECTED[cid]["decision_metrics_json"]):
                m = mine.get((e["ad_variant_id"], e["scope"]["scope_id"]))
                self.assertIsNotNone(m, f"{cid} missing {e['ad_variant_id']}")
                self.assertEqual(m["primary"]["value"], e["primary"]["value"], cid)
                self.assertEqual(m["secondary"]["value"], e["secondary"]["value"], cid)
                self.assertEqual(m["secondary"]["status"], e["secondary"]["status"], cid)
                self.assertEqual(m["secondary"]["meets_limit"], e["secondary"]["meets_limit"], cid)


class Cutoff(unittest.TestCase):
    def test_pending_secondary_is_not_used_and_marked_pending(self):
        req = SAMPLE["case_02"]  # ad_02 / scope_40 settles 2026-01-18 > as_of 2026-01-17
        ce = CaseEvidence(DS, req)
        c = ce.cells()[("ad_02", "scope_40")]
        self.assertEqual(c["sec_status"], "pending")
        self.assertIsNone(ce.meets(c))
        funded = {a["ad_variant_id"] for a in PLANNER.plan(req)["allocations_json"]}
        self.assertNotIn("ad_02", funded)

    def test_future_reports_never_visible(self):
        for req in list(SAMPLE.values()):
            ce = CaseEvidence(DS, req)
            for e in ce.ev.values():
                for r in (e.outcome, e.secondary):
                    if r:
                        self.assertLessEqual(r["reported_on"], req["as_of"])
            for l in ce.limits.values():
                self.assertLessEqual(l["effective_on"], req["as_of"])

    def test_moving_cutoff_back_removes_evidence(self):
        req = dict(SAMPLE["case_02"], as_of="2026-01-05")
        cells = CaseEvidence(DS, req).cells()
        self.assertTrue(all(c["out_status"] != "confirmed" for c in cells.values()))

    def test_unknown_success_event_funds_nothing(self):
        req = dict(SAMPLE["case_02"], success_event="does_not_exist")
        p = PLANNER.plan(req)
        self.assertEqual(p["allocations_json"], [])
        self.assertEqual(p["unallocated_budget_usd"], 171)


class Math(unittest.TestCase):
    def test_rounding_matches_reference_style(self):
        self.assertEqual(r2(41 / 8), 5.12)
        self.assertEqual(r2(None), None)

    def test_wilson_bounds(self):
        lo, hi = wilson(5, 20)
        self.assertTrue(0 < lo < 0.25 < hi < 1)
        self.assertIsNone(wilson(0, 0))

    def test_greedy_respects_scope_and_cell_caps(self):
        cands = [{"ad_id": "a", "scope_id": "s1", "cap": 50, "score": 0.3}, {"ad_id": "b", "scope_id": "s1", "cap": 80, "score": 0.2},
                 {"ad_id": "c", "scope_id": "s2", "cap": None, "score": 0.1}]
        al, rem = greedy_allocate(150, cands, {"s1": 100, "s2": None})
        got = {(a["ad_id"], a["scope_id"]): a["amount"] for a in al}
        self.assertEqual(got, {("a", "s1"): 50, ("b", "s1"): 50, ("c", "s2"): 50})
        self.assertEqual(rem, 0)

    def test_greedy_never_overspends_cents(self):
        al, rem = greedy_allocate(10.01, [{"ad_id": "a", "scope_id": "s", "cap": None, "score": 1}], {"s": None})
        self.assertAlmostEqual(sum(a["amount"] for a in al) + rem, 10.01, 2)

    def test_timestamp_format(self):
        self.assertEqual(fmt_ts(3000), "00:03")
        self.assertEqual(fmt_ts(7800), "00:07.8")
        self.assertEqual(fmt_ts(2033), "00:02.033")


class FullRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reqs = DS.requests()
        cls.plans = [PLANNER.plan(r) for r in cls.reqs]

    def test_500_requests_budget_reconciles_exactly(self):
        self.assertEqual(len(self.plans), 500)
        for r, p in zip(self.reqs, self.plans):
            alloc = sum(a["allocation_usd"] for a in p["allocations_json"])
            self.assertAlmostEqual(alloc + p["unallocated_budget_usd"], float(r["budget_usd"]), 2, r["case_id"])

    def test_repeatable(self):
        again = [PLANNER.plan(r) for r in self.reqs[:50]]
        self.assertEqual(json.dumps(again, sort_keys=True), json.dumps(self.plans[:50], sort_keys=True))

    def test_independent_evaluator_passes_every_case(self):
        fails = []
        for r, p in zip(self.reqs, self.plans):
            v = evaluator.evaluate_case(r, out_row(p))
            if v.verdict == "FAIL":
                fails.append((r["case_id"], v.issues[:2]))
        self.assertEqual(fails, [])


class EvaluatorCatchesErrors(unittest.TestCase):
    """The evaluator must reject deliberately corrupted plans."""

    def setUp(self):
        self.req = SAMPLE["case_01"]
        self.plan = PLANNER.plan(self.req)
        self.assertEqual(evaluator.evaluate_case(self.req, out_row(self.plan)).verdict, "PASS")

    def _bad(self, mutate):
        p = copy.deepcopy(self.plan)
        mutate(p)
        return evaluator.evaluate_case(self.req, out_row(p))

    def test_overspend(self):
        v = self._bad(lambda p: p["allocations_json"][0].__setitem__("allocation_usd", 500))
        self.assertEqual(v.verdict, "FAIL")

    def test_unreconciled_budget(self):
        v = self._bad(lambda p: p.__setitem__("unallocated_budget_usd", 999))
        self.assertIn("budget_reconciles", " ".join(v.issues))

    def test_funding_limit_failing_ad(self):
        # ad_13 in Boston misses the 10% uninstall limit in case_01
        v = self._bad(lambda p: p["allocations_json"].append({"ad_variant_id": "ad_13", "scope": {"scope_id": "scope_110"}, "allocation_usd": 1}))
        self.assertIn("secondary_limit_met", " ".join(v.issues))

    def test_ineligible_scope(self):
        v = self._bad(lambda p: p["allocations_json"].__setitem__(0, {"ad_variant_id": "ad_12", "scope": {"scope_id": "scope_04"}, "allocation_usd": 5}))
        self.assertEqual(v.verdict, "FAIL")

    def test_wrong_metric_value(self):
        v = self._bad(lambda p: p["decision_metrics_json"][0]["primary"].__setitem__("value", 1.0))
        self.assertIn("primary_value", " ".join(v.issues))

    def test_post_cutoff_evidence_ref(self):
        v = self._bad(lambda p: p["evidence_refs_json"].append({"source_id": "secondary-report_05", "detail": "x"}))
        self.assertIn("evidence_refs_valid_and_cutoff_safe", " ".join(v.issues))

    def test_unknown_evidence_ref(self):
        v = self._bad(lambda p: p["evidence_refs_json"].append({"source_id": "delivery_99999", "detail": "x"}))
        self.assertEqual(v.verdict, "FAIL")

    def test_confirmed_claim_for_pending_secondary(self):
        def m(p):
            for x in p["decision_metrics_json"]:
                if x["secondary"]["status"] == "pending":
                    x["secondary"].update(status="confirmed", value=2.0, meets_limit=True)
        self.assertEqual(self._bad(m).verdict, "FAIL")


class LlmLayer(unittest.TestCase):
    def test_unvalidated_creative_source_is_rejected_before_merge(self):
        plan = PLANNER.plan(SAMPLE["case_34"])
        refined = {"rationale": "x" * 60, "creative_recommendations": [{"element": "e", "proposed_change": "a", "source_id": "not-a-real-source"}]}
        validator = make_validator(plan, SAMPLE["case_34"], {e["source_id"] for e in plan["evidence_refs_json"]}, set())
        self.assertTrue(validator(refined))  # rejected -> merge() is never reached in main.py

    def test_usage_logging_with_fake_transport(self):
        import tempfile
        log = Path(tempfile.mkdtemp()) / "calls.jsonl"
        fake = lambda payload: {"content": [{"text": '{"rationale": "' + "r" * 50 + '"}'}], "usage": {"input_tokens": 100, "output_tokens": 20}}  # noqa: E731
        llm = LLM(log, model="test-model", transport=fake)
        out = llm.refine("case_x", {"a": 1})
        self.assertEqual(len(out["rationale"]), 50)
        rep = usage_report(log, 1, 3.0, 15.0)
        self.assertIn("| anthropic | test-model | 1 | 100 | 20 | 120 |", rep)

    def test_failed_calls_are_retried_a_limited_number_of_times(self):
        import tempfile
        calls = []
        def boom(payload):
            calls.append(1)
            raise RuntimeError("down")
        llm = LLM(Path(tempfile.mkdtemp()) / "c.jsonl", transport=boom, max_retries=2)
        self.assertIsNone(llm.refine("c", {}))
        self.assertEqual(len(calls), 3)


class OutputFormat(unittest.TestCase):
    def test_written_csv_header_rows_and_json(self):
        import subprocess, tempfile
        out = Path(tempfile.mkdtemp()) / "o.csv"
        subprocess.run([sys.executable, str(ROOT / "code" / "main.py"), "--sample", "--out", str(out)], check=True, capture_output=True)
        raw = out.read_bytes()
        self.assertNotIn(b"\r\n", raw)
        rows = list(csv.DictReader(open(out, encoding="utf-8", newline="")))
        self.assertEqual(len(rows), 37)
        self.assertEqual(list(rows[0].keys()), evaluator.HEADER)
        for r in rows:
            for c in evaluator.JSON_COLS:
                self.assertIsInstance(json.loads(r[c]), list)
                self.assertNotIn("\n", r[c])


if __name__ == "__main__":
    unittest.main()
