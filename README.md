# Marketing Campaign Budget Allocation Agent: evidence-driven ad spend optimizer (Python)

**An auditable AI-agent pipeline that decides where to put a marketing budget, using only confirmed evidence.**
Built for the HackerRank Orchestrate December 2026 challenge, *"Are the Campaigns Working?"*.

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)

**Keywords:** marketing budget allocation, ad spend optimization, campaign performance analysis, A/B test analysis,
cost per outcome, net value, fractional knapsack, evidence-based decisions, AI agent, LLM guardrails, hallucination
prevention, deterministic pipeline, independent evaluator, SQLite, Python.

## What it does

For each of 500 marketing requests the agent reads campaign briefs, delivery and outcome reports, secondary-metric
limits, A/B tests and video-segment data, then writes one row of a structured plan:

- **Allocations** per ad and scope, within scope caps and ad limits; unsupported money is left unallocated.
- **Decision metrics** (cost per outcome, net value, max confirmed outcomes) with `confirmed` / `pending` status.
- **Comparisons, creative recommendations and proposed A/B tests**, each tied to evidence IDs.
- **Rationale and evidence references**, checked against a cutoff date so no future data leaks in.

## Key design ideas

- **Pending is not confirmed.** Results that settle after the cutoff are labelled `pending`, never funded.
- **Exact optimizer.** Greedy fill by value per dollar is the optimum of the box-constrained fractional knapsack.
- **Evidence coverage engine and pre-write checklist.** A plan with missing evidence is flagged, not silently shipped.
- **Independent evaluator** (`code/evaluation/main.py`) that does not import the agent and recomputes every figure from the database.
- **Optional LLM investigator** with a strict response validator (schema, grounded numbers, real evidence IDs). Off by default; the submitted run made **0 model calls** (`code/evaluation/usage_report.md`).
- **Media verification** by metadata only (existence, image/video open, duration). No OCR or vision is claimed.

## Results (from actual runs)

| Check | Result |
| --- | --- |
| Rows in `output.csv` | 500 |
| Independent evaluator | 498 PASS, 2 PASS_WITH_WARNINGS, 0 FAIL |
| Unit and regression tests | 66 passing |
| Worked-sample allocation parity | 37 of 37 |
| Media files verified | 240 of 240 |

Limitations are listed in [`code/README.md`](code/README.md) and
[`code/evaluation/policy_validation_matrix.md`](code/evaluation/policy_validation_matrix.md).

## Quick start

The challenge dataset is **not** included. Clone the official starter repository and place its `dataset/` folder
next to `code/`.

```bash
pip install -r code/requirements.txt      # Pillow; also install ffmpeg for ffprobe
python3 code/main.py                      # writes output.csv
python3 code/evaluation/main.py           # independent evaluation report
python3 -m unittest discover -s code/tests -t code
```

## Repository layout

| Path | Purpose |
| --- | --- |
| `code/agent/` | data access, engine, planner, coverage, checklist, media, optional LLM layer |
| `code/evaluation/` | independent evaluator, audits, failure analysis, usage report |
| `code/tests/` | unit, regression and mocked model-validation tests |
| `output.csv` | the generated 500-row result |

## License

[MIT](LICENSE). The challenge dataset and problem statement belong to their owners and are not redistributed.
