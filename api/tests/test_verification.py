"""Tests for the verification stage: the code it sees, its decisions and its failures."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from app.graph.nodes import reviewed_findings, verifier_node
from app.graph.tools import GitHubError
from app.graph.verification import (
    apply_decisions,
    confirmation_notes,
    dismiss_after_check,
    dismissal_reason,
    relevant_code,
    verdict_for,
)


def _finding(title: str, severity: str = "low", **extra: Any) -> dict[str, Any]:
    return {"title": title, "severity": severity, "file_path": "a.py", "line_start": 2, "line_end": 2, **extra}


def _titles(findings: list[dict[str, Any]]) -> list[str]:
    return [f["title"] for f in findings]


# ── apply_decisions ──────────────────────────────────────────────────────────

def test_dismissed_findings_keep_their_reason() -> None:
    kept, dismissed = apply_decisions(
        [_finding("A"), _finding("B")],
        [{"id": 0, "decision": "dismiss", "reason": "Line 1 checks it."}, {"id": 1, "decision": "keep"}],
    )
    assert _titles(kept) == ["B"]
    assert dismissed == [{**_finding("A"), "dismissed_because": "Line 1 checks it."}]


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


def test_the_verifier_chooses_between_equal_duplicates() -> None:
    kept, _ = apply_decisions(
        [_finding("vague"), _finding("precise")],
        [{"id": 0, "decision": "duplicate", "duplicate_of": 1}],
    )
    assert _titles(kept) == ["precise"]


@pytest.mark.parametrize("severity", ["medium", "high", "critical"])
def test_the_first_pass_cannot_dismiss_a_serious_finding(severity: str) -> None:
    kept, dismissed = apply_decisions(
        [_finding("A", severity)], [{"id": 0, "decision": "dismiss", "reason": "A preference."}]
    )
    assert (_titles(kept), dismissed) == (["A"], [])


# ── dismissal_reason ─────────────────────────────────────────────────────────

_CODE = "def f(x):\n    if x is None:\n        return 0\n    return x.y"


@pytest.mark.parametrize(("check", "removed"), [
    ({"outcome": "prevented", "protecting_line": "if x is None:", "reason": "Checked."}, True),
    ({"outcome": "prevented", "protecting_line": "  if  x is None:", "reason": "Checked."}, True),
    ({"outcome": "prevented", "protecting_line": "if x is not None:", "reason": "Invented."}, False),
    ({"outcome": "prevented", "protecting_line": None, "reason": "No quote."}, False),
    ({"outcome": "prevented", "protecting_line": "x", "reason": "Too short."}, False),
    ({"outcome": "unfounded", "reason": "General advice."}, True),
    ({"outcome": "unfounded", "reason": ""}, False),
    ({"outcome": "unsure", "reason": "Depends on the caller."}, False),
    ({"outcome": "real", "reason": "It fails."}, False),
    ({}, False),
])
def test_a_dismissal_needs_a_reason_and_a_real_quote(check: dict[str, Any], removed: bool) -> None:
    assert (dismissal_reason(check, _CODE) is not None) is removed


# ── apply_decisions, continued ───────────────────────────────────────────────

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


def _verify(findings: list[dict[str, Any]], *responses: str, **fetch: Any) -> dict[str, Any]:
    with (
        patch("app.graph.nodes._get_llm", return_value=FakeListChatModel(responses=list(responses))),
        patch("app.graph.nodes.fetch_file", **(fetch or {"return_value": "one\ntwo"})),
    ):
        return verifier_node(_state(findings))


def test_verifier_applies_the_decisions() -> None:
    response = json.dumps({"decisions": [{"id": 0, "decision": "dismiss", "reason": "Line 1."}]})
    result = _verify([_finding("A")], response)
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


def test_serious_findings_are_checked_one_by_one() -> None:
    result = _verify(
        [_finding("prevented", "high"), _finding("minor"), _finding("true", "medium")],
        '{"decisions": []}',
        json.dumps({"outcome": "prevented", "protecting_line": "one and only", "reason": "Line 1."}),
        json.dumps({"outcome": "real", "reason": "Line 2 fails."}),
        return_value="one and only\ntwo",
    )
    assert _titles(result["verified_findings"]) == ["minor", "true"]
    assert result["dismissed_findings"][0]["dismissed_because"] == "Line 1. Prevented by: one and only"
    assert result["specialist_errors"] == []


def test_an_unreadable_single_check_keeps_every_finding_and_reports_it() -> None:
    result = _verify([_finding("A", "high")], '{"decisions": []}', "not json")
    assert _titles(result["verified_findings"]) == ["A"]
    assert result["specialist_errors"][0]["specialist"] == "verifier"


def test_a_serious_finding_without_readable_code_is_kept_unchecked() -> None:
    result = _verify([_finding("A", "high")], '{"decisions": []}', side_effect=GitHubError("File not found"))
    assert _titles(result["verified_findings"]) == ["A"]
    assert result["specialist_errors"] == []


def test_no_findings_costs_no_model_call() -> None:
    with patch("app.graph.nodes._get_llm", side_effect=AssertionError("called")):
        assert verifier_node(_state([]))["verified_findings"] == []


def test_an_empty_verified_list_is_not_replaced_by_the_raw_findings() -> None:
    assert reviewed_findings({"findings": [_finding("A")], "verified_findings": []}) == []
    assert _titles(reviewed_findings({"findings": [_finding("A")], "verified_findings": None})) == ["A"]


# ── Verdict and notes ────────────────────────────────────────────────────────

@pytest.mark.parametrize(("severities", "verdict"), [
    ([], "approve"), (["info", "low"], "approve"), (["low", "medium"], "comment"),
    (["medium", "high"], "request_changes"), (["critical"], "request_changes"),
])
def test_the_verdict_follows_the_worst_finding(severities: list[str], verdict: str) -> None:
    assert verdict_for([_finding("A", s) for s in severities]) == verdict


@pytest.mark.parametrize(("kept", "dismissed", "verdict"), [
    ([], "high", "comment"), (["low"], "critical", "comment"), ([], "medium", "approve"),
    (["high"], "high", "request_changes"),
])
def test_a_dismissed_serious_finding_prevents_approval(kept: list[str], dismissed: str, verdict: str) -> None:
    flagged = dismiss_after_check(_finding("B", dismissed), "Line 9 checks it.")
    assert verdict_for([_finding("A", s) for s in kept], [flagged]) == verdict


@pytest.mark.parametrize(("severity", "shown"), [("medium", False), ("high", True), ("critical", True)])
def test_a_dismissed_serious_finding_stays_visible(severity: str, shown: bool) -> None:
    notes = confirmation_notes([dismiss_after_check(_finding("Path", severity), "Line 9 checks it.")], "en")
    assert ("**Path**" in notes and "`a.py:2`" in notes and "Line 9 checks it." in notes) is shown


def test_notes_follow_the_language_of_the_review() -> None:
    assert "À confirmer" in confirmation_notes([dismiss_after_check(_finding("A", "high"), "Ligne 9.")], "fr")


def test_repeats_need_no_confirmation() -> None:
    _, dismissed = apply_decisions(
        [_finding("A", "high"), _finding("B", "high")],
        [{"id": 1, "decision": "duplicate", "duplicate_of": 0}],
    )
    assert len(dismissed) == 1
    assert confirmation_notes(dismissed, "en") == ""
