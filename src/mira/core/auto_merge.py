"""Greptile-inspired safe auto-approve and auto-merge engine for GitHub PRs.

All policy settings live under deployment-only ``auto_merge`` config (stripped
from untrusted per-repo ``.mira.yaml`` overlays). Before approving or merging,
every safety invariant is verified against both the review result and live
GitHub PR state, and the merge call is atomically pinned to ``head_sha``.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import PurePosixPath
from typing import Any

import httpx

from mira.config import AutoMergeConfig
from mira.models import PRInfo, ReviewResult, Severity
from mira.providers.base import CHECK_RUN_NAME

logger = logging.getLogger(__name__)

_GITHUB_API_URL = os.environ.get("MIRA_GITHUB_API_URL", "https://api.github.com").rstrip("/")
_PASSING_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_MAX_GITHUB_PAGES = 30


@dataclass(frozen=True)
class AutoMergeOutcome:
    """Result of evaluating and optionally executing auto-approve / auto-merge."""

    eligible: bool
    approved: bool = False
    merged: bool = False
    reason: str = ""
    # True when the only blocker is CI that has not finished yet (worth re-checking later).
    ci_pending: bool = False


def _path_matches_pattern(path: str, pattern: str) -> bool:
    """Match a POSIX repo path against a glob pattern including ``**``."""
    clean_path = path.lstrip("/")
    clean_pat = pattern.lstrip("/")
    if fnmatch(clean_path, clean_pat):
        return True
    try:
        if PurePosixPath(clean_path).match(clean_pat):
            return True
    except ValueError:
        pass
    if clean_pat.startswith("**/") and fnmatch(clean_path, clean_pat[3:]):
        return True
    if "/**/" in clean_pat and fnmatch(clean_path, clean_pat.replace("/**/", "/")):
        return True
    if clean_pat.endswith("/**"):
        prefix = clean_pat[:-3].rstrip("/")
        if clean_path == prefix or clean_path.startswith(prefix + "/"):
            return True
    return False


def _next_link(response: httpx.Response) -> str | None:
    link_header = response.headers.get("link") or ""
    m = _NEXT_LINK_RE.search(link_header)
    return m.group(1) if m else None


async def _fetch_paginated(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    items_key: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Fetch all pages of a GitHub REST list endpoint; fails closed if capped."""
    collected: list[dict[str, Any]] = []
    next_url: str | None = url
    next_params = params
    for _ in range(_MAX_GITHUB_PAGES):
        if next_url is None:
            return collected, None
        resp = await client.get(next_url, params=next_params)
        if resp.status_code >= 400:
            return None, f"HTTP {resp.status_code}"
        data = resp.json()
        page_items = data.get(items_key) if (items_key and isinstance(data, dict)) else data
        if isinstance(page_items, list):
            collected.extend(it for it in page_items if isinstance(it, dict))
        next_url = _next_link(resp)
        next_params = None
    return None, "pagination limit exceeded"


def check_review_eligibility(
    cfg: AutoMergeConfig,
    repo_full: str,
    result: ReviewResult,
) -> tuple[bool, str]:
    """Deterministic pre-flight checks against the review result alone."""
    if not cfg.enabled:
        return False, "auto_merge disabled"

    if cfg.repos:
        allowed_repos = {r.strip().lower() for r in cfg.repos if r.strip()}
        if repo_full.lower() not in allowed_repos:
            return False, f"repo {repo_full} not in auto_merge.repos allowlist"

    if result.skipped_reason:
        return False, f"review skipped ({result.skipped_reason})"

    if result.skipped_paths:
        return False, f"review incomplete ({len(result.skipped_paths)} file(s) skipped)"

    if result.failed_chunks or result.failed_paths:
        return False, "review incomplete (one or more chunks failed)"

    if result.security_failures:
        return False, "security pass incomplete"

    wt = result.walkthrough
    cs = wt.confidence_score if wt is not None else None
    if cfg.require_walkthrough and cs is None:
        return False, "walkthrough confidence score missing"
    if cs is not None and cs.score < cfg.min_confidence:
        return False, f"confidence score {cs.score}/5 below required {cfg.min_confidence}/5"

    if result.key_issues:
        return False, f"{len(result.key_issues)} key issue(s) present"

    for comment in result.comments:
        if comment.severity >= Severity.WARNING:
            return False, f"review found {comment.severity.name.lower()} comment(s)"
        if not cfg.allow_suggestions:
            return False, f"review found {comment.severity.name.lower()} comment(s)"

    for changed_path in result.total_paths or result.reviewed_paths:
        for pat in cfg.exclude_paths:
            if _path_matches_pattern(changed_path, pat):
                return False, f"changed file {changed_path!r} matches exclude_paths {pat!r}"

    return True, "review eligible"


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def _check_ci_status(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    head_sha: str,
) -> tuple[bool, str, bool]:
    """Verify no external GitHub Check Runs or Commit Statuses are failing or pending.

    Returns ``(ok, reason, pending)``; ``pending`` means CI is still running, not failing.
    """
    check_runs, err = await _fetch_paginated(
        client,
        f"/repos/{owner}/{repo}/commits/{head_sha}/check-runs",
        params={"per_page": 100},
        items_key="check_runs",
    )
    if check_runs is None:
        return False, f"could not query check-runs ({err})", False
    # A failure anywhere wins over a still-running job, so it ends any CI wait at once.
    pending_reason = ""
    for run in check_runs:
        name = str(run.get("name") or "")
        if name == CHECK_RUN_NAME:
            continue
        status = str(run.get("status") or "")
        conclusion = str(run.get("conclusion") or "")
        if status != "completed":
            pending_reason = pending_reason or f"CI check {name!r} still {status or 'pending'}"
        elif conclusion not in _PASSING_CONCLUSIONS:
            return False, f"CI check {name!r} concluded with {conclusion!r}", False

    contexts, err = await _fetch_paginated(
        client,
        f"/repos/{owner}/{repo}/commits/{head_sha}/status",
        params={"per_page": 100},
        items_key="statuses",
    )
    if contexts is None:
        return False, f"could not query commit status ({err})", False
    for ctx in contexts:
        ctx_state = str(ctx.get("state") or "")
        if ctx_state == "pending":
            pending_reason = pending_reason or f"commit status {ctx.get('context')!r} is 'pending'"
        elif ctx_state != "success":
            return False, f"commit status {ctx.get('context')!r} is {ctx_state!r}", False

    if pending_reason:
        return False, pending_reason, True
    return True, "ci ok", False


async def _has_fix_rounds(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    number: int,
    bot_login: str,
    head_sha: str,
    base_sha: str,
) -> bool:
    """Return True when commits were pushed on top of the first commit the bot reviewed.

    A force-push that rewrote history drops that commit from the PR, and a commit the
    base branch already absorbed (stacked PRs) is no longer part of this PR, so both
    keep their commits. Lookup errors fall back to False (plain merge).
    """
    reviews, _err = await _fetch_paginated(
        client, f"/repos/{owner}/{repo}/pulls/{number}/reviews", params={"per_page": 100}
    )
    bot_norm = bot_login.removesuffix("[bot]").lower()
    first_reviewed = next(
        (
            str(rev.get("commit_id"))
            for rev in reviews or []
            if rev.get("commit_id")
            and str((rev.get("user") or {}).get("login") or "").removesuffix("[bot]").lower()
            == bot_norm
        ),
        "",
    )
    if not first_reviewed or first_reviewed == head_sha:
        return False
    if not base_sha:
        return False

    async def compare(base: str, head: str) -> str:
        """GitHub's status of head relative to base ("ahead", "behind", ...), or ""."""
        try:
            resp = await client.get(f"/repos/{owner}/{repo}/compare/{base}...{head}")
            return str(resp.json().get("status") or "") if resp.status_code < 300 else ""
        except (httpx.HTTPError, ValueError):
            return ""

    # Compare has no commit cap (the PR commits list stops at 250). Head "ahead" of the
    # reviewed commit means it is still in history; a force-push makes it "diverged".
    if await compare(first_reviewed, head_sha) != "ahead":
        return False
    # Reviewed commit "behind"/"identical" to base means base already contains it.
    return await compare(base_sha, first_reviewed) in ("ahead", "diverged")


async def _has_human_changes_requested(
    client: httpx.AsyncClient,
    owner: str,
    repo: str,
    number: int,
    bot_login: str,
) -> bool:
    """Return True if the latest decisive human review on the PR requested changes."""
    reviews, _err = await _fetch_paginated(
        client,
        f"/repos/{owner}/{repo}/pulls/{number}/reviews",
        params={"per_page": 100},
    )
    if reviews is None:
        return True  # fail closed
    latest_by_user: dict[str, str] = {}
    bot_norm = bot_login.removesuffix("[bot]").lower()
    for rev in reviews:
        user = rev.get("user") or {}
        login = str(user.get("login") or "").removesuffix("[bot]").lower()
        if not login or login == bot_norm:
            continue
        state = str(rev.get("state") or "").upper()
        # A dismissed review has its own state rewritten to DISMISSED: skip it so it
        # neither blocks nor masks an earlier still-active CHANGES_REQUESTED.
        if state in {"APPROVED", "CHANGES_REQUESTED"}:
            latest_by_user[login] = state
    return any(state == "CHANGES_REQUESTED" for state in latest_by_user.values())


async def maybe_auto_merge(
    *,
    cfg: AutoMergeConfig,
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    head_sha: str,
    result: ReviewResult,
    bot_name: str,
    platform: str = "github",
    reviewer_label: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
    still_current: Callable[[], bool] | None = None,
) -> AutoMergeOutcome:
    """Evaluate all safety guardrails and optionally approve + SHA-locked merge a GitHub PR."""
    repo_full = f"{owner}/{repo}"
    if platform != "github":
        return AutoMergeOutcome(
            eligible=False, reason=f"auto_merge only supports github (got {platform})"
        )

    ok, reason = check_review_eligibility(cfg, repo_full, result)
    if not ok:
        if cfg.enabled:
            logger.info("Auto-merge skipped for %s: %s", pr_url, reason)
        return AutoMergeOutcome(eligible=False, reason=reason)

    resolve_token = getattr(provider, "_resolve_token", None)
    if resolve_token is None:
        return AutoMergeOutcome(eligible=False, reason="provider does not expose GitHub token")
    token = await resolve_token()

    async with httpx.AsyncClient(
        base_url=_GITHUB_API_URL,
        headers=_github_headers(token),
        timeout=20.0,
        transport=transport,
    ) as client:
        pr_resp = await client.get(f"/repos/{owner}/{repo}/pulls/{number}")
        if pr_resp.status_code >= 400:
            msg = f"failed to fetch live PR state (HTTP {pr_resp.status_code})"
            logger.warning("Auto-merge skipped for %s: %s", pr_url, msg)
            return AutoMergeOutcome(eligible=False, reason=msg)
        pr = pr_resp.json()

        if pr.get("state") != "open":
            return AutoMergeOutcome(eligible=False, reason=f"PR state is {pr.get('state')!r}")
        if pr.get("draft"):
            return AutoMergeOutcome(eligible=False, reason="PR is a draft")
        if pr.get("merged"):
            return AutoMergeOutcome(eligible=False, reason="PR is already merged")
        if pr.get("mergeable") is False:
            return AutoMergeOutcome(eligible=False, reason="PR has merge conflicts")

        live_sha = str((pr.get("head") or {}).get("sha") or "")
        if not head_sha:
            return AutoMergeOutcome(eligible=False, reason="reviewed head SHA missing")
        expected_sha = head_sha
        if not live_sha or live_sha != head_sha:
            msg = f"head SHA moved ({head_sha[:8]} -> {live_sha[:8]})"
            logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
            return AutoMergeOutcome(eligible=False, reason=msg)

        head_repo = str(((pr.get("head") or {}).get("repo") or {}).get("full_name") or "")
        base_repo = str(((pr.get("base") or {}).get("repo") or {}).get("full_name") or repo_full)
        if not cfg.allow_forks and head_repo.lower() != base_repo.lower():
            msg = f"external fork PR ({head_repo or 'unknown'} -> {base_repo})"
            logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
            return AutoMergeOutcome(eligible=False, reason=msg)

        author = str((pr.get("user") or {}).get("login") or "")
        if cfg.allowed_authors:
            allowed = {a.strip().lower() for a in cfg.allowed_authors if a.strip()}
            if author.lower() not in allowed:
                msg = f"author {author!r} not in auto_merge.allowed_authors"
                logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=False, reason=msg)

        blocked = {lbl.strip().lower() for lbl in cfg.block_labels if lbl.strip()}
        for lbl in pr.get("labels") or []:
            lbl_name = str(lbl.get("name") or "")
            if lbl_name.lower() in blocked:
                msg = f"blocked by label {lbl_name!r}"
                logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=False, reason=msg)

        # Ensure no excluded file slipped into GitHub's live file list (all pages).
        files_list, files_err = await _fetch_paginated(
            client,
            f"/repos/{owner}/{repo}/pulls/{number}/files",
            params={"per_page": 100},
        )
        if files_list is None:
            return AutoMergeOutcome(
                eligible=False, reason=f"could not verify PR files ({files_err})"
            )
        for fentry in files_list:
            # Renames report the old path in previous_filename; moving a protected file out counts too.
            for fname in (fentry.get("filename"), fentry.get("previous_filename")):
                fname = str(fname or "")
                for pat in cfg.exclude_paths:
                    if not (fname and _path_matches_pattern(fname, pat)):
                        continue
                    msg = f"changed file {fname!r} matches exclude_paths {pat!r}"
                    logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
                    return AutoMergeOutcome(eligible=False, reason=msg)

        if await _has_human_changes_requested(client, owner, repo, number, bot_name):
            msg = "human reviewer requested changes"
            logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
            return AutoMergeOutcome(eligible=False, reason=msg)

        # Unresolved bot review threads from earlier commits block auto-merge.
        get_unresolved = getattr(provider, "get_unresolved_bot_threads", None)
        if callable(get_unresolved):
            try:
                pr_info_obj = PRInfo(
                    title=str(pr.get("title") or ""),
                    description="",
                    base_branch=str((pr.get("base") or {}).get("ref") or ""),
                    head_branch=str((pr.get("head") or {}).get("ref") or ""),
                    url=pr_url,
                    number=number,
                    owner=owner,
                    repo=repo,
                    head_sha=expected_sha,
                    author=author,
                )
                unresolved = await get_unresolved(pr_info_obj, bot_name)
                if unresolved:
                    msg = f"{len(unresolved)} unresolved bot review thread(s)"
                    logger.info("Auto-merge skipped for %s: %s", pr_url, msg)
                    return AutoMergeOutcome(eligible=False, reason=msg)
            except Exception as exc:
                logger.warning(
                    "Auto-merge could not check unresolved threads for %s: %s", pr_url, exc
                )
                return AutoMergeOutcome(
                    eligible=False, reason="could not verify unresolved threads"
                )

        if cfg.require_ci_success:
            ci_ok, ci_reason, ci_pending = await _check_ci_status(client, owner, repo, expected_sha)
            if not ci_ok:
                logger.info("Auto-merge skipped for %s: %s", pr_url, ci_reason)
                return AutoMergeOutcome(eligible=False, reason=ci_reason, ci_pending=ci_pending)

        score = (
            result.walkthrough.confidence_score.score
            if result.walkthrough and result.walkthrough.confidence_score
            else cfg.min_confidence
        )
        approved = False
        merged = False
        method = cfg.method
        if method == "auto":
            base_sha = str((pr.get("base") or {}).get("sha") or "")
            fix_rounds = await _has_fix_rounds(
                client, owner, repo, number, bot_name, expected_sha, base_sha
            )
            method = "squash" if fix_rounds else "merge"
        superseded = AutoMergeOutcome(eligible=False, reason="superseded by a newer evaluation")

        if cfg.approve:
            if still_current is not None and not still_current():
                return superseded
            model_label = (reviewer_label or result.reviewer_label or "").strip()
            template = cfg.approve_message
            if not model_label:
                template = re.sub(r"\(\{model\},\s*", "(", template)
                template = re.sub(r",\s*\{model\}\)", ")", template)
                template = re.sub(
                    r"\{model\},\s*|,\s*\{model\}|\(\{model\}\)|\{model\}", "", template
                )
            replacements = {
                "{model}": model_label,
                "{score}": str(score),
                "{method}": method,
                "{bot_name}": bot_name,
            }
            approve_body = re.sub(
                r"\{(?:model|score|method|bot_name)\}",
                lambda m: replacements[m.group(0)],
                template,
            )
            approve_resp = await client.post(
                f"/repos/{owner}/{repo}/pulls/{number}/reviews",
                json={
                    "commit_id": expected_sha,
                    "event": "APPROVE",
                    "body": approve_body,
                },
            )
            if approve_resp.status_code < 300:
                approved = True
                logger.info("Auto-approved %s at %s", pr_url, expected_sha[:8])
            else:
                msg = f"auto-approve failed (HTTP {approve_resp.status_code}): {approve_resp.text[:200]}"
                logger.warning("Auto-approve failed for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=True, approved=False, merged=False, reason=msg)

        if cfg.merge:
            if still_current is not None and not still_current():
                return AutoMergeOutcome(eligible=False, approved=approved, reason=superseded.reason)
            merge_body: dict[str, Any] = {"sha": expected_sha, "merge_method": method}
            if method == "squash":
                # One commit named after the PR, instead of GitHub's list of fix commits.
                merge_body["commit_title"] = f"{pr.get('title') or ''} (#{number})".strip()
                merge_body["commit_message"] = str(pr.get("body") or "")
            merge_resp = await client.put(
                f"/repos/{owner}/{repo}/pulls/{number}/merge", json=merge_body
            )
            if merge_resp.status_code < 300:
                merged = True
                logger.info(
                    "Auto-merged %s via %s at %s (confidence %d/5)",
                    pr_url,
                    method,
                    expected_sha[:8],
                    score,
                )
            elif merge_resp.status_code == 403:
                msg = (
                    "GitHub App lacks Contents: Read & write permission to merge "
                    "(HTTP 403). Update permissions in GitHub App settings and accept on installation."
                )
                logger.warning("Auto-merge rejected for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=True, approved=approved, merged=False, reason=msg)
            elif merge_resp.status_code in (405, 409):
                msg = (
                    f"GitHub refused merge (HTTP {merge_resp.status_code}): {merge_resp.text[:200]}"
                )
                logger.info("Auto-merge deferred for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=True, approved=approved, merged=False, reason=msg)
            else:
                msg = f"merge failed (HTTP {merge_resp.status_code}): {merge_resp.text[:200]}"
                logger.warning("Auto-merge failed for %s: %s", pr_url, msg)
                return AutoMergeOutcome(eligible=True, approved=approved, merged=False, reason=msg)

        return AutoMergeOutcome(eligible=True, approved=approved, merged=merged, reason="ok")
