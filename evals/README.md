# Evaluation

Measures what CodeShield finds on code with known issues.

```bash
make eval                                # the first 3 examples
make eval-full                           # all 25
make eval ARGS="--fixture pr_004_xss"    # one example
```

Run these from the repository root with `OPENAI_API_KEY` set in the environment or in `.env`. They call the paid OpenAI API and write `evals/results.json`, which git ignores. Copy a report worth keeping to `reports/`.

## How it works

```mermaid
flowchart LR
  F[Labeled example] --> G[Simulated GitHub]
  G --> R[Real graph, tools<br/>and models]
  R --> C{Did every<br/>step run?}
  C -->|yes| S[Score]
  C -->|no| I[Incomplete]
```

| File | Role |
|---|---|
| `run.py` | Runs the graph on each example and writes the report |
| `github_stub.py` | Answers the agents' GitHub requests with the example's code, as newly added files |
| `scoring.py` | Compares findings with labels |
| `rescore.py` | Applies changed verdict rules to saved reports, without calling a model |
| `reports/` | Saved results |
| `dataset/` | The examples |

The run uses the prompts in this repository, not the LangSmith Hub, so a result belongs to a commit. The Claude fallback is off, so one provider produces every answer. The labels never reach a model.

## Metrics

`flagged_findings` counts serious findings that the verifier dismissed but left in the summary for a person to confirm. `matched_or_flagged` counts known issues that a reader would see either way.

Each review is scored twice: what it publishes, and what the specialists proposed before the verifier checked it (`before_verification`). Both come from the same model answers, so the difference is the effect of the verifier.

| Metric | Meaning |
|---|---|
| Recall | Expected findings that were found: same file, at least half of the expected lines, severity within one level |
| Precision | Produced findings that match a label. An unexpected finding may still be valid, so this is a lower bound |
| Verdict accuracy | Verdicts equal to the expected one |
| Estimated cost | From token counts and a blended rate. It is not an invoice |

A ratio with nothing to measure is `null`, never 0 or 1. A review is incomplete if it crashed, if a specialist failed, or if there was no verdict or model output. Incomplete reviews are left out of the metrics, counted separately, and make the run fail.

**A match is about position, not meaning.** A finding about another problem on the same lines counts as found. Read the titles in the report before you trust a score.

**Clean examples** have no known issue. `clean_examples_not_approved` counts those that did not get an approval.

**Not detected:** a specialist whose answer can't be parsed returns an empty list, which looks like a clean review. The saved report lists every finding and the files that were read, to help spot this.

## Adding an example

```yaml
id: pr_016_example            # same as the file name
pr_url: https://github.com/codeshield-eval/fixtures/pull/16   # fictional, unique number
expected_findings:
  - specialist: security      # security | correctness | performance | style
    file: src/login.py
    line_range: [42, 55]
    severity: critical        # info | low | medium | high | critical
    description: "Why this is a problem"
negative_findings:            # notes for a person reading the results, not scored
  - description: "What would be wrong to report"
expected_verdict: request_changes   # approve | comment | request_changes
```

The expected verdict follows from the worst label: `request_changes` for a critical or high issue, `comment` for medium, `approve` otherwise. The tests check this, the line numbers, and that no code comment gives the answer away.

## Earlier results

Until December 2026 this folder held [two saved results](https://github.com/syntrydy/codeshield/blob/076e644cb756a264bea07f2f0f0a782305326e22/evals/results.json), both recorded as missed issues. They don't measure review quality. When they were saved, the specialists were still [placeholders](https://github.com/syntrydy/codeshield/blob/6603bae3162ca107b3b484f7adab195813dbaaa5/api/app/graph/nodes.py#L66-L102) that always returned no findings and an approval. No model was called, which is why the file shows zero tokens.

The runner had two more faults that would have spoiled any later run:

- The example pull requests don't exist on GitHub, and nothing served their code to the agents.
- An empty review received a precision of 1.0.

The labels had errors too. Two examples had a code comment that named the bug, and four expected a verdict that the prompt's own rules exclude. I corrected them before any new run.
