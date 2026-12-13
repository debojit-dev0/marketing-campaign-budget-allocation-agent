"""Regression suite built from the audit (see evaluation/failure_analysis.md).

Scenario names follow the review checklist; each test states what it proves for THIS project.
Run: python3 -m unittest discover -s code/tests -t code -v
"""
import copy
import csv
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
from agent import checklist, coverage, media  # noqa: E402
from agent.data import Dataset  # noqa: E402
from agent.engine import CaseEvidence  # noqa: E402
from agent.llm import make_validator, merge  # noqa: E402
from agent.planner import Planner  # noqa: E402

spec = importlib.util.spec_from_file_location("evaluator", ROOT / "code" / "evaluation" / "main.py")
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)

DS = Dataset()
PL = Planner(DS)
SAMPLE = {r["case_id"]: r for r in DS.requests(sample=True)}
EXP = {r["case_id"]: r for r in csv.DictReader(open(DS.root / "sample_output.csv", encoding="utf-8"))}


def out_row(plan):
    d = lambda x: json.dumps(x, separators=(",", ":"))  # noqa: E731
    return {"case_id": plan["case_id"], "allocations_json": d(plan["allocations_json"]), "unallocated_budget_usd": str(plan["unallocated_budget_usd"]),
            "decision_metrics_json": d(plan["decision_metrics_json"]), "creative_recommendations_json": d(plan["creative_recommendations_json"]),
            "comparisons_json": d(plan["comparisons_json"]), "evidence_refs_json": d(plan["evidence_refs_json"]), "rationale": plan["rationale"]}


class T01_Import(unittest.TestCase):
    def test_every_module_imports_in_a_clean_process_with_warnings_as_errors(self):
        for mod in ["agent.data", "agent.engine", "agent.planner", "agent.llm", "agent.coverage", "agent.checklist", "agent.media"]:
            r = subprocess.run([sys.executable, "-W", "error", "-c", f"import sys; sys.path.insert(0, {str(ROOT / 'code')!r}); import {mod}"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{mod}: {r.stderr[-300:]}")

    def test_all_literal_regexes_compile(self):
        import ast, re
        for p in (ROOT / "code").rglob("*.py"):
            for n in ast.walk(ast.parse(p.read_text())):
                if isinstance(n, ast.Call) and getattr(getattr(n.func, "value", None), "id", None) == "re" and n.args \
                        and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                    re.compile(n.args[0].value)


class T02_MissingEvidence(unittest.TestCase):
    def test_no_confirmed_outcome_means_nothing_funded_and_coverage_not_claimed_for_funding(self):
        p = PL.plan(dict(SAMPLE["case_02"], success_event="does_not_exist"))
        self.assertEqual(p["allocations_json"], [])
        self.assertEqual(p["unallocated_budget_usd"], 171)

    def test_gate_removes_a_placement_without_confirmed_outcome(self):
        req = dict(SAMPLE["case_02"], as_of="2026-01-05")  # before any report was published
        ce = CaseEvidence(DS, req); cells = ce.cells()
        a = [{"ad_id": "ad_03", "scope_id": "scope_54", "amount": 50.0, "cell": cells[("ad_03", "scope_54")]}]  # delivered 01-04, first report 01-07
        cov = coverage.build(DS, ce, req, cells, a, [])
        g = checklist.run(req, ce, cells, a, cov)
        self.assertFalse(cov["complete"])
        self.assertEqual(g["ok_allocs"], [])
        self.assertIn("no confirmed positive outcome", " ".join(g["rejected"][0][1]))
        # a placement whose only delivery is after the cutoff has no evidence at all
        ghost = [{"ad_id": "ad_05", "scope_id": "scope_54", "amount": 10.0}]
        g2 = checklist.run(req, ce, cells, ghost, coverage.build(DS, ce, req, cells, [], []))
        self.assertIn("no delivery evidence", " ".join(g2["rejected"][0][1]))


class T03_ExtractionFailure(unittest.TestCase):
    def test_corrupt_image_is_extraction_failed_not_verified(self):
        d = Path(tempfile.mkdtemp()); (d / "x.jpg").write_bytes(b"not an image at all")
        r = media.inspect_asset(d, "x.jpg")
        self.assertEqual(r["status"], "extraction_failed")
        self.assertEqual(r["content"], "content_unverified")

    def test_missing_file_is_missing_not_absent_proof(self):
        r = media.inspect_asset(Path(tempfile.mkdtemp()), "media/none/imaginary-cat-photo.jpg")
        self.assertEqual(r["status"], "missing_file")


class T04_06_IdentityAndNamingCollisions(unittest.TestCase):
    def test_unresolved_ad_identity_blocks_completeness(self):
        req = SAMPLE["case_01"]
        ce = CaseEvidence(DS, req); ce.ads.pop("ad_13")  # delivery references an ad that no longer resolves
        ids = coverage.identity_checks(ce, req)
        self.assertTrue(any(i["state"] == "ambiguous" for i in ids))
        cells = ce.cells()
        cov = coverage.build(DS, ce, req, cells, [], [])
        self.assertFalse(cov["complete"])
        self.assertIn("identity_relationships", cov["blocking"])

    def test_identical_creatives_with_different_ids_are_never_pooled(self):
        """Real look-alikes exist (e.g. ad_85 vs ad_216: same copy, media and CTA). Evidence must stay per ad id."""
        a85, a216 = DS.ad("ad_85"), DS.ad("ad_216")
        self.assertEqual((a85["ad_copy"], a85["media_path"], a85["cta"]), (a216["ad_copy"], a216["media_path"], a216["cta"]))
        checked = 0
        for req in DS.requests() + list(SAMPLE.values()):
            ce = CaseEvidence(DS, req)
            ids = {a for a, _ in {(d["ad_id"], d["scope_id"]) for d in ce.deliveries}}
            if {"ad_85", "ad_216"} & ids and len({"ad_85", "ad_216"} & ids) == 2:
                cells = ce.cells()
                seen = [e.delivery["delivery_id"] for c in cells.values() for e in c["evs"]]
                self.assertEqual(len(seen), len(set(seen)), "a delivery was counted in two (ad, scope) cells")
                for (ad, sc), c in cells.items():
                    self.assertTrue(all(e.delivery["ad_id"] == ad and e.delivery["scope_id"] == sc for e in c["evs"]))
                checked += 1
        # even if no case contains both ids, the invariant above is also asserted for every case below
        for req in DS.requests()[:100]:
            ce = CaseEvidence(DS, req)
            for (ad, sc), c in ce.cells().items():
                self.assertTrue(all(e.delivery["ad_id"] == ad and e.delivery["scope_id"] == sc for e in c["evs"]))


class T07_11_CutoffAndLimits(unittest.TestCase):
    def test_future_ad_limit_is_ignored(self):
        for req in DS.requests():
            ce = CaseEvidence(DS, req)
            raw = DS.ad_limits(list(ce.scopes))
            future = [l for l in raw if l["effective_on"] > req["as_of"] or l["reported_on"] > req["as_of"]]
            if future:
                self.assertTrue(all(l["limit_id"] not in {x["limit_id"] for x in ce.limits.values()} for l in future))
                return
        self.fail("no case with a future limit found")

    def test_boundary_report_on_as_of_day_is_included(self):
        # secondary-report_09 (ad_04 / scope_54, case_02) is reported 2026-01-18
        before = CaseEvidence(DS, dict(SAMPLE["case_02"], as_of="2026-01-17")).cells()[("ad_04", "scope_54")]
        on_day = CaseEvidence(DS, dict(SAMPLE["case_02"], as_of="2026-01-18")).cells()[("ad_04", "scope_54")]
        self.assertEqual(before["sec_status"], "pending")
        self.assertEqual(on_day["sec_status"], "confirmed")


class T08_MissingIsNotCompliance(unittest.TestCase):
    def test_metric_with_no_reports_is_unavailable_and_unfunded(self):
        req = dict(SAMPLE["case_01"], secondary_metric="metric_that_has_no_reports")
        p = PL.plan(req)
        self.assertEqual(p["allocations_json"], [])
        for m in p["decision_metrics_json"]:
            self.assertIsNone(m["secondary"]["meets_limit"])


class T09_CapsDriveAction(unittest.TestCase):
    def test_ad_specific_limit_overrides_larger_scope_cap(self):
        p = PL.plan(SAMPLE["case_01"])  # scope_110 cap 70 but ad_12 limited to 55
        got = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in p["allocations_json"]}
        self.assertEqual(got[("ad_12", "scope_110")], 55)


class T10_TimingAndCost(unittest.TestCase):
    def test_test_cost_and_fit_match_worked_samples(self):
        for cid in ("case_636", "case_637"):
            mine = next(c for c in PL.plan(SAMPLE[cid])["comparisons_json"] if c["status"] == "proposed")
            exp = next(c for c in json.loads(EXP[cid]["comparisons_json"]) if c["status"] == "proposed")
            for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget"):
                self.assertEqual(mine[k], exp[k], f"{cid}.{k}")


class T12_MediaVerification(unittest.TestCase):
    def test_real_image_and_video_are_verified_by_metadata_not_filename(self):
        ad = DS.q("ads", "select * from ads where media_path like '%.jpg' limit 1")[0]
        r = media.inspect_ad(DS.root, ad)
        self.assertEqual(r["status"], "verified_metadata")
        self.assertGreater(r["assets"][0]["metadata"]["width"], 0)
        self.assertEqual(r["assets"][0]["content"], "content_unverified")  # no OCR/vision tool -> contents never asserted
        vid = DS.q("ads", "select * from ads where media_path like '%.mp4' limit 1")[0]
        self.assertGreater(media.inspect_ad(DS.root, vid)["assets"][0]["metadata"]["duration_s"], 0)

    def test_carousel_paths_split(self):
        ad = next(a for a in DS.q("ads", "select * from ads") if "\n" in a["media_path"])
        self.assertEqual(media.inspect_ad(DS.root, ad)["status"], "verified_metadata")
        self.assertGreater(len(media.split_paths(ad["media_path"])), 1)


class T13_ModelResponseValidation(unittest.TestCase):
    def setUp(self):
        self.req = SAMPLE["case_34"]
        self.plan = PL.plan(self.req)
        self.src = {e["source_id"] for e in self.plan["evidence_refs_json"]}
        self.v = make_validator(self.plan, self.req, self.src, {"pending:ad_x/scope_y"})

    def test_rejections(self):
        good = {"rationale": "Hold the rollout and test the selector as the opener within the cap. " * 1}
        self.assertEqual(self.v(good), [])
        self.assertTrue(self.v([1, 2]))
        self.assertIn("unexpected keys", " ".join(self.v({"decision": "compliant"})))
        self.assertTrue(self.v({"creative_recommendations": [{"element": "e", "proposed_change": "c", "source_id": "made-up"}]}))
        self.assertTrue(self.v({"rationale": "Spend 9999 dollars more because it is obviously best for everyone involved here."}))
        self.assertTrue(self.v({"next_actions": [{"for": "unknown", "action": "x"}]}))
        self.assertTrue(self.v({"proposed_test": {"arms": ["a"], "decision_rule": "x"}}))

    def test_merge_never_changes_numbers(self):
        before = json.dumps([self.plan["allocations_json"], self.plan["decision_metrics_json"], self.plan["unallocated_budget_usd"]])
        out = merge(copy.deepcopy(self.plan), {"rationale": "x" * 60})
        self.assertEqual(before, json.dumps([out["allocations_json"], out["decision_metrics_json"], out["unallocated_budget_usd"]]))


class T14_15_CompletenessGate(unittest.TestCase):
    def test_missing_brief_blocks_completeness(self):
        req = dict(SAMPLE["case_01"], campaign_id="campaign_99")
        p = PL.plan(req)
        self.assertIn("INCOMPLETE", p["rationale"])
        self.assertEqual(p["allocations_json"], [])

    def test_correct_complete_case(self):
        p = PL.plan(SAMPLE["case_01"])
        self.assertTrue(p["_audit"]["coverage"]["complete"])
        self.assertTrue(all(c["passed"] for c in p["_audit"]["checklist"] if c["mandatory"]))
        self.assertEqual(evaluator.evaluate_case(SAMPLE["case_01"], out_row(p)).verdict, "PASS")


if __name__ == "__main__":
    unittest.main()


class T16_EvidenceRecallOnWorkedSamples(unittest.TestCase):
    def test_every_evidence_id_cited_by_the_worked_plans_is_cited(self):
        missing = {}
        for cid, req in SAMPLE.items():
            have = {e["source_id"] for e in PL.plan(req)["evidence_refs_json"]}
            want = {e["source_id"] for e in json.loads(EXP[cid]["evidence_refs_json"])}
            if want - have:
                missing[cid] = sorted(want - have)
        self.assertEqual(missing, {})


class T17_PendingIsLabelledAsPending(unittest.TestCase):
    def test_no_pending_cell_is_funded_or_labelled_confirmed(self):
        n = 0
        for req in DS.requests():
            ce = CaseEvidence(DS, req)
            plan = PL.plan(req)
            funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in plan["allocations_json"]}
            mk = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in plan["decision_metrics_json"]}
            for k, c in ce.cells().items():
                if c["ad_source"] == "campaign" and ce.scopes[k[1]]["eligible"] and "pending" in (c["sec_status"], c["out_status"]):
                    n += 1
                    self.assertNotIn(k, funded)
                    m = mk[k]
                    if c["sec_status"] == "pending":
                        self.assertEqual((m["secondary"]["status"], m["secondary"]["value"], m["secondary"]["meets_limit"]), ("pending", None, None))
                    if c["out_status"] == "pending":
                        self.assertEqual((m["primary"]["status"], m["primary"]["value"]), ("pending", None))
                    self.assertIn("settles", plan["rationale"])
        self.assertGreaterEqual(n, 40)


class T18_TruthfulNoFundingExplanation(unittest.TestCase):
    def test_case_470_explains_net_value_not_secondary_limit(self):
        req = next(r for r in DS.requests() if r["case_id"] == "case_470")
        p = PL.plan(req)
        self.assertEqual(p["allocations_json"], [])
        self.assertIn("projected net -35.25", p["rationale"])
        self.assertNotIn("none has a confirmed", p["rationale"])
        m = next(x for x in p["decision_metrics_json"] if x["ad_variant_id"] == "ad_101")
        self.assertEqual((m["block_usd"], m["projected_outcomes"], m["projected_net_usd"]), (135, 19, -35.25))

    def test_case_429_names_the_failing_rates(self):
        req = next(r for r in DS.requests() if r["case_id"] == "case_429")
        p = PL.plan(req)
        self.assertEqual(p["allocations_json"], [])
        self.assertIn("93.00% misses >= 94%", p["rationale"])


class T19_DocumentedDependenciesMatterToOutput(unittest.TestCase):
    def test_requirements_list_pillow_and_ffprobe(self):
        txt = (ROOT / "code" / "requirements.txt").read_text()
        self.assertIn("Pillow", txt)
        self.assertIn("ffprobe", txt)
