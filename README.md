# CodeShield

Multi-agent code review for GitHub pull requests, built with LangGraph and FastAPI.

A GitHub App receives a pull request, a planner decides which specialists should read it, and their findings come back as a Check Run with line annotations.

## Status

Independent project, built in April 2026. The code is public. **I don't claim any review accuracy**, and I haven't confirmed that a hosted version is running.

| Area | State at this revision |
|---|---|
| Webhook, planner, specialists, Check Runs, dashboard | Implemented |
| Backend tests | 104 pass locally without real credentials |
| Evaluation dataset | 15 labeled examples, 2 with saved results |
| Evaluation runner | Doesn't run. See [Evaluation](#evaluation) |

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
  S1 --> A[Aggregator]
  S2 --> A
  S3 --> A
  S4 --> A
  A --> C[GitHub Check Run]
  A --> D[(Supabase)]
  D --> UI[React dashboard]
```

A specialist runs only if the project enables it and the planner doesn't skip it, so a review uses up to four.

### Engineering decisions

- **One failed specialist doesn't stop the review.** [`safe_specialist`](api/app/graph/nodes.py) records the error and returns no findings. The cost is that an empty list can mean "clean" or "failed", so read `specialist_errors` with it.
- **Parallel results are merged, not overwritten.** The [review state](api/app/graph/state.py) uses reducers for findings, errors and token counts.
- **Two model sizes.** GPT-4o plans and aggregates. GPT-4o mini runs the specialists, to stay within rate limits. Claude is an optional fallback when an Anthropic key is set.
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
make test        # backend tests, no real credentials needed
make lint        # ruff
make web-build   # production build of the dashboard
```

I ran these three on 30 December 2026 and they passed. `make type-check` has known errors, and the CI build skips it along with the dashboard lint.

## Evaluation

The [dataset](evals/README.md) has 15 labeled pull requests. Fourteen contain one known issue and one is clean. The scorer compares each finding by file, line range and severity, then compares the verdict.

The [saved results](evals/results.json) cover only the first two:

| | Result |
|---|---|
| Known issues found | 0 of 2 |
| Correct verdicts | 0 of 2 |
| Examples without a saved result | 13 |

Two results are far too few to estimate accuracy, and their zero token counts mean they may not reflect a real model run.

**The runner doesn't work at this revision.** `make eval` can't find the `evals` module. With the path corrected, the graph stops on a missing `github_installation_id`. The nightly job also passes an `--output` option that the runner doesn't accept. No evaluation blocks a merge.

I wrote up what this means in [When a completed agent review finds nothing](https://mougang.africalineage.com/lab/codeshield/), with a small replay you can run offline.

## CI and infrastructure

Four AWS CodeBuild projects are defined in `infra/modules/codebuild/`, with their steps in `buildspec/`: tests, build and deploy, Terraform, and nightly evaluation.

```bash
make infra-init    # needs TF_STATE_BUCKET, TF_STATE_KEY, TF_LOCK_TABLE, AWS_REGION
make infra-plan
make infra-apply
```

Applying this creates billable AWS resources.

## Known limitations

- The evaluation runner needs repair before any accuracy figure is possible.
- The worker marks a run complete before the last GitHub update, so a completed run doesn't prove that the check appeared.
- Model output is parsed from text. An unreadable answer becomes an empty list of findings.
- All CodeBuild projects share a role with `AdministratorAccess`, and Terraform applies automatically on `main`. Narrow both before using this in your own account.

## What I would do next

1. Repair the runner and require one result for every example.
2. Report failed and skipped specialists separately from clean ones.
3. Compare four specialists with a single reviewer at equal cost.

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
evals/          Eval dataset, runner, and results
  dataset/      YAML-labeled PR fixtures
infra/          Terraform (root config + modules)
buildspec/      CodeBuild YAMLs (test, build-deploy, terraform)
scripts/        Operational scripts (register-app.sh)
supabase/       migrations/, config.toml
web/            React + TypeScript + shadcn frontend
  src/
    contexts/   AuthContext
    hooks/      useAuth, useRunEvents
    pages/      SignIn, Dashboard, Runs, RunDetail
    lib/        api fetch helpers, queryClient, supabase client
    i18n/       en.json, fr.json
CLAUDE.md       AI assistant instructions (session constitution)
DESIGN.md       Full architecture and design document
```

## Author

Built by [Mougang Thomas Gasmyr](https://github.com/syntrydy), senior software and AI engineer in Douala, Cameroon. Read the [CodeShield case study](https://mougang.africalineage.com/work/codeshield/).

Released under the [MIT License](LICENSE).
