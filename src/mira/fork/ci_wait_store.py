"""Keep auto-merge CI waits across restarts.

A wait only starts once every review-based check passed and CI was the last blocker,
so resuming needs just the PR, the reviewed head, the score and the model label. The
live checks (head SHA, CI, threads, labels, files) all run again on GitHub.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from functools import partial
from typing import Any

import httpx

logger = logging.getLogger(__name__)

SETTING_KEY = "fork.pending_ci_waits"


def _db() -> Any:
    from mira.dashboard.api import _app_db

    return _app_db


def load() -> dict[str, dict[str, Any]]:
    db = _db()
    if db is None:
        return {}
    try:
        data = json.loads(db.get_setting(SETTING_KEY) or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(entries: dict[str, dict[str, Any]]) -> None:
    db = _db()
    if db is not None:
        db.set_setting(SETTING_KEY, json.dumps(entries))


def save(key: str, entry: dict[str, Any]) -> None:
    try:
        entries = load()
        entries[key] = entry
        _write(entries)
    except Exception as exc:
        logger.warning("Could not save CI wait for %s: %s", key, exc)


def drop(key: str) -> None:
    try:
        entries = load()
        if entries.pop(key, None) is not None:
            _write(entries)
    except Exception as exc:
        logger.warning("Could not remove CI wait for %s: %s", key, exc)


_resumes: set[asyncio.Task[int]] = set()


# Everything resume_pending_waits reads from a saved wait.
_FIELDS = (
    "platform",
    "owner",
    "repo",
    "number",
    "pr_url",
    "head_sha",
    "bot_name",
    "score",
    "wait_until",
)


def _readable(entry: object, platform: str) -> bool:
    """Whether a resume could read this wait: every field there, and in the right shape."""
    if not isinstance(entry, dict) or not all(f in entry for f in _FIELDS):
        return False
    if entry["platform"] != platform:
        return False  # resume_pending_waits drops other platforms
    try:
        int(entry["number"]), int(entry["score"]), float(entry["wait_until"])
    except Exception:  # TypeError, ValueError, OverflowError: a resume would fail too
        return False
    text = ("platform", "owner", "repo", "pr_url", "head_sha", "bot_name")
    return all(isinstance(entry[f], str) and entry[f] for f in text)


def follow_rename(app_auth: Any, owner: str, old: str, new: str, platform: str = "github") -> int:
    """Move a renamed repo's CI waits to the new name and restart them there.

    A running wait still calls GitHub with the old name, which only answers some of
    those calls with a redirect, so it is cancelled and resumed from its saved entry.
    """
    from mira.fork import reactions

    prefix = f"{platform}:{owner}/{old}#".lower()
    old_url = re.compile(rf"/{re.escape(owner)}/{re.escape(old)}/", re.IGNORECASE)
    entries = load()
    moved: list[str] = []
    for key, entry in list(entries.items()):
        if not key.lower().startswith(prefix):
            continue
        if not _readable(entry, platform):
            logger.warning("Leaving unreadable CI wait %s in place", key)
            continue
        del entries[key]
        moved.append(key)
        new_key = f"{platform}:{owner}/{new}#{entry['number']}"
        clashes = [k for k in entries if k.lower() == new_key.lower()]
        # A wait the PR already started under the new name is newer and wins; an
        # unreadable entry there does not, and is replaced.
        if any(_readable(entries[k], platform) for k in clashes):
            continue
        for k in clashes:
            del entries[k]
        entries[new_key] = {
            **entry,
            "owner": owner,
            "repo": new,
            "pr_url": old_url.sub(f"/{owner}/{new}/", str(entry["pr_url"]), count=1),
        }
    if not moved:
        return 0
    try:
        _write(entries)  # one write: every wait moves, or none does
    except Exception as exc:
        logger.warning("Could not move CI waits for %s/%s -> %s: %s", owner, old, new, exc)
        return 0
    for key in moved:
        # Clearing the generation first keeps the cancelled wait from dropping the entry.
        reactions._ci_generation.pop(key, None)
        task = reactions._ci_waits.pop(key, None)
        if task is not None:
            task.cancel()
    if app_auth is not None:
        task = asyncio.get_running_loop().create_task(resume_pending_waits(app_auth))
        _resumes.add(task)
        task.add_done_callback(_resumes.discard)
    return len(moved)


async def _installation_id(app_auth: Any, owner: str, repo: str) -> int:
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(
            f"https://api.github.com/repos/{owner}/{repo}/installation",
            headers={
                "Authorization": f"Bearer {app_auth._generate_jwt()}",
                "Accept": "application/vnd.github+json",
            },
        )
        resp.raise_for_status()
        return int(resp.json()["id"])


async def resume_pending_waits(app_auth: Any) -> int:
    """Restart the CI waits a previous process saved; expired ones are dropped."""
    from mira.config import load_config
    from mira.fork import reactions
    from mira.models import ReviewResult, WalkthroughConfidenceScore, WalkthroughResult
    from mira.providers import create_provider

    entries = load()
    if not entries or app_auth is None:
        return 0
    config = load_config()
    resumed = 0

    def superseded(key: str, entry: dict[str, Any]) -> bool:
        # Webhooks are live already: a review that ran since boot owns the PR now.
        return key in reactions._ci_generation or load().get(key) != entry

    for key, entry in entries.items():
        try:
            if entry.get("platform") != "github" or float(entry["wait_until"]) <= time.time():
                if not superseded(key, entry):
                    drop(key)
                continue
            owner, repo = str(entry["owner"]), str(entry["repo"])
            installation_id = await _installation_id(app_auth, owner, repo)
            provider = create_provider(
                "github", partial(app_auth.get_installation_token, installation_id)
            )
            score = WalkthroughConfidenceScore(score=int(entry["score"]), label="", reason="")
            result = ReviewResult(
                walkthrough=WalkthroughResult(confidence_score=score),
                reviewer_label=str(entry.get("reviewer_label") or ""),
            )
            if superseded(key, entry):
                continue
            logger.info("Resuming auto-merge CI wait for %s", entry["pr_url"])
            await reactions.maybe_run_auto_merge(
                config=config,
                provider=provider,
                owner=owner,
                repo=repo,
                number=int(entry["number"]),
                pr_url=str(entry["pr_url"]),
                head_sha=str(entry["head_sha"]),
                result=result,
                bot_name=str(entry["bot_name"]),
                platform="github",
                wait_until=float(entry["wait_until"]),
            )
            resumed += 1
        except Exception as exc:
            logger.warning("Could not resume CI wait for %s: %s", key, exc)
    return resumed
