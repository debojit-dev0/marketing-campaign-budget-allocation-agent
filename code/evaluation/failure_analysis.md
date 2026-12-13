# Failure analysis (real runs only)

All outputs below come from commands run in this repository. "Before" = state before the change in the same row.

| Test ID | Failure (actual) | Root cause | Code changed | Retest result |
| --- | --- | --- | --- | --- |
| F1 evidence recall (measurement, `gap.py`) | Mean evidence-id recall vs. worked samples **0.907**; 20/37 cases missing expected ids, e.g. case_02 missing `delivery_20`, `outcome-report_36/38`, `secondary-report_21/22` | `planner.evidence()` cited reports only for funded cells and the first six other eligible cells; ineligible-scope deliveries and ad records never cited | `agent/planner.py::evidence` (all metric cells, ineligible scopes, ad records) | recall **0.981**, 5/37 cases still missing ids (question-specific: peer ad/segment ids such as `video-segment_443/444` in case_34, `ad_91`/`delivery_736` in case_33) |
| F2 test requested but not produced (measurement) | case_30 expected a `proposed` comparison and a creative recommendation; agent produced none (comparison mismatches 1, creative mismatches 1) | `TEST_TRIGGER` did not match "write a testable sentence … justify switching the copy" | `agent/planner.py::TEST_TRIGGER` | mismatches 0 / 0; allocations still 37/37; 500-row output unchanged in `comparisons_json`/`creative_recommendations_json` (no 500-set request needed it) |
| T10 timing/cost | `KeyError: 'estimated_cost_usd'` for case_636 in `test_test_cost_and_fit_match_worked_samples` | cost regex only knew "at least $X of media per arm"; case_636 says "$25 of media for each arm", case_637 "$25-per-arm minimum" | `planner.creative_and_test` regex + `shortfall_usd`; evaluator regex mirrored | T10 passes: estimated 50, available 60/30, fits_budget True/False equal the worked samples |
| T02 missing evidence | First run: `KeyError: ('ad_05','scope_54')` | **Test bug**: at `as_of` 2026-01-05 that placement's only delivery (01-06) is after the cutoff, so no cell exists (this is the correct behaviour) | test now uses ad_03/scope_54 (delivered 01-04, first report 01-07) and a separate "no delivery evidence" ghost case | passes; gate rejects with "no confirmed positive outcome" and "no delivery evidence" |
| T05 naming collision | `AssertionError: [] is not true` — my premise that campaign_03 has identical (copy, CTA, media) creatives was false | wrong assumption in my test, not in the product | test rewritten around real look-alikes (ad_85/ad_216 identical copy, media and CTA; 29 look-alike groups exist across campaigns) and asserts no delivery is ever counted in two cells | passes |
| Old LLM merge test | `test_merge_keeps_numbers_and_validates_sources` failed after validation moved into `make_validator` | the test encoded the old merge-filters-inputs behaviour | test now asserts the validator rejects the bad source id (merge is only reached after validation) | passes |
| Invocation | `AttributeError: module 'code' has no attribute 'tests'` | running `python3 -m unittest code.tests...` collides with the standard-library `code` module | none needed; documented command is `python3 -m unittest discover -s code/tests -t code` | passes |

Scenarios that passed first time (executed, not assumed): T01 imports in clean processes with `-W error`; T03 corrupt image => `extraction_failed`
and missing file => `missing_file` (never "absent proof"); T04/T06 unresolved ad identity blocks completeness; T07 future ad limit ignored;
T08 a metric with no reports leaves `meets_limit` null and funds nothing; T09 ad limit (55) overrides larger scope cap (70);
T11 report on the `as_of` day is included, day earlier is `pending`; T12 real image/video verified via Pillow/ffprobe metadata with
content `content_unverified`; T13 validator rejects unknown keys, bad source ids, fabricated numbers, unknown open questions, one-arm tests;
T14 unknown campaign id => nothing funded and rationale reports INCOMPLETE; T15 case_01 complete, gate passes, evaluator PASS.

Totals: unit/integration suite grew 26 -> 45 tests; final run `Ran 45 tests ... OK` (about 110 s). The independent evaluator on the regenerated
500-row output: 498 PASS, 2 PASS_WITH_WARNINGS (nothing fundable: case_429, case_470), 0 FAIL.

## Second adversarial pass (all outputs from actual runs)

| Test ID | Failure | Root cause | Code changed | Retest result |
| --- | --- | --- | --- | --- |
| E1 recall 0.981 | 5 sample cases short of evidence ids (see improvement_audit.md) | citation scope too narrow; plus peer deliveries ordered as strings | `planner.evidence` | recall 1.000 on samples; `T16` |
| E2 peer delivery order | after the first fix `delivery_736` still missing | SQL ordered `delivery_id` as text (`delivery_1984` first, limit 2) | numeric ordering, limit 4 | cited |
| E3 case_470 explanation | rationale blamed a secondary limit that both ads met | generic no-funding message | per-placement reasons in `planner.rationale` | `T18` |
| E4 clean venv without Pillow | 49 rationales differ from the submitted CSV (allocations identical) | `requirements.txt` claimed stdlib-only | requirements and README | venv with documented install: byte-identical CSV |
| E5 mocked model validation | first run: `test_malformed_json_is_retried_then_dropped` failed (my test assumed every log line has an `error` key; billed-token lines do not) | wrong test assumption | test now counts 3 error lines and 3 billed-token lines | 16 mocked tests pass |
| E6 regression I introduced | after adding the "nothing funded" coverage text, `test_missing_brief_blocks_completeness` failed: INCOMPLETE was hidden when nothing is funded | `coverage.summary` checked `funded` before `complete` | `coverage.summary` | passes; INCOMPLETE shown whenever a blocking check fails |
| Validator | an empty `{}` model answer was accepted | `rationale` was optional | `rationale` now required | `test_missing_required_key` |

Final full run: `Ran 66 tests ... OK`.
