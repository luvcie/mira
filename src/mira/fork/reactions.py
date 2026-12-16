"""PR main-post reactions and the post-review auto-merge hook (fork feature).

Kept out of upstream modules so syncing with miracodeai/mira stays conflict-light.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


def review_outcome_reaction(result: Any) -> str | None:
    """Choose the PR main-post emoji reaction for a finished review.

    Returns ``"heart"`` for a clean 5/5 review, ``"+1"`` for a positive but
    imperfect review (4/5, or only suggestions/nitpicks when walkthrough is off),
    and ``None`` for negative or incomplete reviews (<=3/5, blockers, or failed
    chunks).
    """
    from mira.models import Severity

    if getattr(result, "failed_chunks", None) or getattr(result, "security_failures", None):
        return None

    comments = getattr(result, "comments", None) or []
    has_blocker = any(getattr(c, "severity", None) == Severity.BLOCKER for c in comments)
    has_warning = any(getattr(c, "severity", None) == Severity.WARNING for c in comments)
    if has_blocker:
        return None

    wt = getattr(result, "walkthrough", None)
    cs = getattr(wt, "confidence_score", None) if wt is not None else None
    score = getattr(cs, "score", None) if cs is not None else None
    if isinstance(score, int) and not isinstance(score, bool):
        if score >= 5 and not has_warning:
            return "heart"
        if score == 4:
            return "+1"
        return None

    if has_warning:
        return None
    return "heart" if not comments else "+1"


def pr_reaction_ref(
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    *,
    pr_title: str = "",
    head_sha: str = "",
    head_branch: str = "",
) -> Any:
    from mira.models import PRInfo

    return PRInfo(
        title=pr_title,
        description="",
        base_branch="",
        head_branch=head_branch,
        url=pr_url,
        number=number,
        owner=owner,
        repo=repo,
        head_sha=head_sha,
    )


async def _safe_add_reaction(provider: Any, pr_ref: Any, reaction: str) -> None:
    fn = getattr(provider, "add_pr_reaction", None)
    if not callable(fn):
        return
    try:
        res = fn(pr_ref, reaction)
        if inspect.isawaitable(res):
            await res
    except Exception as exc:
        logger.debug("Failed to add %r reaction on %s: %s", reaction, pr_ref.url, exc)


async def _safe_remove_reaction(
    provider: Any, pr_ref: Any, reaction: str, *, bot_name: str
) -> None:
    fn = getattr(provider, "remove_pr_reaction", None)
    if not callable(fn):
        return
    try:
        res = fn(pr_ref, reaction, bot_login=bot_name)
        if inspect.isawaitable(res):
            await res
    except Exception as exc:
        logger.debug("Failed to remove %r reaction on %s: %s", reaction, pr_ref.url, exc)


async def react_review_started(provider: Any, pr_ref: Any, *, bot_name: str, enabled: bool) -> None:
    if not enabled:
        return
    await asyncio.gather(
        _safe_add_reaction(provider, pr_ref, "eyes"),
        _safe_remove_reaction(provider, pr_ref, "+1", bot_name=bot_name),
        _safe_remove_reaction(provider, pr_ref, "heart", bot_name=bot_name),
        return_exceptions=True,
    )


async def react_review_finished(
    provider: Any, pr_ref: Any, result: Any, *, bot_name: str, enabled: bool
) -> None:
    if not enabled:
        return
    outcome = review_outcome_reaction(result)
    tasks = [_safe_remove_reaction(provider, pr_ref, "eyes", bot_name=bot_name)]
    if outcome == "heart":
        tasks.append(_safe_add_reaction(provider, pr_ref, "heart"))
        tasks.append(_safe_remove_reaction(provider, pr_ref, "+1", bot_name=bot_name))
    elif outcome == "+1":
        tasks.append(_safe_add_reaction(provider, pr_ref, "+1"))
        tasks.append(_safe_remove_reaction(provider, pr_ref, "heart", bot_name=bot_name))
    else:
        tasks.append(_safe_remove_reaction(provider, pr_ref, "+1", bot_name=bot_name))
        tasks.append(_safe_remove_reaction(provider, pr_ref, "heart", bot_name=bot_name))
    await asyncio.gather(*tasks, return_exceptions=True)


async def react_review_failed(provider: Any, pr_ref: Any, *, bot_name: str, enabled: bool) -> None:
    if not enabled:
        return
    await _safe_remove_reaction(provider, pr_ref, "eyes", bot_name=bot_name)


async def react_pr_merged(provider: Any, pr_ref: Any, *, enabled: bool) -> None:
    if not enabled:
        return
    await _safe_add_reaction(provider, pr_ref, "rocket")


# Seconds between auto-merge re-checks while CI is still running.
CI_POLL_SECONDS = 30.0
# One background CI wait per PR, keyed by "platform:owner/repo#number"; a newer one
# replaces it. Waits are also saved (fork/ci_wait_store.py) and resumed after a restart.
_ci_waits: dict[str, asyncio.Task[None]] = {}
# Token of the newest evaluation per PR; only it may approve, merge, or start/keep a wait.
# Entries are removed once that evaluation ends without leaving a wait behind.
_ci_generation: dict[str, object] = {}


async def maybe_run_auto_merge(
    *,
    config: Any,
    provider: Any,
    owner: str,
    repo: str,
    number: int,
    pr_url: str,
    head_sha: str,
    result: Any,
    bot_name: str,
    platform: str,
    wait_until: float | None = None,
) -> None:
    """Evaluate deployment-only safe auto-approve/auto-merge after a completed review.

    If CI is the only blocker and still running, re-check in the background until it
    finishes (up to ``auto_merge.ci_wait_minutes``) so a 5/5 review does not miss the merge.
    ``wait_until`` (epoch seconds) keeps the original deadline when a saved wait resumes.
    """
    from mira.fork import ci_wait_store

    # The newest evaluation owns the PR: drop any wait still holding an older review result.
    key = f"{platform}:{owner}/{repo}#{number}"
    token = object()
    _ci_generation[key] = token
    previous = _ci_waits.pop(key, None)
    if previous is not None and not previous.done():
        previous.cancel()
    ci_wait_store.drop(key)

    def is_current() -> bool:
        return _ci_generation.get(key) is token

    def release() -> None:
        if is_current():
            del _ci_generation[key]

    if config.auto_merge.enabled is not True or platform != "github":
        release()
        return

    async def attempt() -> Any:
        from mira.core.auto_merge import maybe_auto_merge

        outcome = await maybe_auto_merge(
            cfg=config.auto_merge,
            provider=provider,
            owner=owner,
            repo=repo,
            number=number,
            pr_url=pr_url,
            head_sha=head_sha,
            result=result,
            bot_name=bot_name,
            platform=platform,
            reviewer_label=result.reviewer_label,
            still_current=is_current,
        )
        if outcome.merged:
            pr_ref = pr_reaction_ref(owner, repo, number, pr_url, head_sha=head_sha)
            await react_pr_merged(provider, pr_ref, enabled=config.review.pr_reactions is True)
        return outcome

    if wait_until is None:
        wait_until = time.time() + config.auto_merge.ci_wait_minutes * 60

    async def wait_for_ci() -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (wait_until - time.time())
        try:
            while (remaining := deadline - loop.time()) > 0:
                # The last sleep ends at the deadline, so the final check runs right then.
                await asyncio.sleep(min(CI_POLL_SECONDS, remaining))
                if not is_current() or not (await attempt()).ci_pending:
                    return
            logger.info("Auto-merge gave up waiting for CI on %s", pr_url)
        except Exception as exc:
            logger.warning("Auto-merge CI wait failed for %s: %s", pr_url, exc)

    try:
        outcome = await attempt()
    except asyncio.CancelledError:
        release()
        raise
    except Exception as exc:
        logger.warning("Auto-merge evaluation failed for %s: %s", pr_url, exc)
        release()
        return
    # A newer evaluation that started while this one awaited owns the PR now.
    if (
        outcome.ci_pending
        and config.auto_merge.ci_wait_minutes > 0
        and wait_until > time.time()
        and is_current()
    ):
        logger.info("Auto-merge waiting for CI on %s", pr_url)
        task = asyncio.create_task(wait_for_ci())
        _ci_waits[key] = task
        confidence = result.walkthrough.confidence_score if result.walkthrough else None
        ci_wait_store.save(
            key,
            {
                "platform": platform,
                "owner": owner,
                "repo": repo,
                "number": number,
                "pr_url": pr_url,
                "head_sha": head_sha,
                "bot_name": bot_name,
                "score": confidence.score if confidence else config.auto_merge.min_confidence,
                "reviewer_label": result.reviewer_label,
                "wait_until": wait_until,
            },
        )

        def _forget(done: asyncio.Task[None]) -> None:
            if _ci_waits.get(key) is done:
                del _ci_waits[key]
            # A shutdown cancels the wait but keeps it saved for the next start; a newer
            # evaluation already took over the saved entry.
            if not done.cancelled() and is_current():
                ci_wait_store.drop(key)
            release()

        task.add_done_callback(_forget)
    else:
        release()


class ReviewReactions:
    """Reaction lifecycle for one review: started, then finished or failed."""

    def __init__(self, provider: Any, pr_ref: Any, config: Any, bot_name: str) -> None:
        self.provider = provider
        self.pr_ref = pr_ref
        self.bot_name = bot_name
        self.enabled = config.review.pr_reactions is True

    async def started(self) -> None:
        await react_review_started(
            self.provider, self.pr_ref, bot_name=self.bot_name, enabled=self.enabled
        )

    async def finished(self, result: Any) -> None:
        await react_review_finished(
            self.provider, self.pr_ref, result, bot_name=self.bot_name, enabled=self.enabled
        )

    async def failed(self) -> None:
        await react_review_failed(
            self.provider, self.pr_ref, bot_name=self.bot_name, enabled=self.enabled
        )
