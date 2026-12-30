"""Run the review graph on the labeled fixtures and score the results.

This calls the OpenAI API, which costs money. Usage, from the repository root:

    make eval                                    # the first 3 fixtures
    make eval-full                               # all fixtures
    make eval ARGS="--fixture pr_004_xss"        # one fixture

Exit codes: 0 if every review was scored, 1 if a review was incomplete or recall is
below --min-recall, 2 if the run could not start.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import yaml
from dotenv import dotenv_values

from evals.github_stub import Fixture, GitHubStub
from evals.scoring import incomplete_reason, score, summarize

ROOT = Path(__file__).resolve().parent.parent
DATASET_DIR = ROOT / "evals" / "dataset"
DEFAULT_OUTPUT = ROOT / "evals" / "results.json"
FAST_SUBSET = 3

# Settings the app requires but an evaluation must not use for real. They also
# override a developer's .env, so a run can't write to a live project.
_ISOLATED_ENV = {
    "SUPABASE_URL": "https://supabase.invalid",
    "SUPABASE_PUBLISHABLE_KEY": "unused",
    "SUPABASE_SECRET_KEY": "unused",
    "GITHUB_APP_ID": "1",
    "GITHUB_APP_SLUG": "unused",
    "GITHUB_WEBHOOK_SECRET": "unused",
    "LANGSMITH_API_KEY": "unused",
    "LANGSMITH_TRACING": "false",
    "LANGCHAIN_TRACING_V2": "false",
    # The Claude fallback would mix two providers in one result.
    "ANTHROPIC_API_KEY": "",
}


def configure_environment() -> bool:
    """Isolate the run from live services. Return False without an OpenAI key."""
    key = os.environ.get("OPENAI_API_KEY") or dotenv_values(ROOT / ".env").get("OPENAI_API_KEY")
    if not key or key.startswith("<"):
        return False
    os.environ.update(_ISOLATED_ENV, OPENAI_API_KEY=key)
    return True


def load_fixtures(subset: str | None = None, fixture_id: str | None = None) -> list[Fixture]:
    paths = sorted(DATASET_DIR.glob("*.yaml"))
    if fixture_id:
        paths = [p for p in paths if p.stem == fixture_id]
    if subset == "fast":
        paths = paths[:FAST_SUBSET]
    return [yaml.safe_load(p.read_text()) for p in paths]


def review(fixture: Fixture) -> tuple[dict[str, Any], set[str]]:
    """Run the production graph on one fixture. Return its final state and the files read."""
    from app.graph.graph import compiled_graph
    from app.graph.prompts import FALLBACK_PROMPTS
    from app.graph.state import ReviewState

    owner, repo = fixture["pr_url"].split("/")[3:5]
    state: ReviewState = {
        "run_id": fixture["id"],
        "project_id": "evaluation",
        "pr_url": fixture["pr_url"],
        "pr_head_sha": fixture["pr_head_sha"],
        "pr_base_sha": fixture["pr_base_sha"],
        "locale": fixture["locale"],
        "enabled_specialists": fixture["enabled_specialists"],
        "github_installation_id": None,
        "repo_full_name": f"{owner}/{repo}",
        "severity_threshold": "low",
        "plan": None,
        "changed_files": [],
        "findings": [],
        "specialist_errors": [],
        "verified_findings": None,
        "dismissed_findings": [],
        "final_review": None,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
    }
    github = GitHubStub(fixture)
    with (
        patch("app.graph.tools.httpx", github.httpx_module),
        patch("app.core.supabase.get_service_client", MagicMock()),
        # The prompts in this repository, not whatever the LangSmith Hub serves today.
        patch("app.graph.nodes.get_prompt", FALLBACK_PROMPTS.__getitem__),
    ):
        result: dict[str, Any] = compiled_graph.invoke(state)
    return result, github.files_read


def evaluate(fixture: Fixture) -> dict[str, Any]:
    """Review and score one fixture. A review that didn't fully run is never scored."""
    from app.worker.tasks import _estimate_cost

    started = time.monotonic()
    row: dict[str, Any] = {"fixture_id": fixture["id"]}
    try:
        result, files_read = review(fixture)
    except Exception as exc:
        return {**row, "status": "incomplete", "reason": f"{type(exc).__name__}: {exc}"}

    tokens_in, tokens_out = result["total_input_tokens"], result["total_output_tokens"]
    row |= {
        "latency_s": round(time.monotonic() - started, 2),
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "estimated_cost_usd": _estimate_cost(tokens_in, tokens_out),
        "files_read": sorted(files_read),
    }
    if reason := incomplete_reason(result):
        return {**row, "status": "incomplete", "reason": reason}
    return {**row, "status": "scored", **score(fixture, result)}


def _revision() -> str | None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    try:
        return git("rev-parse", "HEAD") + ("-dirty" if git("status", "--porcelain") else "")
    except (OSError, subprocess.CalledProcessError):
        return None


def build_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    from app.graph.nodes import _PRIMARY_MODEL, _SPECIALIST_MODEL

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "revision": _revision(),
        "models": {"planner_verifier_aggregator": _PRIMARY_MODEL, "specialists": _SPECIALIST_MODEL},
        "summary": summarize(rows),
        "fixtures": rows,
    }


def _print_row(row: dict[str, Any]) -> None:
    if row["status"] == "incomplete":
        print(f"  {row['fixture_id']:<28} INCOMPLETE  {row['reason']}")
        return
    print(
        f"  {row['fixture_id']:<28} "
        f"found {row['matched_findings']}/{row['expected_findings']}  "
        f"unexpected {row['unexpected_findings']}  "
        f"verdict {row['produced_verdict']} ({'ok' if row['verdict_correct'] else 'wrong'})  "
        f"{row['latency_s']:.1f}s"
    )


def _print_summary(summary: dict[str, Any]) -> None:
    def ratio(value: float | None) -> str:
        return "not measured" if value is None else f"{value:.0%}"

    print(f"\n  Scored            {summary['scored']} of {summary['fixtures']}")
    print(f"  Recall            {ratio(summary['recall'])} "
          f"({summary['matched_findings']} of {summary['expected_findings']})")
    print(f"  Precision         {ratio(summary['precision'])} "
          f"({summary['unexpected_findings']} unexpected findings)")
    print(f"  Verdict accuracy  {ratio(summary['verdict_accuracy'])}")
    before = summary["before_verification"]
    print(f"  Before the check  recall {ratio(before['recall'])}, "
          f"{before['unexpected_findings']} unexpected, verdicts {ratio(before['verdict_accuracy'])}")
    print(f"  Estimated cost    ${summary['estimated_cost_usd']:.4f}")


def exit_code(summary: dict[str, Any], min_recall: float | None) -> int:
    if summary["incomplete"]:
        print(f"\nFAILED: {summary['incomplete']} incomplete review(s)")
        return 1
    if min_recall is not None and (summary["recall"] is None or summary["recall"] < min_recall):
        print(f"\nFAILED: recall is below {min_recall:.0%}")
        return 1
    return 0


def main(argv: list[str] | None = None, reviewer: Callable[[Fixture], dict[str, Any]] = evaluate) -> int:
    parser = argparse.ArgumentParser(description="Score CodeShield on its labeled fixtures")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--subset", choices=["fast"], help=f"only the first {FAST_SUBSET} fixtures")
    group.add_argument("--fixture", help="only this fixture ID")
    parser.add_argument("--min-recall", type=float, help="fail below this recall, from 0 to 1")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="where to write the JSON")
    args = parser.parse_args(argv)

    fixtures = load_fixtures(args.subset, args.fixture)
    if not fixtures:
        print("No matching fixture", file=sys.stderr)
        return 2
    if not configure_environment():
        print("Set OPENAI_API_KEY in the environment or in .env", file=sys.stderr)
        return 2

    print(f"Reviewing {len(fixtures)} fixture(s)")
    rows = []
    for fixture in fixtures:
        rows.append(reviewer(fixture))
        _print_row(rows[-1])

    report = build_report(rows)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    _print_summary(report["summary"])
    return exit_code(report["summary"], args.min_recall)


if __name__ == "__main__":
    sys.exit(main())
