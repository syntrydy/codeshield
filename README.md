# CodeShield

[![CI](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml/badge.svg)](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml)

Multi-agent code review for GitHub pull requests, built with LangGraph and FastAPI.

A GitHub App receives a pull request, a planner decides which specialists should read it, and their findings come back as a Check Run with line annotations.

## Status

Independent project, built in April 2026. The code is public. In its latest evaluation it left about half of the correct examples unapproved and approved some flawed ones, so treat it as an experiment. I haven't confirmed that a hosted version is running.

| Area | State at this revision |
|---|---|
| Webhook, planner, specialists, Check Runs, dashboard | Implemented |
| Backend tests | 269 pass without real credentials |
| Evaluation | 75 of 75 reviews scored, 40 of 48 known issues shown, 47 of 75 verdicts correct. See [Results](#results) |

## The problem

A review can finish without catching a known issue. CodeShield splits a review between specialists so that each one can be traced, and keeps a labeled dataset to compare their findings with expected answers.

## Architecture

```mermaid
flowchart LR
  PR[Pull request] --> W[FastAPI webhook<br/>signature check]
  W --> Q[SQS and Lambda<br/>or a local thread]
  Q --> P[Planner]
  P --> S1[Security]
  P --> S2[Correctness]
  P --> S3[Performance]
  P --> S4[Style]
  S1 --> V[Verifier]
  S2 --> V
  S3 --> V
  S4 --> V
  V --> A[Aggregator]
  A --> C[GitHub Check Run]
  A --> D[(Supabase)]
  D --> UI[React dashboard]
```

A specialist runs only if the project enables it and the planner doesn't skip it, so a review uses up to four.

### Engineering decisions

- **One failed specialist doesn't stop the review.** [`safe_specialist`](api/app/graph/nodes.py) records the error and returns no findings. The cost is that an empty list can mean "clean" or "failed", so read `specialist_errors` with it.
- **Findings are checked before they are published.** The [verifier](api/app/graph/verification.py) rereads the code and removes findings that it contradicts, that name no consequence, or that repeat another. Each medium or higher finding gets its own check, and "the code already prevents this" counts only with a quoted line that exists. When it is unsure or fails, the finding stays. Dismissed findings are recorded as a run event with a reason, and high or critical ones stay in the summary for a person to confirm.
- **The verdict is computed, not chosen by a model.** It follows from the worst published finding, so the two can't disagree. A change is never approved while a dismissed high or critical finding awaits confirmation.
- **Parallel results are merged, not overwritten.** The [review state](api/app/graph/state.py) uses reducers for findings, errors and token counts.
- **Two model sizes.** GPT-4o plans, verifies and aggregates. GPT-4o mini runs the specialists, to stay within rate limits. Claude is an optional fallback when an Anthropic key is set.
- **Retries skip finished runs.** The [worker](api/app/worker/tasks.py) checks the run status before it starts.

## Stack

| Layer | Technology |
|---|---|
| API and agents | Python 3.12, FastAPI, LangGraph, LangChain, Pydantic |
| Worker | AWS Lambda fed by SQS, or a background thread locally |
| Dashboard | React 18, TypeScript, Vite, shadcn/ui, TanStack Query |
| Data, sign-in, live updates | Supabase |
| Token and idempotency cache | DynamoDB on AWS, Redis locally |
| Models and tracing | OpenAI, optional Anthropic, LangSmith |
| Infrastructure | Terraform for App Runner, Lambda, SQS, S3, CloudFront and CodeBuild |

[DESIGN.md](DESIGN.md) is the original design document. Where it differs from the code, the code is right.

## Run it locally

You need Docker, [`uv`](https://docs.astral.sh/uv/getting-started/installation/), `pnpm`, the [Supabase CLI](https://supabase.com/docs/guides/cli), a Supabase project, a GitHub App, and OpenAI and LangSmith keys. Reviews call paid model APIs.

```bash
git clone https://github.com/syntrydy/codeshield.git
cd codeshield
cp .env.example .env     # fill in your values
make db-push             # apply the database schema
make up                  # API, Redis and dashboard
```

Open `http://localhost:5173`, sign in with GitHub and install the App. To run the dashboard outside Docker, use `make web-dev`.

## GitHub App setup

### Register the App (one-time)

```bash
./scripts/register-app.sh
# Or for a GitHub org:
./scripts/register-app.sh --org your-org
```

This creates the App in your GitHub account and stores the private key and webhook secret in AWS Secrets Manager. After running it, add `GITHUB_APP_ID` and `GITHUB_APP_SLUG` to your `.env`.

If `gh` CLI registration isn't available, the script prints step-by-step manual instructions.

### Receive webhooks locally

Use [smee.io](https://smee.io) to forward GitHub webhook events to your local API:

```bash
npm install -g smee-client
smee --url https://smee.io/<your-channel> --target http://localhost:8000/webhooks/github
```

Point the webhook URL in your GitHub App settings to your smee.io channel.

## Test it

```bash
make lint type-check test     # backend, no real credentials needed
make web-lint web-build       # dashboard
```

[CI](.github/workflows/ci.yml) runs the same checks on every push and pull request.

## Evaluation

The [dataset](evals/README.md) has 25 labeled examples. Sixteen contain one known issue and nine are correct code. The runner sends each example through the real graph and tools, then scores the findings and the verdict.

```bash
make eval         # the first 3 examples
make eval-full    # all 25
```

You need an `OPENAI_API_KEY` in your environment or in `.env`. Each run calls the paid OpenAI API. It uses nothing else: GitHub is simulated, and Supabase and LangSmith are switched off.

A review that didn't fully run is reported as incomplete and fails the run. It never counts as a result.

### Results

Three runs on 30 December 2026, 75 reviews in total, with GPT-4o and GPT-4o mini. Each review is scored before and after the verifier, on the same model answers.

| | Without the verifier | With it |
|---|---|---|
| Findings that match no label | 174 | 76 |
| Known issues shown to the reader | 40 of 48 | 40 of 48 |
| Correct verdicts | 47 of 75 | 47 of 75 |
| Correct code not approved | 17 of 27 | 14 of 27 |
| Correct code blocked | 8 of 27 | 3 of 27 |
| Flawed changes approved | 5 | 5 |

All 75 reviews completed. The median review took about 25 seconds, and the three runs cost an estimated $2.03.

**CodeShield is not reliable enough to approve or block a change on its own.** The verifier removes more than half of the noise, but it missed a target set before the runs: at most 9 of the 27 reviews of correct code left unapproved. The result was 14.

- **It can be fooled.** One example checks a path by comparing text, which lets a neighbouring folder through. The verifier accepted that check in two of three runs. It also dismissed one report of a stock race condition. That is why a dismissed high or critical finding stays in the summary and prevents approval. Two of the 40 known issues are shown only that way.
- **It does worse on new examples.** Five examples were written just before these runs. On those, 6 of 15 verdicts were correct, against 9 without the verifier. The other 20 had been seen while the verifier was being built, so their results are flattering.
- **Verdicts were recalculated.** The runs used [an earlier commit](https://github.com/syntrydy/codeshield/commit/9d4a9d57034feb37a68bfd71230257965013c63b). The verdict rules changed afterwards, and [`rescore.py`](evals/rescore.py) applied the current ones to the [three saved reports](evals/reports/2026-12-30-verifier/). No model was called again.

These are 25 short examples, and a match is about position, not meaning. The figures don't predict results on real pull requests.

**Earlier the same day**, on the first 15 examples and before the verifier existed, giving the specialists line numbers and a working diff tool raised the known issues found from [5 of 14](https://github.com/syntrydy/codeshield/blob/02ecc4a9dad06f6367c6dd1fcfba89e5e17f46dc/evals/results.json) to [10 of 14](https://github.com/syntrydy/codeshield/blob/b052c5d74ad2fb7526a7953935e256cf0ba2e02e/evals/results.json). Correct verdicts fell from 11 to 9 of 15. An older results file was invalid, and [the evaluation notes](evals/README.md#earlier-results) explain why.

## CI and infrastructure

GitHub Actions checks every change and deploys nothing. For AWS, four CodeBuild projects are defined in `infra/modules/codebuild/`, with their steps in `buildspec/`: tests, build and deploy, Terraform, and a nightly evaluation.

```bash
make infra-init    # needs TF_STATE_BUCKET, TF_STATE_KEY, TF_LOCK_TABLE, AWS_REGION
make infra-plan
make infra-apply
```

Applying this creates billable AWS resources, and the nightly evaluation calls the paid OpenAI API.

## Known limitations

- Most findings match no label, and it can block a correct change.
- The verifier can dismiss a real problem. It also reads the code under review, so text in a pull request could try to influence it.
- The worker marks a run complete before the last GitHub update, so a completed run doesn't prove that the check appeared.
- Model output is parsed from text. An unreadable answer becomes an empty list of findings.
- All CodeBuild projects share a role with `AdministratorAccess`, and Terraform applies automatically on `main`. Narrow both before using this in your own account.

## What I would do next

1. Measure on examples taken from real pull requests, kept apart from those used for development.
2. Try a stronger model for the verifier, which can be fooled by an incomplete protection.
3. Report failed and skipped specialists separately from clean ones.
4. Compare four specialists with a single reviewer at equal cost.

## Project structure

```
api/            Python backend (FastAPI + LangGraph)
  app/
    core/       config, auth, supabase clients, github app, logging
    api/        FastAPI routes (projects, runs, integrations, health)
    webhooks/   GitHub webhook handler
    graph/      LangGraph state, nodes, graph assembly
    worker/     dispatch.py, tasks.py (run_review), lambda_handler.py
  tests/
evals/          Evaluation runner, scoring and simulated GitHub
  dataset/      Labeled examples in YAML
  reports/      Saved results
infra/          Terraform (root config + modules)
buildspec/      CodeBuild steps
scripts/        Operational scripts (register-app.sh)
supabase/       migrations/, config.toml
web/            React + TypeScript + shadcn frontend
  src/
    contexts/   AuthContext
    hooks/      useAuth, useRunEvents
    pages/      SignIn, Dashboard, Runs, RunDetail
    lib/        api fetch helpers, queryClient, supabase client
    i18n/       en.json, fr.json
CLAUDE.md       Conventions for AI coding assistants
DESIGN.md       Full architecture and design document
```

## Author

Built by [Mougang Thomas Gasmyr](https://github.com/syntrydy), senior software and AI engineer in Douala, Cameroon. Read the [CodeShield case study](https://mougang.africalineage.com/work/codeshield/).

Released under the [MIT License](LICENSE).
