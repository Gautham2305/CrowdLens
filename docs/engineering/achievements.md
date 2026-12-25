# What was built, and what is proved

For a résumé or a case study. Each line can be checked in this repository. All of it was tested offline, with scripted model
answers, throwaway databases and imitations of Whop, Google and S3.

## Lines that you can use now

| Claim | Where to check it |
|---|---|
| Built a multi-tenant SaaS that sends up to 20 simulated visitors and nine specialist checks through a web application (FastAPI, PostgreSQL, Playwright, Next.js, Claude) | The code, and `unified_worker_runs_twenty_scheduled_personas_offline` |
| Designed a three-tier model setup under deterministic control: Opus plans, Sonnet handles hard steps, Haiku handles routine steps. No model can change its budget, its permissions or the verdict | [Matrix](acceptance-matrix.md), IND and SEC rows |
| Gave every visitor its own spending limit, with a reservation before each model call and settlement at the reserved price | ECO rows, `each_of_twenty_seats_has_independent_spend` |
| Separated customers with row-level security and five least-privilege database roles | `backend/tests/test_stage4a_boundaries.py`, `backend/tests/test_stage4a_roles.py` |
| Closed nine ways in which a web page could pass around a read-only guard, each tested in a real browser | [Audit](audit.md) |
| Compared the same pages in Chromium, Firefox and WebKit, by what a visitor would notice | `browsers_differ_only_when_a_visitor_would_notice`, and the full run in CI |
| Set up CI that builds four container images twice, checks that both builds hold the same parts, starts them, and refuses known serious weaknesses | `.github/workflows/ci.yml` |
| Built a checkable evidence chain: a second check in fresh browsers, a signed record with a published key, and exported Playwright tests that fail until a defect is fixed | EVI rows |
| Made billing safe to repeat: purchases, partial and full refunds, disputes, renewals and late or duplicate messages | FIN rows |
| Answered 129 of 131 review findings and 68 of 90 acceptance criteria with a proof that ran offline or in CI, and listed what is still open | [Matrix](acceptance-matrix.md) |
| Built a web interface without a serious or critical accessibility violation in an automated axe check, on every page, in two themes and at three widths | `apps/web/tests/journey.spec.ts` |
| Found and corrected my own overstated accuracy figures, and rebuilt the scoring so that it cannot flatter the product | [README](../../README.md), `backend/evals/` |

The work was done with Claude Code. Say so if somebody asks how it was built.

## Lines that you cannot use yet

| Claim | What is missing |
|---|---|
| Any percentage for accuracy, recall or completed journeys | The [live validation](live-validation.md). The offline benchmark uses pages that we wrote and tuned ourselves |
| "Used by customers", "in production", "processed payments" | A deployment, a real purchase and a real refund |
| "Penetration tested", "GDPR compliant", "WCAG compliant" | An outside test, a lawyer, and a check by people who use assistive technology |
| "The CrowdLens interface works in Firefox and Safari" | Its browser tests ran in Chromium only |

After the live validation, name the number together with its size, for example: "found 41 of 50 defects that two reviewers had
listed on 6 sites". Put the date and the version beside it.
