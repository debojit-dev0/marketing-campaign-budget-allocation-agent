# Policy validation matrix

"Policy" here = the rules in `problem_statement.md`, `README.md` and `dataset/output_json.md` (the supplied contract), plus each
request's own fields (`as_of`, budget, secondary operator/limit, success event). Status is "verified" only when a test or the
independent evaluator was actually run against it.

| # | Requirement (source) | Implementation | Test / evaluator check | Output field | Status |
| --- | --- | --- | --- | --- | --- |
| 1 | Use only evidence available by `as_of` (problem_statement "Base today's allocation on the evidence available by as_of") | `engine.CaseEvidence` (`pick_latest`, delivery-date filter, limit effective/reported filter) | `test_agent.Cutoff.*`, `T07`, `T11`; evaluator `evidence_refs_valid_and_cutoff_safe` | all | verified |
| 2 | Pending results never become confirmed (output_json.md statuses) | `engine.cells` pending logic; `coverage` `pending` state | `Cutoff.test_pending_secondary...`, evaluator `secondary_pending_status` | `decision_metrics_json.*.status` | verified |
| 3 | Count only the request's qualifying event, not funnel/deck events | `CaseEvidence` filters `event == success_event` | sample parity 270/270 metric entries; evaluator recomputes outcomes | `primary.value` | verified |
| 4 | Metrics from underlying counts; zero vs unavailable | `engine.cells`, `r2` | `Math.*`, evaluator `primary_value`, `secondary_value` | `primary`, `secondary` | verified |
| 5 | Eligible placements only (`eligible=1`) | planner candidate filter + `checklist.run` | `T02`, evaluator `scope_eligible` | `allocations_json` | verified |
| 6 | Respect scope caps and ad-specific limits (current one supersedes) | `engine.cap_for`, `_current_limits` | `T09`, sample parity, evaluator `scope_cap`, `ad_limit` | `allocations_json` | verified |
| 7 | Secondary limit must be confirmed met; unknown ⇒ not funded | planner `meets is True`; `checklist` | `T08`, evaluator `secondary_limit_met` | `meets_limit` | verified |
| 8 | Budget reconciles; unsupported spend left unallocated | `greedy_allocate`, `checklist C01` | `FullRun.test_500...`, evaluator `budget_reconciles` | `unallocated_budget_usd` | verified |
| 9 | Optimal use of budget by primary objective | greedy fill (exact for linear value/\$ with box caps) | evaluator `allocation_optimal` (independent fractional knapsack) | `allocations_json` | verified for linear objectives; block/min-outcome/net-value modes checked only by sample parity + consistency |
| 10 | Completed A/B: use both arms, isolate only what the design isolates | `planner.analyzed_comparisons` (varied/held_fixed from recorded design text) | sample comparison status parity; evaluator `ab_exists/ab_cutoff/ab_scoped` | `comparisons_json` | verified structurally; wording quality not scored by tests |
| 11 | Proposed test: arms, varied, held fixed, decision rule; never evidence | `planner.creative_and_test` | evaluator `proposed_*` checks | `comparisons_json` | verified structurally |
| 12 | Test cost = both arms + one-time fees vs balance after rollout; deadline fit | `creative_and_test` (regexes for 3 phrasings, shortfall) | `T10` vs worked samples 636/637; evaluator `test_*` | `estimated_cost_usd`, `available_for_test_usd`, `fits_budget`, `fits_deadline` | verified for cost/budget; **deadline timing is an estimate** (1 day + median historical reporting lag) |
| 13 | Cite exact video timestamp measured from original video | `creative_and_test`, `fmt_ts` | evaluator `creative_timestamp` and `creative_video_window_inside_real_video` (own ffprobe) | `reference` | verified for 20/20 cited windows |
| 14 | Inspect creative when it could change the decision | `media.py` verifies files and metadata; no OCR/vision | `T03`, `T12`, `media_audit.py` (240/240 assets open) | coverage statement | **partial**: files verified, contents not interpreted |
| 15 | Cite source ids for records used | `planner.evidence` | evaluator `evidence_refs_valid...`, `funded_cell_cited` | `evidence_refs_json` | verified |
| 16 | Output contract (header, 500 rows, JSON arrays, LF, UTF-8, single-line cells) | `main.py` | evaluator global checks + `OutputFormat` test | all | verified |
| 17 | Relationship integrity (delivery → one ad, one in-case scope; ad belongs to campaign/peer) | `coverage.identity_checks` | `T04/T06`, `T05` | rationale coverage statement | verified (exact-id matching only) |
| 18 | Mandatory checklist gates completion | `checklist.run`, `planner.plan` gate | `T02`, `T14`, `T15` | rationale ("Mandatory checks failing") | verified |
| 19 | Model output validated before use; model cannot change numbers | `llm.make_validator`, `merge` | `T13` (fake transport) | rationale/creative text only | verified offline with 16 MOCKED responses (malformed JSON, missing/unexpected keys, fabricated ids and numbers, retries); **not exercised with a live API** |
| 20 | Peer results as benchmark only when goal/audience/window comparable | not implemented (peer ads excluded from funding; peer reports not benchmarked) | none | none | **not implemented** |
| 21 | Creative-dependent ad limits (e.g. 4-second slot, cropped render) | not interpreted; numeric cap applied as recorded | none | none | **not implemented** |
| 22 | Uncertainty intervals | `engine.wilson` exists, not emitted | `Math.test_wilson_bounds` | none | **not emitted** |
| 23 | Bespoke derived figures asked in text (claims per \$100, tolerated late orders, what-if reversals) | not computed | none | none | **not implemented** |
| 24 | Ambiguous request wording | handled only for the phrasings found in the data (contribution terms, min outcomes, full blocks, zero-misroute) | sample parity | none | partial; unusual wording may be missed |
