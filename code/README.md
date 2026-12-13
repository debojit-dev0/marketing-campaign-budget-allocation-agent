# Are the Campaigns Working? — evidence-driven budget agent

Recommends which ads to fund, where, and how much, for each request in `dataset/marketing_requests.csv`,
using only evidence visible at each request's `as_of` date.

## Architecture

```
dataset/*.sqlite, *.csv, briefs
        │  read-only, indexed by case/scope/delivery ids
        ▼
agent/data.py      data access layer (one case at a time -> no cross-client leakage; brief cache)
agent/engine.py    CaseEvidence: cutoff-safe pooling of deliveries per (ad, scope); status logic
                   (confirmed / pending / unavailable); secondary-limit check; ad-limit resolution;
                   greedy_allocate (exact optimum of the fractional-knapsack LP)
agent/planner.py   builds one output row: allocation, decision metrics, completed A/B findings,
                   creative recommendation + proposed test (with cost / deadline feasibility), evidence refs
agent/coverage.py  evidence-coverage engine (verified/missing/extraction_failed/ambiguous/pending/not_applicable)
agent/checklist.py executable pre-write gate; failing placements are removed, never emitted
agent/media.py     creative-asset verification (exists/opens/metadata; OCR unavailable; filenames never prove content)
agent/llm.py       OPTIONAL LLM investigator (off by default): strict response validator + token/cost logging
main.py            runs all requests -> output.csv, traces/agent_traces.jsonl, evaluation/usage_report.md
evaluation/main.py independent evaluator (does not import the agent) -> evaluation/evaluation.md
tests/             66 unittest tests: unit, integration, evaluator negative tests, review-driven regression suite, mocked model-validation suite
evaluation/        evaluation.md (500 verdicts), usage_report.md, improvement_audit.md, policy_validation_matrix.md,
```

### Decision rules (all derived from the data, checked against the 37 worked samples)
* Evidence cutoff: an outcome/secondary report counts only if `reported_on <= as_of`; the newest visible
  report per delivery wins. A row with a null count and a later `settles_on` is `pending` and never used as confirmed.
  Ad limits count only when both `reported_on` and `effective_on` are `<= as_of`; the newest one supersedes.
  Deliveries after `as_of` are ignored. A zero count is `0`; a missing/pending value is `null`.
* Only the request's `success_event` is the qualifying outcome (funnel counts, "deck credited" events etc. are never used).
* Metrics are recomputed from counts: cost per outcome = spend / outcomes, rate = numerator / denominator × 100,
  pooled over every delivery of an (ad, scope) pair.
* A placement is fundable only if: scope `eligible = 1`, ad is a client (`campaign`) ad, a confirmed positive outcome
  exists, and the confirmed secondary rate satisfies the request's operator/limit (pending/unknown ⇒ not funded).
* Allocation: rank by value per dollar (outcomes/spend; net contribution/spend for `net_value`) and fill up to
  min(scope cap, ad limit, remaining budget). For separable linear objectives with box constraints this greedy
  fill is the LP optimum, so no solver or arbitrary weights are needed. Leftover budget stays unallocated.
* `net_value`: contribution per outcome comes from the request, or from signed terms in the request text/ad-limit
  records, minus any per-order incentive; only placements with positive net contribution are funded.
* "Full-budget alternatives / complete block" requests book at most one whole signed block, choosing by
  floor(block × historical outcomes per dollar) (net of incentive and block price for `net_value`).
* "Require at least N confirmed outcomes" filters out unproven placements.
* Extra gates: "zero live-mode misroutes" requires a settled zero count of `live_mode_misrouting_rate`.

### A/B comparisons
Completed comparisons (`ab_tests`) are included only if every arm's deliveries belong to the case and were reported by
`as_of`. Each arm's spend, outcomes, cost per outcome and secondary rate (with limit pass/fail) are pooled and
reported; `varied` / `held_fixed` come from the recorded design text, so an element is only credited when the
recorded comparison isolates it. When a request asks for a test, a **proposed** comparison (null comparison id, control vs
change, one varied element, fixed variables, decision rule naming primary and secondary metric) is added. If the request
prices media ("at least $X per arm", one-time fee) the estimate, `available_for_test_usd` (= unallocated budget after
rollout), `fits_budget` and `fits_deadline` (1 day delivery + median historical reporting lag vs. days to the
decision deadline) are included. Proposed tests are never treated as evidence.

### Creative evidence
Video recommendations cite the segment (from `video_segment_metrics`, reported by the cutoff) with the best CTA clicks
per playback and give its `MM:SS` window; otherwise the first line of the ad copy is cited. **Limitation:** images and
videos are not decoded by a vision model in the submitted run; creative text is rule-based on catalog copy and segment
metrics. The optional LLM layer is where multimodal inspection would plug in.

### Evidence coverage and the pre-write gate
Each case gets explicit coverage states: brief, identity/relationships (every delivery resolves to one ad and one in-case scope),
and for every funded placement its outcome, secondary result, eligibility and ad limit; open alternatives whose reports settle
after `as_of` are listed as pending questions; creative assets cited by a recommendation are checked on disk. "Missing", "pending",
"extraction_failed" and "ambiguous" are distinct and none counts as passing. `checklist.run` then enforces budget, per-placement
eligibility/confirmed-outcome/secondary-limit/cap checks before the row is written; a failing placement is dropped and its money
returns to unallocated. The rationale ends with the coverage statement.

### Optional LLM investigator
With `--use-llm` the model gets the plan, coverage and open questions, and may rewrite rationale / creative / proposed-test wording and
suggest the next evidence step per open question. `llm.make_validator` rejects the whole answer on unknown keys, wrong types, evidence
ids outside the case, numbers not present in the evidence, or next actions that do not reference a real open question. Allocations and
metrics are never taken from the model. This path is covered only by tests with a fake transport.

## Evaluator
`evaluation/main.py` re-reads the raw SQLite tables and checks per case: JSON validity and single-line cells; budget
reconciliation in cents; eligible scopes only; scope and ad caps; funded placements have confirmed outcomes and meet the
secondary limit; recomputed primary/secondary values and statuses for every metric entry; every evidence id exists, is
pre-cutoff and belongs to the case; creative timestamps equal the cited segment; analyzed comparisons exist, are
pre-cutoff and in scope; proposed-test cost/feasibility fields are internally consistent; and (for linear objectives)
the plan's projected outcomes reach an independently computed optimum. It also checks the CSV header, row count, case
coverage, LF endings and UTF-8. Verdicts: PASS / PASS_WITH_WARNINGS / FAIL, one per case, in `evaluation/evaluation.md`.
`tests/test_agent.py` proves the evaluator rejects overspend, ineligible scopes, wrong metrics, post-cutoff evidence, etc.

Caveat: the evaluator checks internal consistency with the data and the stated rules; it cannot prove agreement with the
hidden scoring key. The agent matches all 37 worked samples on allocations, unallocated budget and metric values.

## Setup and reproduction
Python 3.11+. Install `pip install -r code/requirements.txt` (Pillow) and have `ffprobe` (FFmpeg) on PATH. `code.zip` holds the contents of `code/`: unzip it into a folder named `code/` inside a checkout that also contains `dataset/` (the layout of the starter repository), then run from that checkout root:

```bash
python3 code/main.py                       # writes output.csv, code/traces/agent_traces.jsonl, code/evaluation/usage_report.md
python3 code/evaluation/main.py            # writes code/evaluation/evaluation.md (exit code 1 if any case FAILS)
python3 -m unittest discover -s code/tests -t code -v   # 66 tests, ~1 min
python3 code/evaluation/media_audit.py                  # verifies every catalog asset, writes evaluation/media_audit.md
python3 code/main.py --sample --out /tmp/s.csv   # 37 sample requests
```
The code expects `dataset/` next to `code/` (pass `--dataset PATH` to `main.py` to relocate it; the evaluator reads `../dataset`).

## Model usage, cost, nondeterminism
The submitted run made **no model calls** (see `evaluation/usage_report.md`) and is byte-for-byte reproducible **given the same tools**: without Pillow installed, image assets report `extraction_failed` and 49 rationales change (allocations do not); without `ffprobe`, video assets do the same. Install the documented requirements to reproduce the submitted file. `--use-llm` (requires `ANTHROPIC_API_KEY`; model via `CAMPAIGN_AGENT_MODEL`, default
`claude-sonnet-5-5`; prices via `--price-in/--price-out`) rewrites only the rationale, creative text and proposed-test
wording using `prompts/refine_plan.md`; numbers are never taken from the model, outputs are validated against evidence
ids, calls are retried at most twice and every call's real token counts are logged to `evaluation/llm_calls.jsonl`.
LLM-refined text would be nondeterministic. That layer is covered by unit tests with a fake transport only; it has not been
run against the live API.

## Known limitations
* The review feedback for the previous round described a deletion-compliance system, not this repository; see `evaluation/improvement_audit.md` for what was actually reproduced and changed.
* All 240 catalog media files are verified by existence, Pillow verify (images) and ffprobe metadata (videos) only: no OCR, no vision model, no frame/audio interpretation; creative and test proposals are generic, rule-based.
* Special rules stated only in free text are handled for the patterns found in the data (contribution terms, "at least N
  outcomes", full-block alternatives, zero-misroute gate); unusual phrasing may be missed. Creative-dependent ad limits
  (e.g. a 4-second video slot, cropped renders) are not interpreted — the numeric cap is applied as recorded.
* Questions asking for derived numbers (claims per $100, tolerated late orders, what-if reversals) get the standard plan;
  those bespoke calculations are not separately reported.
* Evidence-id recall of 1.000 was measured on the 37 worked samples that were used to develop the citations; the hidden-set recall is unknown.
* Peer creatives named in a request are cited as context only; peer results are never used as benchmarks.
* Uncertainty intervals (`engine.wilson`) exist but are not emitted into the output columns.
