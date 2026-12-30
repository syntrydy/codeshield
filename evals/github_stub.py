"""An in-memory GitHub that serves the evaluation fixtures.

The fixtures describe pull requests that don't exist on GitHub. Answering at the
HTTP level lets the real agent tools run unchanged, so an evaluation exercises
the same code path as a review.
"""

from __future__ import annotations

import base64
import re
from functools import partial
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import httpx

Fixture = dict[str, Any]

_PULL = re.compile(r"^/repos/[^/]+/[^/]+/pulls/(\d+)(/files)?$")
_CONTENTS = re.compile(r"^/repos/[^/]+/[^/]+/contents/(.+)$")


def _added_file_patch(content: str) -> str:
    """The patch GitHub returns for a new file. The fixtures have no earlier version."""
    lines = content.splitlines()
    return "\n".join([f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)])


class GitHubStub:
    """Serves one fixture and records which files the agents read."""

    def __init__(self, fixture: Fixture) -> None:
        self._fixture = fixture
        self._files = {f["path"]: f["content"] for f in fixture["changed_files"]}
        self._number = int(fixture["pr_url"].rstrip("/").split("/")[-1])
        self.files_read: set[str] = set()

    @property
    def httpx_module(self) -> SimpleNamespace:
        """Stand-in for the `httpx` name inside `app.graph.tools`."""
        return SimpleNamespace(
            Client=partial(httpx.Client, transport=httpx.MockTransport(self._handle))
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if pull := _PULL.match(path):
            if int(pull.group(1)) != self._number:
                return httpx.Response(404, json={"message": "Not Found"})
            return self._changed_files(request) if pull.group(2) else self._metadata()
        if contents := _CONTENTS.match(path):
            return self._contents(contents.group(1), request)
        return httpx.Response(404, json={"message": "Not Found"})

    def _metadata(self) -> httpx.Response:
        # The fixture description names the defect, so it must never reach a model.
        return httpx.Response(200, json={
            "title": f"Update {', '.join(self._files)}",
            "user": {"login": "contributor"},
            "body": None,
            "base": {"ref": "main", "sha": self._fixture["pr_base_sha"]},
            "head": {"ref": "change", "sha": self._fixture["pr_head_sha"]},
        })

    def _changed_files(self, request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page", "1") != "1":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[
            {"filename": path, "status": "added", "patch": _added_file_patch(content)}
            for path, content in self._files.items()
        ])

    def _contents(self, path: str, request: httpx.Request) -> httpx.Response:
        content = self._files.get(path)
        if content is None:
            return httpx.Response(404, json={"message": "Not Found"})
        self.files_read.add(path)
        if "raw" in request.headers.get("accept", ""):
            return httpx.Response(200, text=content)
        # GitHub ignores the diff media type on this endpoint and returns JSON.
        return httpx.Response(200, json={
            "path": path,
            "encoding": "base64",
            "content": base64.b64encode(content.encode()).decode(),
        })
