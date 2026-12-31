# Switch the review model

The standing policy names the review model in `reviewer` (`usai:<model>`). `cohort qualify`,
`cohort rereview` and `evidence qualify` use that model when `--model` is absent, so scripts do not
need to name it. A `--model` that differs from the policy is refused (`policy_reviewer_mismatch`).
Only the first `qualify`, which writes the policy, needs `--model` (`model_required`).

## Command

Set the environment variable that the models config names for its API key. Then run a dry run:

```sh
.venv/bin/python -m tools.intake.cohort set-model --root . \
  --policy config/standing-policy.local.json \
  --models-config config/usai-models.local.json --model MODEL
```

Add `--apply` to make the switch. Run it between intake runs: a run in progress is pinned to the
policy it started with, and its later reviews and publication are refused.

## What it does

1. It asks the provider for its current model list. A model that is not in the list is refused
   (`model_not_offered`).
2. It reports the reviews that the switch repeats (`rereview`: documents, model calls and
   approximate prompt tokens).
3. With `--apply`, it keeps the old policy as `<name>-v<version>.local.json`, adds the model to the
   models config if it is absent, and writes the next policy version last.

Criteria, scope and budget do not change.

## What happens to existing reviews

- **Qualified:** the new version lists the old one in `carries`. These documents stay published,
  with no model call.
- **Held, rejected or unfinished:** `qualify` reviews these again with the new model the next time it reads
  their inbox. The dry run counts them for all inboxes. The new model can qualify a document that the
  old model rejected.

To go back, run `set-model` with the old model. This makes another version and keeps all carried
reviews.

Tests: `tests/test_intake_cohort.py::RereviewTests` (`test_a_model_switch_keeps_qualified_reviews_and_counts_the_reviews_it_repeats`,
`test_a_model_switch_counts_reviews_an_interrupted_run_left_unfinished`,
`test_a_refused_model_switch_changes_nothing`) and
`tests/test_model_review.py::TransportTests::test_offered_models_reads_the_configured_provider_list_and_reports_a_refused_key`.
