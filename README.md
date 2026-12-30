# CodeShield

[![CI](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml/badge.svg)](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml)

Multi-agent code review for GitHub pull requests, built with LangGraph and FastAPI.

A GitHub App receives a pull request, a planner decides which specialists should read it, and their findings come back as a Check Run with line annotations.

## Status

Independent project, built in April 2026. The code is public. In its latest evaluation it found 10 of 14 known issues but also blocked a correct change, so treat it as an experiment. I haven't confirmed that a hosted version is running.

| Area | State at this revision |
|---|---|
| Webhook, planner, specialists, Check Runs, dashboard | Implemented |
| Backend tests | 158 pass without real credentials |
| Evaluation | 15 of 15 examples scored, 10 of 14 known issues found, 9 of 15 verdicts correct. See [Results](#results) |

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

The [dataset](evals/README.md) has 15 labeled examples. Fourteen contain one known issue and one is clean. The runner sends each example through the real graph and tools, then scores the findings and the verdict.

```bash
make eval         # the first 3 examples
make eval-full    # all 25
```

You need an `OPENAI_API_KEY` in your environment or in `.env`. Each run calls the paid OpenAI API. It uses nothing else: GitHub is simulated, and Supabase and LangSmith are switched off.

A review that didn't fully run is reported as incomplete and fails the run. It never counts as a result.

### Results

Two runs on 30 December 2026, with GPT-4o and GPT-4o mini. Between them, I gave the specialists line numbers and a working diff tool. Prompts, labels and scoring stayed the same. The [latest report](evals/results.json) and the [first report](https://github.com/syntrydy/codeshield/blob/02ecc4a9dad06f6367c6dd1fcfba89e5e17f46dc/evals/results.json) list every finding.

| | First run | With line numbers and diffs |
|---|---|---|
| Reviews completed | 15 of 15 | 15 of 15 |
| Known issues found | 5 of 14 (36%) | 10 of 14 (71%) |
| Correct verdicts | 11 of 15 (73%) | 9 of 15 (60%) |
| Findings that match no label | 25 of 31 | 33 of 49 |
| Findings on the clean example | 0 | 5 |
| Median time per review | 20 seconds | 21 seconds |
| Estimated cost of the run | $0.36 | $0.37 |

**CodeShield is not reliable enough to approve or block a change on its own.** It now finds more, and it also raises more false alarms. In the latest run it asked for changes on the one correct example, reporting a null dereference that the code already guards against. It also approved an off-by-one error and a race condition.

Comparing each finding with its label shows:

- Two of the ten matches are luck, in the N+1 query and string concatenation examples. A finding about another problem pointed at the right lines. That leaves eight real matches, against four in the first run.
- Right issue, wrong position is now rare. It happened in five examples in the first run. In the latest, one finding had the right line and too low a severity.
- Answers change between runs. The race condition was found in the first run and missed in the second.

These are 15 short examples and one run per version. Part of the difference may be chance, and the figures don't predict results on real pull requests. An earlier results file was invalid, and [the evaluation notes](evals/README.md#earlier-results) explain why.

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

1. Reduce false alarms, starting with findings that the surrounding code already handles.
2. Repeat each run to measure how much results vary.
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
