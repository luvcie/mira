"""Tests for safe auto-approve and auto-merge guardrails."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mira.config import AutoMergeConfig, _strip_deployment_only_settings
from mira.core.auto_merge import check_review_eligibility, maybe_auto_merge
from mira.models import (
    KeyIssue,
    PRInfo,
    ReviewComment,
    ReviewResult,
    Severity,
    WalkthroughConfidenceScore,
    WalkthroughResult,
)


def _clean_result(
    *,
    score: int = 5,
    comments: list[ReviewComment] | None = None,
    key_issues: list[KeyIssue] | None = None,
    skipped_paths: list[str] | None = None,
    failed_chunks: int = 0,
    total_paths: list[str] | None = None,
    with_walkthrough: bool = True,
    reviewer_label: str = "",
) -> ReviewResult:
    wt = (
        WalkthroughResult(
            summary="Clean change.",
            confidence_score=WalkthroughConfidenceScore(
                score=score, label="Safe", reason="Looks good."
            ),
        )
        if with_walkthrough
        else None
    )
    return ReviewResult(
        comments=comments or [],
        key_issues=key_issues or [],
        walkthrough=wt,
        skipped_paths=skipped_paths or [],
        failed_chunks=failed_chunks,
        total_paths=total_paths or ["src/app.ts"],
        reviewed_paths=total_paths or ["src/app.ts"],
        reviewer_label=reviewer_label,
    )


class _DummyProvider:
    def __init__(self, unresolved: list[Any] | None = None) -> None:
        self._unresolved = unresolved or []

    async def _resolve_token(self) -> str:
        return "ghs_test_token"

    async def get_unresolved_bot_threads(self, pr_info: PRInfo, bot_name: str) -> list[Any]:
        assert isinstance(pr_info, PRInfo)
        assert pr_info.owner == "octo-org"
        return list(self._unresolved)


class _MockGitHubMergeApi:
    def __init__(
        self,
        *,
        pr_overrides: dict[str, Any] | None = None,
        files: list[str] | None = None,
        files_pages: list[list[str]] | None = None,
        reviews: list[dict[str, Any]] | None = None,
        commits: list[str] | None = None,
        base_commits: list[str] | None = None,
        check_runs: list[dict[str, Any]] | None = None,
        commit_statuses: list[dict[str, Any]] | None = None,
        approve_status: int = 200,
        merge_status: int = 200,
    ) -> None:
        self.pr: dict[str, Any] = {
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "head": {"sha": "abc12345", "repo": {"full_name": "octo-org/demo-app"}},
            "base": {"sha": "base0000", "repo": {"full_name": "octo-org/demo-app"}},
            "user": {"login": "octo-dev"},
            "labels": [],
            "title": "feat: add widget",
            "body": "Adds the widget.",
        }
        if pr_overrides:
            self.pr.update(pr_overrides)
        self.files_pages = files_pages or [files or ["src/app.ts"]]
        self.reviews = reviews or []
        self.commits = commits or ["abc12345"]
        self.base_commits = base_commits or []
        self.check_runs = (
            check_runs
            if check_runs is not None
            else [
                {"name": "Mira", "status": "in_progress", "conclusion": None},
                {"name": "CI", "status": "completed", "conclusion": "success"},
            ]
        )
        self.commit_statuses = commit_statuses or []
        self.approve_status = approve_status
        self.merge_status = merge_status
        self.approved_payloads: list[dict[str, Any]] = []
        self.merge_payloads: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if method == "GET" and path == "/repos/octo-org/demo-app/pulls/7":
            return httpx.Response(200, json=self.pr)
        if method == "GET" and path == "/repos/octo-org/demo-app/pulls/7/files":
            page = int(request.url.params.get("page", "1"))
            items = self.files_pages[page - 1] if 1 <= page <= len(self.files_pages) else []
            headers: dict[str, str] = {}
            if page < len(self.files_pages):
                next_url = f"https://api.github.com{path}?per_page=100&page={page + 1}"
                headers["Link"] = f'<{next_url}>; rel="next"'
            return httpx.Response(
                200,
                json=[f if isinstance(f, dict) else {"filename": f} for f in items],
                headers=headers,
            )
        if method == "GET" and path == "/repos/octo-org/demo-app/pulls/7/reviews":
            return httpx.Response(200, json=self.reviews)
        if method == "GET" and path.startswith("/repos/octo-org/demo-app/compare/"):
            base, _, head = path.rsplit("/", 1)[1].partition("...")
            if "missing0" in (base, head):
                return httpx.Response(404, json={"message": "Not Found"})
            if base == self.pr["base"]["sha"]:  # is head already in the base branch?
                status = "behind" if head in self.base_commits else "ahead"
            else:  # is base still in the PR head's history?
                status = "ahead" if base in self.commits + self.base_commits else "diverged"
            return httpx.Response(200, json={"status": status})
        if method == "GET" and path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": self.check_runs})
        if method == "GET" and path.endswith("/status"):
            return httpx.Response(200, json={"statuses": self.commit_statuses})
        if method == "POST" and path == "/repos/octo-org/demo-app/pulls/7/reviews":
            self.approved_payloads.append(json.loads(request.content.decode("utf-8")))
            if self.approve_status >= 400:
                return httpx.Response(self.approve_status, json={"message": "review failed"})
            return httpx.Response(200, json={"id": 101, "state": "APPROVED"})
        if method == "PUT" and path == "/repos/octo-org/demo-app/pulls/7/merge":
            self.merge_payloads.append(json.loads(request.content.decode("utf-8")))
            if self.merge_status >= 400:
                return httpx.Response(self.merge_status, json={"message": "forbidden"})
            return httpx.Response(200, json={"merged": True, "sha": "merged999"})
        return httpx.Response(404, json={"message": f"Unhandled {method} {path}"})


def test_auto_merge_stripped_from_untrusted_repo_overlay() -> None:
    overlay = {
        "auto_merge": {"enabled": True, "min_confidence": 1},
        "review": {"walkthrough": True},
    }
    cleaned = _strip_deployment_only_settings(overlay)
    assert "auto_merge" not in cleaned
    assert cleaned["review"]["walkthrough"] is True


def test_review_eligibility_guardrails() -> None:
    cfg = AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"])

    ok, _ = check_review_eligibility(cfg, "octo-org/demo-app", _clean_result(score=5))
    assert ok is True

    # Wrong repo
    ok, reason = check_review_eligibility(cfg, "octo-org/other", _clean_result(score=5))
    assert not ok and "allowlist" in reason

    # Score 4/5 rejected when min_confidence=5
    ok, reason = check_review_eligibility(cfg, "octo-org/demo-app", _clean_result(score=4))
    assert not ok and "4/5" in reason

    # Missing walkthrough rejected
    ok, reason = check_review_eligibility(
        cfg, "octo-org/demo-app", _clean_result(with_walkthrough=False)
    )
    assert not ok and "walkthrough" in reason

    # Incomplete review (skipped paths or failed chunks) rejected
    ok, reason = check_review_eligibility(
        cfg, "octo-org/demo-app", _clean_result(skipped_paths=["big.ts"])
    )
    assert not ok and "incomplete" in reason

    ok, reason = check_review_eligibility(cfg, "octo-org/demo-app", _clean_result(failed_chunks=1))
    assert not ok and "incomplete" in reason

    # Any comment rejected by default (even suggestion)
    suggestion = ReviewComment(
        path="src/app.ts",
        line=10,
        end_line=10,
        severity=Severity.SUGGESTION,
        category="style",
        title="nit",
        body="nit",
        confidence=0.8,
    )
    ok, reason = check_review_eligibility(
        cfg, "octo-org/demo-app", _clean_result(comments=[suggestion])
    )
    assert not ok and "suggestion" in reason

    # Key issue rejected
    ok, reason = check_review_eligibility(
        cfg,
        "octo-org/demo-app",
        _clean_result(key_issues=[KeyIssue(issue="bug", path="src/app.ts", line=5)]),
    )
    assert not ok and "key issue" in reason

    # Excluded sensitive path rejected (including zero-directory /**/ match)
    ok, reason = check_review_eligibility(
        cfg,
        "octo-org/demo-app",
        _clean_result(total_paths=[".github/workflows/ci.yml"]),
    )
    assert not ok and "exclude_paths" in reason

    ok, reason = check_review_eligibility(
        cfg,
        "octo-org/demo-app",
        _clean_result(total_paths=["migrations/001.sql"]),
    )
    assert not ok and "exclude_paths" in reason


@pytest.mark.asyncio
async def test_auto_merge_happy_path_approves_and_sha_locked_squashes() -> None:
    api = _MockGitHubMergeApi()
    cfg = AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"], method="squash")
    outcome = await maybe_auto_merge(
        cfg=cfg,
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5, reviewer_label="6.2 Sol (high)"),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.eligible is True
    assert outcome.approved is True
    assert outcome.merged is True
    assert api.approved_payloads[0]["event"] == "APPROVE"
    assert api.approved_payloads[0]["commit_id"] == "abc12345"
    assert (
        api.approved_payloads[0]["body"]
        == "Auto-approved by [Mira](https://miracode.ai/) (6.2 Sol (high), confidence 5/5, 0 issues found)."
    )
    assert api.merge_payloads[0] == {
        "sha": "abc12345",
        "merge_method": "squash",
        "commit_title": "feat: add widget (#7)",
        "commit_message": "Adds the widget.",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"pr_overrides": {"draft": True}}, "draft"),
        ({"pr_overrides": {"mergeable": False}}, "merge conflicts"),
        (
            {
                "pr_overrides": {
                    "head": {"sha": "new99999", "repo": {"full_name": "octo-org/demo-app"}}
                }
            },
            "SHA moved",
        ),
        (
            {
                "pr_overrides": {
                    "head": {"sha": "abc12345", "repo": {"full_name": "attacker/demo-app"}}
                }
            },
            "external fork",
        ),
        ({"pr_overrides": {"labels": [{"name": "do-not-merge"}]}}, "blocked by label"),
        ({"files": ["db/migrations/001.sql"]}, "exclude_paths"),
        ({"files_pages": [["src/app.ts"], ["db/migrations/002.sql"]]}, "exclude_paths"),
        (
            {"files": [{"filename": "src/x.sql", "previous_filename": "db/migrations/003.sql"}]},
            "exclude_paths",
        ),
        (
            {"reviews": [{"user": {"login": "teammate"}, "state": "CHANGES_REQUESTED"}]},
            "requested changes",
        ),
        (
            {
                "reviews": [
                    {"user": {"login": "teammate"}, "state": "CHANGES_REQUESTED"},
                    {"user": {"login": "teammate"}, "state": "DISMISSED"},
                ]
            },
            "requested changes",
        ),
        (
            {"check_runs": [{"name": "CI", "status": "completed", "conclusion": "failure"}]},
            "CI check",
        ),
        (
            {"check_runs": [{"name": "CI", "status": "in_progress", "conclusion": None}]},
            "CI check",
        ),
        (
            {"commit_statuses": [{"context": "ci/build", "state": "failure"}]},
            "commit status",
        ),
    ],
)
async def test_auto_merge_blocks_unsafe_live_pr_states(
    overrides: dict[str, Any], expected_fragment: str
) -> None:
    api = _MockGitHubMergeApi(**overrides)
    cfg = AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"])
    outcome = await maybe_auto_merge(
        cfg=cfg,
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.eligible is False
    assert outcome.merged is False
    assert expected_fragment in outcome.reason
    assert api.merge_payloads == []
    # Only a CI run that has not finished is worth re-checking later.
    assert outcome.ci_pending is ("in_progress" in str(overrides))


@pytest.mark.asyncio
async def test_auto_merge_blocks_unresolved_threads_disallowed_author_and_empty_sha() -> None:
    api = _MockGitHubMergeApi()

    # Empty head_sha rejected before network calls
    outcome_sha = await maybe_auto_merge(
        cfg=AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"]),
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome_sha.eligible is False
    assert "head SHA" in outcome_sha.reason

    # Unresolved bot thread (even if outdated) blocks merge
    outcome_thread = await maybe_auto_merge(
        cfg=AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"]),
        provider=_DummyProvider(unresolved=[{"id": "t1", "is_outdated": True}]),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome_thread.eligible is False
    assert "unresolved" in outcome_thread.reason

    # allowed_authors blocks non-allowlisted PR author
    outcome_author = await maybe_auto_merge(
        cfg=AutoMergeConfig(
            enabled=True,
            repos=["octo-org/demo-app"],
            allowed_authors=["trusted-maintainer"],
        ),
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome_author.eligible is False
    assert "allowed_authors" in outcome_author.reason


@pytest.mark.asyncio
async def test_auto_merge_aborts_merge_if_approval_fails() -> None:
    api = _MockGitHubMergeApi(approve_status=500)
    cfg = AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"], approve=True, merge=True)
    outcome = await maybe_auto_merge(
        cfg=cfg,
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.eligible is True
    assert outcome.approved is False
    assert outcome.merged is False
    assert api.merge_payloads == []


@pytest.mark.asyncio
async def test_auto_merge_handles_missing_contents_write_403_gracefully() -> None:
    api = _MockGitHubMergeApi(merge_status=403)
    cfg = AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"])
    outcome = await maybe_auto_merge(
        cfg=cfg,
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.eligible is True
    assert outcome.approved is True
    assert outcome.merged is False
    assert "Contents: Read & write" in outcome.reason


@pytest.mark.asyncio
async def test_custom_approve_message_and_walkthrough_title() -> None:
    api = _MockGitHubMergeApi()
    cfg = AutoMergeConfig(
        enabled=True,
        repos=["octo-org/demo-app"],
        approve_message="Shipped by {bot_name} via [Mira](https://miracode.ai/) ({model}, {score}/5, {method}) {literal}",
    )
    res = _clean_result(score=5, reviewer_label="Opus 5.5 (medium)")
    outcome = await maybe_auto_merge(
        cfg=cfg,
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=res,
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.merged is True
    assert (
        api.approved_payloads[0]["body"]
        == "Shipped by mira-bot via [Mira](https://miracode.ai/) (Opus 5.5 (medium), 5/5, merge) {literal}"
    )
    assert res.walkthrough is not None
    md = res.walkthrough.to_markdown(
        title="[Mira](https://miracode.ai/) PR Walkthrough",
        reviewer_label="Reviewed by Opus 5.5 (medium) · Security by 6.2 Sol (high)",
    )
    assert "## [Mira](https://miracode.ai/) PR Walkthrough" in md
    assert "Reviewed by Opus 5.5 (medium) · Security by 6.2 Sol (high)" in md


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {
            "check_runs": [
                {"name": "slow", "status": "in_progress", "conclusion": None},
                {"name": "lint", "status": "completed", "conclusion": "failure"},
            ]
        },
        {
            "check_runs": [{"name": "slow", "status": "in_progress", "conclusion": None}],
            "commit_statuses": [{"context": "ci/build", "state": "failure"}],
        },
    ],
)
async def test_failed_ci_wins_over_still_running_ci(overrides: dict[str, Any]) -> None:
    api = _MockGitHubMergeApi(**overrides)
    outcome = await maybe_auto_merge(
        cfg=AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"]),
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.merged is False
    assert outcome.ci_pending is False
    assert "failure" in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("current_checks", [[False], [True, False]])
async def test_superseded_evaluation_sends_no_approval_or_merge(
    current_checks: list[bool],
) -> None:
    """A newer evaluation can supersede this one before approval or between approval and merge."""
    api = _MockGitHubMergeApi()
    answers = iter(current_checks)
    outcome = await maybe_auto_merge(
        cfg=AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"]),
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
        still_current=lambda: next(answers),
    )
    assert outcome.merged is False
    assert "superseded" in outcome.reason
    assert len(api.approved_payloads) == len(current_checks) - 1
    assert api.merge_payloads == []


def _bot_review(sha: str, login: str = "mira-bot[bot]") -> dict[str, Any]:
    return {"user": {"login": login}, "state": "COMMENTED", "commit_id": sha}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reviews", "commits", "base_commits", "expected_method"),
    [
        # Fix commits pushed on top of the first reviewed commit: squash them away.
        (
            [_bot_review("old11111"), _bot_review("abc12345")],
            ["old11111", "abc12345"],
            [],
            "squash",
        ),
        # Reviewed once at the head: keep the author's commits.
        ([_bot_review("abc12345")], ["first000", "abc12345"], [], "merge"),
        # Force-pushed tidy history: the first reviewed commit is gone, keep commits.
        ([_bot_review("gone9999"), _bot_review("abc12345")], ["abc12345"], [], "merge"),
        # Only a human reviewed the older commit.
        ([_bot_review("old11111", login="octo-dev")], ["old11111", "abc12345"], [], "merge"),
        # Reviewed commit no longer exists on GitHub: lookup error falls back to merge.
        ([_bot_review("missing0"), _bot_review("abc12345")], ["abc12345"], [], "merge"),
        # Stacked PR: the reviewed commit landed in base through another PR, keep commits.
        (
            [_bot_review("shared11"), _bot_review("abc12345")],
            ["abc12345"],
            ["shared11"],
            "merge",
        ),
    ],
)
async def test_auto_method_squashes_only_after_fix_rounds(
    reviews: list[dict[str, Any]],
    commits: list[str],
    base_commits: list[str],
    expected_method: str,
) -> None:
    api = _MockGitHubMergeApi(reviews=reviews, commits=commits, base_commits=base_commits)
    outcome = await maybe_auto_merge(
        cfg=AutoMergeConfig(enabled=True, repos=["octo-org/demo-app"], method="auto"),
        provider=_DummyProvider(),
        owner="octo-org",
        repo="demo-app",
        number=7,
        pr_url="https://github.com/octo-org/demo-app/pull/7",
        head_sha="abc12345",
        result=_clean_result(score=5),
        bot_name="mira-bot",
        transport=httpx.MockTransport(api.handler),
    )
    assert outcome.merged is True
    assert api.merge_payloads[0]["merge_method"] == expected_method
    assert ("commit_title" in api.merge_payloads[0]) is (expected_method == "squash")
