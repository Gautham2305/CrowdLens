# Evaluations

Only the files under "Current" may be quoted. The rest are records of earlier experiments.

## Current

| File | Purpose |
|---|---|
| `scorer.py` | Scores findings against an answer key by cause and page, never by words |
| `run_benchmark.py` | Runs the nine specialists on our own pages, without a model. Shows regressions, not accuracy |
| `latest_benchmark_report.json` | Its last result |
| `blind_v2.py`, `live_trial.py` | Score a [live validation](../../docs/engineering/live-validation.md) from the answers of two blind reviewers |

`scorer.py`, `blind_v2.py` and `live_trial.py` import nothing from the product. A test checks this.

## Earlier experiments

`autonomous_usability`, `component_validation`, `controlled_anthropic`, `final_live`, `heldout_usability`, `hierarchy_*`,
`intelligence_*`, `launch_*`, `product_bridge`, `quality_*`, `reliability`, `usability_*`

They were written for small synthetic pages or single questions, and several import parts of the product to grade it. They
do not measure CrowdLens as it is now, and their old results support no claim about it. Their safety controls are still tested, because some
can start paid calls when a person explicitly asks for it.
