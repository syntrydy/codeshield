# CodeShield

[![CI](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml/badge.svg)](https://github.com/syntrydy/codeshield/actions/workflows/ci.yml)

Multi-agent code review for GitHub pull requests, built with LangGraph and FastAPI.

A GitHub App receives a pull request, a planner decides which specialists should read it, and their findings come back as a Check Run with line annotations.

## Status

Independent project, built in April 2026. The code is public. In its first complete evaluation it found 5 of 14 known issues, so treat it as an experiment. I haven't confirmed that a hosted version is running.

| Area | State at this revision |
|---|---|
| Webhook, planner, specialists, Check Runs, dashboard | Implemented |
| Backend tests | 158 pass without real credentials |
| Evaluation | 15 of 15 examples scored, 5 of 14 known issues found. See [Results](#results) |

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
make lint type-check test     # backend, no real credentials needed
make web-lint web-build       # dashboard
```

[CI](.github/workflows/ci.yml) runs the same checks on every push and pull request.

## Evaluation

The [dataset](evals/README.md) has 15 labeled examples. Fourteen contain one known issue and one is clean. The runner sends each example through the real graph and tools, then scores the findings and the verdict.

```bash
make eval         # the first 3 examples
make eval-full    # all 15
```

You need an `OPENAI_API_KEY` in your environment or in `.env`. Each run calls the paid OpenAI API. It uses nothing else: GitHub is simulated, and Supabase and LangSmith are switched off.

A review that didn't fully run is reported as incomplete and fails the run. It never counts as a result.

### Results

One run on 30 December 2026, with GPT-4o and GPT-4o mini. The [full report](evals/results.json) lists every finding.

| | Result |
|---|---|
| Reviews completed | 15 of 15 |
| Known issues found | 5 of 14 (36%) |
| Correct verdicts | 11 of 15 (73%) |
| Findings that match no label | 25 of 31 |
| False alarms on the clean example | 0 |
| Median time per review | 20 seconds |
| Estimated cost of the run | $0.36 |

**CodeShield is not reliable enough to approve a change on its own.** It approved code with a cross-site scripting hole and code with a null dereference.

I also read every finding by hand:

- One of the five matches is luck. In the N+1 query example, a finding about SQL injection pointed at the right line for the wrong reason.
- In five other examples, a specialist described the right issue, but with the wrong line or too low a severity. The file tool doesn't show line numbers, which may explain the line errors.
- Answers change between runs. The security specialist reported the SQL injection in one trial and missed it in others.

These are 15 short examples and one run, so the figures don't predict results on real pull requests. An earlier results file was invalid, and [the evaluation notes](evals/README.md#earlier-results) explain why.

## CI and infrastructure

GitHub Actions checks every change and deploys nothing. For AWS, four CodeBuild projects are defined in `infra/modules/codebuild/`, with their steps in `buildspec/`: tests, build and deploy, Terraform, and a nightly evaluation.

```bash
make infra-init    # needs TF_STATE_BUCKET, TF_STATE_KEY, TF_LOCK_TABLE, AWS_REGION
make infra-plan
make infra-apply
```

Applying this creates billable AWS resources, and the nightly evaluation calls the paid OpenAI API.

## Known limitations

- It misses most of the known issues in its own evaluation, and most findings match no label.
- The `get_diff` tool receives file metadata instead of a diff, because GitHub's contents endpoint doesn't return diffs. Specialists rely on the full file instead.
- The worker marks a run complete before the last GitHub update, so a completed run doesn't prove that the check appeared.
- Model output is parsed from text. An unreadable answer becomes an empty list of findings.
- All CodeBuild projects share a role with `AdministratorAccess`, and Terraform applies automatically on `main`. Narrow both before using this in your own account.

## What I would do next

1. Show line numbers to the specialists, then measure again.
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
