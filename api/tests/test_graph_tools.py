"""Tests for LangChain tools in app/graph/tools.py.

All tests mock httpx at the boundary so no real GitHub calls are made.
"""

from unittest.mock import MagicMock, patch

import pytest

from app.graph.tools import (
    ALL_TOOLS,
    get_adjacent_code,
    get_changed_files,
    get_diff,
    get_file_content,
    get_pr_metadata,
    set_github_context,
)

_FAKE_HEADERS = {"Authorization": "Bearer test-token", "Accept": "application/vnd.github+json"}


@pytest.fixture(autouse=True)
def github_context() -> None:
    set_github_context(
        installation_id=12345,
        repo_full_name="owner/repo",
        pr_head_sha="deadbeef",
        pr_url="https://github.com/owner/repo/pull/42",
    )


@pytest.fixture(autouse=True)
def mock_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass Redis/GitHub App token exchange in all tool tests."""
    monkeypatch.setattr("app.graph.tools._get_headers", lambda: _FAKE_HEADERS)


def _mock_response(status_code: int = 200, json_data: object = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_success = 200 <= status_code < 300
    resp.json.return_value = json_data or {}
    resp.text = text
    return resp


# ── get_pr_metadata ──────────────────────────────────────────────────────────

def test_get_pr_metadata_returns_formatted_string() -> None:
    pr_data = {
        "title": "Add login",
        "user": {"login": "alice"},
        "base": {"ref": "main", "sha": "aabbccdd"},
        "head": {"ref": "feature", "sha": "deadbeef"},
        "body": "Implements login flow",
    }
    mock_resp = _mock_response(json_data=pr_data)

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_pr_metadata.invoke({"pr_url": "https://github.com/owner/repo/pull/42"})

    assert "Add login" in result
    assert "alice" in result
    assert "main" in result


def test_get_pr_metadata_invalid_url() -> None:
    result = get_pr_metadata.invoke({"pr_url": "https://not-a-pr-url.com"})
    assert "Could not parse PR number" in result


def test_get_pr_metadata_github_error() -> None:
    mock_resp = _mock_response(status_code=404, text="Not found")

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_pr_metadata.invoke({"pr_url": "https://github.com/owner/repo/pull/99"})

    assert "GitHub API error 404" in result


# ── get_changed_files ────────────────────────────────────────────────────────

def test_get_changed_files_paginates() -> None:
    page1 = [{"filename": "src/auth.py"}, {"filename": "tests/test_auth.py"}]
    page2: list[dict] = []

    responses = [
        _mock_response(json_data=page1),
        _mock_response(json_data=page2),
    ]

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.side_effect = responses
        result = get_changed_files.invoke({"pr_url": "https://github.com/owner/repo/pull/1"})

    assert "src/auth.py" in result
    assert "tests/test_auth.py" in result


def test_get_changed_files_empty() -> None:
    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = _mock_response(json_data=[])
        result = get_changed_files.invoke({"pr_url": "https://github.com/owner/repo/pull/1"})

    assert "(no changed files)" in result


# ── get_file_content ─────────────────────────────────────────────────────────

def test_get_file_content_returns_text() -> None:
    mock_resp = _mock_response(text="def hello(): pass")

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_file_content.invoke({"path": "src/hello.py"})

    assert result == "   1 | def hello(): pass"


def test_get_file_content_truncates_large_files() -> None:
    big_content = "x" * 25_000
    mock_resp = _mock_response(text=big_content)

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_file_content.invoke({"path": "big.py"})

    assert "truncated" in result
    assert len(result) < 25_000


def test_get_file_content_404() -> None:
    mock_resp = _mock_response(status_code=404)

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_file_content.invoke({"path": "missing.py"})

    assert "File not found" in result


# ── get_diff ─────────────────────────────────────────────────────────────────

def _changed(**file: object) -> list[MagicMock]:
    """One page with the given file, then the empty page that ends the listing."""
    return [_mock_response(json_data=[{"filename": "src/foo.py", "status": "modified", **file}]),
            _mock_response(json_data=[])]


def _diff(responses: list[MagicMock], path: str = "src/foo.py") -> str:
    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.side_effect = responses
        return str(get_diff.invoke({"path": path}))


def test_get_diff_numbers_lines_as_in_the_new_file() -> None:
    patch_text = (
        "@@ -1,3 +1,3 @@ def run():\n first\n-old\n+new\n third\n"
        "@@ -20,2 +20,3 @@\n twenty\n+added\n last\n\\ No newline at end of file"
    )
    assert _diff(_changed(patch=patch_text)).split("\n") == [
        "@@ -1,3 +1,3 @@ def run():",
        "   1 |  first",
        "     | -old",
        "   2 | +new",
        "   3 |  third",
        "@@ -20,2 +20,3 @@",
        "  20 |  twenty",
        "  21 | +added",
        "  22 |  last",
        "     | \\ No newline at end of file",
    ]


def test_get_diff_reads_the_pull_request_not_the_file() -> None:
    with patch("httpx.Client") as mock_client_cls:
        get = mock_client_cls.return_value.__enter__.return_value.get
        get.side_effect = _changed(patch="@@ -0,0 +1 @@\n+x")
        get_diff.invoke({"path": "src/foo.py"})
    assert get.call_args_list[0].args[0].endswith("/repos/owner/repo/pulls/42/files")


def test_get_diff_truncates_large_diffs() -> None:
    result = _diff(_changed(patch="@@ -0,0 +1 @@\n+" + "x" * 25_000))
    assert "truncated" in result
    assert len(result) < 25_000


def test_get_diff_explains_a_missing_patch() -> None:
    assert "No text diff available" in _diff(_changed(status="renamed"))


def test_get_diff_unchanged_file() -> None:
    assert "not changed" in _diff(_changed(patch="@@ -0,0 +1 @@\n+x"), path="other.py")


def test_get_diff_github_error() -> None:
    assert "GitHub API error 500" in _diff([_mock_response(status_code=500, text="oops")])


def test_get_diff_without_a_pull_request() -> None:
    set_github_context(installation_id=1, repo_full_name="o/r", pr_head_sha="abc", pr_url="")
    assert "No pull request in context" in get_diff.invoke({"path": "src/foo.py"})


# ── get_adjacent_code ────────────────────────────────────────────────────────

def test_get_adjacent_code_returns_numbered_lines() -> None:
    file_content = "\n".join(f"line {i}" for i in range(1, 21))
    mock_resp = _mock_response(text=file_content)

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_adjacent_code.invoke({"path": "src/foo.py", "line": 10, "context_lines": 3})

    assert result.split("\n") == [f"{i:4d} | line {i}" for i in range(7, 14)]


def test_get_adjacent_code_reaches_past_the_file_size_limit() -> None:
    mock_resp = _mock_response(text="\n".join(f"line {i}" for i in range(1, 5_001)))

    with patch("httpx.Client") as mock_client_cls:
        mock_client_cls.return_value.__enter__.return_value.get.return_value = mock_resp
        result = get_adjacent_code.invoke({"path": "big.py", "line": 4_900, "context_lines": 0})

    assert result == "4900 | line 4900"


# ── ALL_TOOLS ────────────────────────────────────────────────────────────────

def test_all_tools_contains_expected_tools() -> None:
    names = {t.name for t in ALL_TOOLS}
    assert "get_pr_metadata" in names
    assert "get_changed_files" in names
    assert "get_file_content" in names
    assert "get_diff" in names
    assert "get_adjacent_code" in names
