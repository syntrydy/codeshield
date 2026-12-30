"""Tests for the evaluation runner. The real graph and tools run with a scripted model."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.graph.tools import get_diff, get_file_content, set_github_context
from evals import run
from evals.github_stub import GitHubStub
from evals.rescore import rescore
from evals.scoring import finding_matches, incomplete_reason, line_overlap, score, summarize

FIXTURES = run.load_fixtures()
SQL_INJECTION = next(f for f in FIXTURES if f["id"] == "pr_001_sql_injection")
CLEAN = next(f for f in FIXTURES if not f["expected_findings"])


class ScriptedModel(BaseChatModel):
    """Reads a file like a specialist would, then reports the given findings."""

    findings: list[dict[str, Any]] = []
    path: str = ""
    fail_specialists: bool = False
    decisions: list[dict[str, Any]] = []
    check: dict[str, Any] = {"outcome": "real", "reason": "It happens."}
    seen: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        self.seen.extend(str(m.content) for m in messages)
        system = str(messages[0].content)
        calls: list[dict[str, Any]] = []
        if "planning stage" in system:
            text = json.dumps({"change_type": "feature", "changed_files": [self.path]})
        elif "aggregation stage" in system:
            verdict = "request_changes" if self.findings else "approve"
            text = json.dumps({"summary": "Done.", "verdict": verdict, "findings": []})
        elif "first verification stage" in system:
            text = json.dumps({"decisions": self.decisions})
        elif "second verification stage" in system:
            text = json.dumps(self.check)
        elif self.fail_specialists:
            raise RuntimeError("rate limited")
        elif not isinstance(messages[-1], ToolMessage):
            text = ""
            calls = [{"name": "get_file_content", "args": {"path": self.path}, "id": "1"}]
        else:
            text = json.dumps(self.findings if "security specialist" in system else [])
        usage = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
        message = AIMessage(content=text, tool_calls=calls, usage_metadata=usage)
        return ChatResult(generations=[ChatGeneration(message=message)])


def _evaluate(fixture: dict[str, Any], **options: Any) -> tuple[dict[str, Any], ScriptedModel]:
    model = ScriptedModel(path=fixture["changed_files"][0]["path"], seen=[], **options)
    with patch("app.graph.nodes._get_llm", return_value=model):
        return run.evaluate(fixture), model


def _finding(expected: dict[str, Any], **changes: Any) -> dict[str, Any]:
    start, end = expected["line_range"]
    return {"file_path": expected["file"], "line_start": start, "line_end": end,
            "severity": expected["severity"], "title": "Issue", **changes}


# ── The whole pipeline ───────────────────────────────────────────────────────

def test_specialists_receive_the_fixture_code() -> None:
    row, model = _evaluate(SQL_INJECTION)
    assert row["files_read"] == ["api/users.py"]
    assert any("SELECT * FROM users" in text for text in model.seen)


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f["id"])
def test_tools_show_the_labeled_line_numbers(fixture: dict[str, Any]) -> None:
    github = GitHubStub(fixture)
    owner, repo = fixture["pr_url"].split("/")[3:5]
    set_github_context(installation_id=None, repo_full_name=f"{owner}/{repo}",
                       pr_head_sha=fixture["pr_head_sha"], pr_url=fixture["pr_url"])
    with patch("app.graph.tools.httpx", github.httpx_module):
        for file in fixture["changed_files"]:
            content = get_file_content.invoke({"path": file["path"]})
            diff = get_diff.invoke({"path": file["path"]})
            for number, line in enumerate(file["content"].splitlines(), start=1):
                assert f"{number:4d} | {line}" in content.split("\n")
                assert f"{number:4d} | +{line}" in diff.split("\n")


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f["id"])
def test_labels_never_reach_the_model(fixture: dict[str, Any]) -> None:
    _, model = _evaluate(fixture)
    seen = " ".join(" ".join(model.seen).split())
    labels = [fixture["description"], *(e["description"] for e in fixture["expected_findings"])]
    assert fixture["id"] not in seen
    assert not any(" ".join(label.split()) in seen for label in labels)


def test_a_correct_review_is_scored() -> None:
    row, _ = _evaluate(SQL_INJECTION, findings=[_finding(SQL_INJECTION["expected_findings"][0])])
    assert (row["status"], row["matched_findings"], row["verdict_correct"]) == ("scored", 1, True)
    assert row["unexpected_findings"] == 0
    assert row["estimated_cost_usd"] > 0


def test_a_dismissed_finding_counts_only_before_verification() -> None:
    finding = {**_finding(SQL_INJECTION["expected_findings"][0]), "file_path": "api/users.py"}
    row, _ = _evaluate(CLEAN, findings=[{**finding, "file_path": CLEAN["changed_files"][0]["path"]}],
                       check={"outcome": "unfounded", "reason": "Line 9 checks it."})
    assert (row["produced_findings"], row["unexpected_findings"]) == (0, 0)
    assert row["before_verification"]["unexpected_findings"] == 1
    assert row["before_verification"]["produced_verdict"] == "request_changes"
    assert row["dismissed"][0]["dismissed_because"] == "Line 9 checks it."


def test_a_missed_issue_is_scored_as_missed() -> None:
    row, _ = _evaluate(SQL_INJECTION)
    assert (row["status"], row["matched_findings"], row["verdict_correct"]) == ("scored", 0, False)


def test_a_failed_specialist_makes_the_review_incomplete() -> None:
    row, _ = _evaluate(SQL_INJECTION, fail_specialists=True)
    assert row["status"] == "incomplete"
    assert "rate limited" in row["reason"]


def test_a_crash_makes_the_review_incomplete() -> None:
    with patch.object(run, "review", side_effect=KeyError("missing")):
        assert run.evaluate(SQL_INJECTION)["status"] == "incomplete"


# ── Scoring ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("produced", "overlap"), [
    ((10, 11), 1.0), ((10, 10), 0.5), ((1, 50), 1.0), ((12, 14), 0.0), ((1, 9), 0.0),
])
def test_line_overlap(produced: tuple[int, int], overlap: float) -> None:
    assert line_overlap(produced, (10, 11)) == overlap


@pytest.mark.parametrize(("changes", "matches"), [
    ({}, True),
    ({"line_end": None}, True),
    ({"severity": "high"}, True),
    ({"severity": "medium"}, False),
    ({"severity": "urgent"}, False),
    ({"file_path": "other.py"}, False),
    ({"line_start": None}, False),
])
def test_finding_matches(changes: dict[str, Any], matches: bool) -> None:
    expected = {"file": "a.py", "line_range": [3, 4], "severity": "critical"}
    assert finding_matches(_finding(expected, **changes), expected) is matches


def test_any_finding_on_clean_code_is_unexpected() -> None:
    result = {"findings": [{"file_path": "x.py", "line_start": 1, "severity": "low"}],
              "final_review": {"verdict": "comment"}}
    row = score(CLEAN, result)
    assert (row["unexpected_findings"], row["verdict_correct"]) == (1, False)


def test_a_review_without_model_output_is_incomplete() -> None:
    result = {"final_review": {"verdict": "approve"}, "total_output_tokens": 0}
    assert incomplete_reason(result) == "no model output was recorded"


def test_summary_counts_clean_examples_that_were_not_approved() -> None:
    noisy = {"severity": "high", "file_path": "x.py", "line_start": 1}
    result = {"findings": [noisy], "verified_findings": [], "final_review": {"verdict": "approve"}}
    summary = summarize([{"status": "scored", "latency_s": 1.0, **score(CLEAN, result)}])
    assert (summary["clean_examples"], summary["clean_examples_not_approved"]) == (1, 0)
    assert summary["before_verification"]["clean_examples_not_approved"] == 1


def test_nothing_to_measure_is_not_a_perfect_score() -> None:
    summary = summarize([{"fixture_id": "x", "status": "incomplete", "reason": "error"}])
    assert summary["recall"] is None
    assert summary["precision"] is None
    assert summary["incomplete"] == 1


# ── Command line ─────────────────────────────────────────────────────────────

def _main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: Any, *args: str) -> tuple[int, Any]:
    monkeypatch.setattr(run, "configure_environment", lambda: True)
    output = tmp_path / "results.json"
    code = run.main(["--subset", "fast", "--output", str(output), *args], reviewer=rows)
    return code, json.loads(output.read_text())


def _scored(matched: int) -> Any:
    def reviewer(fixture: dict[str, Any]) -> dict[str, Any]:
        expected = fixture["expected_findings"][0]
        findings = [_finding(expected)] if matched else []
        result = {"findings": findings, "final_review": {"verdict": "request_changes"}}
        return {"fixture_id": fixture["id"], "status": "scored", "latency_s": 1.0,
                "estimated_cost_usd": 0.01, **score(fixture, result)}
    return reviewer


def test_main_writes_a_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, report = _main(tmp_path, monkeypatch, _scored(1), "--min-recall", "0.6")
    assert code == 0
    assert report["summary"]["recall"] == 1.0
    assert len(report["fixtures"]) == run.FAST_SUBSET


def test_main_fails_below_the_minimum_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _main(tmp_path, monkeypatch, _scored(0), "--min-recall", "0.6")[0] == 1


def test_one_incomplete_review_fails_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = _scored(1)

    def reviewer(fixture: dict[str, Any]) -> dict[str, Any]:
        if fixture is SQL_INJECTION or fixture["id"] == SQL_INJECTION["id"]:
            return {"fixture_id": fixture["id"], "status": "incomplete", "reason": "timeout"}
        return good(fixture)  # type: ignore[no-any-return]

    code, report = _main(tmp_path, monkeypatch, reviewer)
    assert code == 1
    assert report["summary"]["recall"] == 1.0
    assert report["summary"]["scored"] == run.FAST_SUBSET - 1


def test_main_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(run, "dotenv_values", lambda _: {})
    assert run.main(["--subset", "fast"]) == 2


# ── Dataset ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f["id"])
def test_fixture_labels_are_consistent(fixture: dict[str, Any]) -> None:
    files = {f["path"]: f["content"].splitlines() for f in fixture["changed_files"]}
    severities = set()
    for expected in fixture["expected_findings"]:
        first, last = expected["line_range"]
        assert 1 <= first <= last <= len(files[expected["file"]])
        severities.add(expected["severity"])
    # The verdict rules in the aggregator prompt.
    if severities & {"critical", "high"}:
        verdict = "request_changes"
    else:
        verdict = "comment" if "medium" in severities else "approve"
    assert fixture["expected_verdict"] == verdict
    comments = re.findall(r"#.*", "\n".join(line for lines in files.values() for line in lines))
    assert not [c for c in comments if re.search(r"bug|vulnerab|insecure|unsafe|n\+1", c, re.I)]


# ── Published results ────────────────────────────────────────────────────────

def test_the_readme_matches_the_saved_reports() -> None:
    folder = run.ROOT / "evals" / "reports" / "2026-12-30-verifier"
    rows = rescore([json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))])
    after = summarize(rows)
    before = after["before_verification"]
    clean, reviews = after["clean_examples"], after["scored"]

    def blocked(source: list[dict[str, Any]]) -> int:
        return sum(r["produced_verdict"] == "request_changes" and not r["expected_findings"] for r in source)

    def let_through(source: list[dict[str, Any]]) -> int:
        return sum(r["produced_verdict"] == "approve" and not r["verdict_correct"] for r in source)

    first = [r["before_verification"] for r in rows]
    readme = (run.ROOT / "README.md").read_text()
    for line in (
        f"| Findings that match no label | {before['unexpected_findings']} | {after['unexpected_findings']} |",
        f"| Known issues shown to the reader | {before['matched_findings']} of {after['expected_findings']} "
        f"| {after['matched_or_flagged']} of {after['expected_findings']} |",
        f"| Correct verdicts | {before['correct_verdicts']} of {reviews} | {after['correct_verdicts']} of {reviews} |",
        f"| Correct code not approved | {before['clean_examples_not_approved']} of {clean} "
        f"| {after['clean_examples_not_approved']} of {clean} |",
        f"| Correct code blocked | {blocked(first)} of {clean} | {blocked(rows)} of {clean} |",
        f"| Flawed changes approved | {let_through(first)} | {let_through(rows)} |",
    ):
        assert line in readme
