"""Tests for the verification stage: the code it sees, its decisions and its failures."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.graph.nodes import reviewed_findings, verifier_node
from app.graph.tools import GitHubError
from app.graph.verification import apply_decisions, relevant_code


def _finding(title: str, severity: str = "low", **extra: Any) -> dict[str, Any]:
    return {"title": title, "severity": severity, "file_path": "a.py", "line_start": 2, "line_end": 2, **extra}


def _titles(findings: list[dict[str, Any]]) -> list[str]:
    return [f["title"] for f in findings]


# ── apply_decisions ──────────────────────────────────────────────────────────

def test_dismissed_findings_keep_their_reason() -> None:
    kept, dismissed = apply_decisions(
        [_finding("A", "high"), _finding("B")],
        [{"id": 0, "decision": "dismiss", "reason": "Line 1 checks it."}, {"id": 1, "decision": "keep"}],
    )
    assert _titles(kept) == ["B"]
    assert dismissed == [{**_finding("A", "high"), "dismissed_because": "Line 1 checks it."}]


@pytest.mark.parametrize("decisions", [
    [],
    [{"id": 0, "decision": "dismiss", "reason": " "}],
    [{"id": 0, "decision": "dismiss"}],
    [{"id": 0, "decision": "unsure", "reason": "?"}],
    [{"id": 7, "decision": "dismiss", "reason": "Wrong id."}],
    [{"id": "0", "decision": "dismiss", "reason": "Text id."}],
    ["not an object"],
    [{"id": 0, "decision": "duplicate", "duplicate_of": 0}],
    [{"id": 0, "decision": "duplicate", "duplicate_of": 9}],
    [{"id": 0, "decision": "duplicate", "duplicate_of": None}],
])
def test_an_unclear_decision_keeps_the_finding(decisions: list[Any]) -> None:
    assert apply_decisions([_finding("A")], decisions) == ([_finding("A")], [])


def test_the_most_severe_duplicate_is_kept() -> None:
    kept, dismissed = apply_decisions(
        [_finding("mild"), _finding("severe", "critical")],
        [{"id": 1, "decision": "duplicate", "duplicate_of": 0, "reason": "Same query."}],
    )
    assert _titles(kept) == ["severe"]
    assert dismissed[0]["dismissed_because"] == "Same problem as: severe"


def test_findings_that_point_at_each_other_are_both_kept() -> None:
    kept, _ = apply_decisions(
        [_finding("A"), _finding("B")],
        [{"id": 0, "decision": "duplicate", "duplicate_of": 1},
         {"id": 1, "decision": "duplicate", "duplicate_of": 0}],
    )
    assert _titles(kept) == ["A", "B"]


def test_a_duplicate_of_a_dismissed_finding_is_kept() -> None:
    kept, _ = apply_decisions(
        [_finding("A"), _finding("B")],
        [{"id": 0, "decision": "dismiss", "reason": "Not true."},
         {"id": 1, "decision": "duplicate", "duplicate_of": 0}],
    )
    assert _titles(kept) == ["B"]


# ── relevant_code ────────────────────────────────────────────────────────────

def test_a_small_file_is_shown_whole() -> None:
    assert relevant_code("one\ntwo", [_finding("A")]) == "   1 | one\n   2 | two"


def test_a_large_file_is_shown_around_the_findings() -> None:
    content = "\n".join(f"line {i}" for i in range(1, 501))
    shown = relevant_code(content, [_finding("A", line_start=100, line_end=100),
                                    _finding("B", line_start=400, line_end=None)]).split("\n")
    assert shown[:2] == ["...", "  60 | line 60"]
    assert " 140 | line 140" in shown and " 141 | line 141" not in shown
    assert shown[-2:] == [" 440 | line 440", "..."]


# ── verifier_node ────────────────────────────────────────────────────────────

def _state(findings: list[dict[str, Any]]) -> Any:
    return {"run_id": "r1", "locale": "en", "findings": findings, "github_installation_id": None,
            "repo_full_name": "o/r", "pr_head_sha": "abc", "pr_url": "https://github.com/o/r/pull/1"}


def _verify(findings: list[dict[str, Any]], response: str, **fetch: Any) -> dict[str, Any]:
    with (
        patch("app.graph.nodes._get_llm", return_value=FakeListChatModel(responses=[response])),
        patch("app.graph.nodes.fetch_file", **(fetch or {"return_value": "one\ntwo"})),
    ):
        return verifier_node(_state(findings))


def test_verifier_applies_the_decisions() -> None:
    response = json.dumps({"decisions": [{"id": 0, "decision": "dismiss", "reason": "Line 1."}]})
    result = _verify([_finding("A", "high")], response)
    assert result["verified_findings"] == []
    assert _titles(result["dismissed_findings"]) == ["A"]
    assert result["specialist_errors"] == []


@pytest.mark.parametrize("response", ["not json", "{}", '{"decisions": null}'])
def test_a_failed_verifier_keeps_every_finding_and_reports_it(response: str) -> None:
    result = _verify([_finding("A")], response)
    assert _titles(result["verified_findings"]) == ["A"]
    assert result["specialist_errors"][0]["specialist"] == "verifier"


def test_an_unreadable_file_does_not_stop_the_check() -> None:
    result = _verify([_finding("A")], '{"decisions": []}', side_effect=GitHubError("File not found: a.py"))
    assert _titles(result["verified_findings"]) == ["A"]
    assert result["specialist_errors"] == []


def test_no_findings_costs_no_model_call() -> None:
    with patch("app.graph.nodes._get_llm", side_effect=AssertionError("called")):
        assert verifier_node(_state([]))["verified_findings"] == []


def test_an_empty_verified_list_is_not_replaced_by_the_raw_findings() -> None:
    assert reviewed_findings({"findings": [_finding("A")], "verified_findings": []}) == []
    assert _titles(reviewed_findings({"findings": [_finding("A")], "verified_findings": None})) == ["A"]
