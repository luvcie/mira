from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from mira.config import AutoMergeConfig, MiraConfig
from mira.core.auto_merge import AutoMergeOutcome
from mira.fork import ci_wait_store, reactions
from mira.models import ReviewResult, WalkthroughConfidenceScore, WalkthroughResult

KEY = "github:acme/app#7"
PENDING = AutoMergeOutcome(eligible=False, reason="CI still in_progress", ci_pending=True)


class _FakeDb:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {}

    def get_setting(self, key: str) -> str | None:
        return self.settings.get(key)

    def set_setting(self, key: str, value: str) -> None:
        self.settings[key] = value


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _FakeDb:
    fake = _FakeDb()
    monkeypatch.setattr(ci_wait_store, "_db", lambda: fake)
    monkeypatch.setattr(reactions, "CI_POLL_SECONDS", 3600)
    return fake


def _review(score: int = 5) -> ReviewResult:
    return ReviewResult(
        walkthrough=WalkthroughResult(
            confidence_score=WalkthroughConfidenceScore(score=score, label="", reason="")
        ),
        reviewer_label="6.3 Astra (high)",
    )


def _kwargs(**extra: Any) -> dict[str, Any]:
    return {
        "config": MiraConfig(auto_merge=AutoMergeConfig(enabled=True, ci_wait_minutes=5)),
        "provider": object(),
        "owner": "acme",
        "repo": "app",
        "number": 7,
        "pr_url": "https://github.com/acme/app/pull/7",
        "head_sha": "abc12345",
        "result": _review(),
        "bot_name": "mira-bot",
        "platform": "github",
        **extra,
    }


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_wait_is_saved_and_kept_when_shutdown_cancels_it(db: _FakeDb) -> None:
    with patch("mira.core.auto_merge.maybe_auto_merge", AsyncMock(return_value=PENDING)):
        await reactions.maybe_run_auto_merge(**_kwargs())
    entry = ci_wait_store.load()[KEY]
    assert entry["head_sha"] == "abc12345"
    assert entry["score"] == 5
    assert entry["reviewer_label"] == "6.3 Astra (high)"
    assert entry["wait_until"] > time.time()
    await _stop(reactions._ci_waits[KEY])
    assert KEY in ci_wait_store.load()


@pytest.mark.asyncio
async def test_finished_wait_is_removed(db: _FakeDb, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reactions, "CI_POLL_SECONDS", 0)
    merged = AutoMergeOutcome(eligible=True, approved=True, merged=True, reason="ok")
    with (
        patch("mira.core.auto_merge.maybe_auto_merge", AsyncMock(side_effect=[PENDING, merged])),
        patch("mira.fork.reactions.react_pr_merged", AsyncMock()),
    ):
        await reactions.maybe_run_auto_merge(**_kwargs())
        await reactions._ci_waits[KEY]
        await asyncio.sleep(0)
    assert ci_wait_store.load() == {}


@pytest.mark.asyncio
async def test_resume_restarts_live_waits_with_their_deadline(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    deadline = time.time() + 120
    entry = {
        "platform": "github",
        "owner": "acme",
        "repo": "app",
        "number": 7,
        "pr_url": "https://github.com/acme/app/pull/7",
        "head_sha": "abc12345",
        "bot_name": "mira-bot",
        "score": 5,
        "reviewer_label": "6.3 Astra (high)",
        "wait_until": deadline,
    }
    ci_wait_store._write({KEY: entry, "github:acme/old#1": {**entry, "wait_until": 1.0}})
    monkeypatch.setattr(ci_wait_store, "_installation_id", AsyncMock(return_value=42))
    calls: list[dict[str, Any]] = []

    async def fake_run(**kwargs: Any) -> None:
        calls.append(kwargs)

    app_auth = AsyncMock()
    with (
        patch("mira.fork.reactions.maybe_run_auto_merge", side_effect=fake_run),
        patch("mira.config.load_config", return_value=MiraConfig()),
    ):
        assert await ci_wait_store.resume_pending_waits(app_auth) == 1
    (call,) = calls
    assert call["head_sha"] == "abc12345"
    assert call["wait_until"] == deadline
    assert call["result"].walkthrough.confidence_score.score == 5
    assert call["result"].reviewer_label == "6.3 Astra (high)"
    # The expired entry is dropped; the live one stays until its own wait replaces it.
    assert list(ci_wait_store.load()) == [KEY]


@pytest.mark.asyncio
async def test_resume_keeps_entries_when_github_is_not_configured(db: _FakeDb) -> None:
    ci_wait_store._write({KEY: {"platform": "github", "wait_until": time.time() + 60}})
    assert await ci_wait_store.resume_pending_waits(None) == 0
    assert KEY in ci_wait_store.load()


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", ["running", "replaced"])
async def test_resume_skips_a_pr_a_newer_review_already_took(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch, newer: str
) -> None:
    entry = {
        "platform": "github",
        "owner": "acme",
        "repo": "app",
        "number": 7,
        "pr_url": "https://github.com/acme/app/pull/7",
        "head_sha": "abc12345",
        "bot_name": "mira-bot",
        "score": 5,
        "reviewer_label": "",
        "wait_until": time.time() + 120,
    }
    ci_wait_store._write({KEY: entry})

    async def lookup(*_args: Any) -> int:
        # A webhook review lands while the resume waits on GitHub.
        if newer == "running":
            monkeypatch.setitem(reactions._ci_generation, KEY, object())
        else:
            ci_wait_store.save(KEY, {**entry, "head_sha": "newer000"})
        return 42

    monkeypatch.setattr(ci_wait_store, "_installation_id", lookup)
    run = AsyncMock()
    with (
        patch("mira.fork.reactions.maybe_run_auto_merge", run),
        patch("mira.config.load_config", return_value=MiraConfig()),
    ):
        assert await ci_wait_store.resume_pending_waits(AsyncMock()) == 0
    run.assert_not_called()


@pytest.mark.asyncio
async def test_expired_deadline_does_not_start_a_wait(db: _FakeDb) -> None:
    with patch("mira.core.auto_merge.maybe_auto_merge", AsyncMock(return_value=PENDING)):
        await reactions.maybe_run_auto_merge(**_kwargs(wait_until=time.time() - 1))
    assert KEY not in reactions._ci_waits
    assert ci_wait_store.load() == {}


@pytest.mark.asyncio
async def test_expired_cleanup_keeps_a_wait_a_newer_review_saved(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = {
        "platform": "github",
        "owner": "acme",
        "repo": "app",
        "pr_url": "https://github.com/acme/app/pull/1",
        "head_sha": "abc12345",
        "bot_name": "mira-bot",
        "score": 5,
        "reviewer_label": "",
    }
    live = {**base, "number": 1, "wait_until": time.time() + 120}
    expired = {**base, "number": 2, "wait_until": 1.0}
    fresh = {**expired, "head_sha": "newer000", "wait_until": time.time() + 300}
    ci_wait_store._write({"github:acme/app#1": live, "github:acme/app#2": expired})

    async def lookup(*_args: Any) -> int:
        # While GitHub answers for PR 1, a review of PR 2 saves a fresh wait.
        ci_wait_store.save("github:acme/app#2", fresh)
        return 42

    monkeypatch.setattr(ci_wait_store, "_installation_id", lookup)
    with (
        patch("mira.fork.reactions.maybe_run_auto_merge", AsyncMock()),
        patch("mira.config.load_config", return_value=MiraConfig()),
    ):
        await ci_wait_store.resume_pending_waits(AsyncMock())
    assert ci_wait_store.load()["github:acme/app#2"] == fresh


@pytest.mark.asyncio
async def test_rename_moves_a_running_wait_to_the_new_name(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch("mira.core.auto_merge.maybe_auto_merge", AsyncMock(return_value=PENDING)):
        await reactions.maybe_run_auto_merge(**_kwargs())
    old_wait = reactions._ci_waits[KEY]
    deadline = ci_wait_store.load()[KEY]["wait_until"]
    other = {**ci_wait_store.load()[KEY], "repo": "other"}
    ci_wait_store.save("github:acme/other#7", other)
    resume = AsyncMock(return_value=1)
    monkeypatch.setattr(ci_wait_store, "resume_pending_waits", resume)

    assert ci_wait_store.follow_rename(object(), "acme", "app", "app2") == 1
    for _ in range(3):  # let the cancelled wait run its done callback
        await asyncio.sleep(0)

    assert old_wait.cancelled()
    saved = ci_wait_store.load()
    assert KEY not in saved and saved["github:acme/other#7"] == other
    moved = saved["github:acme/app2#7"]
    assert moved["repo"] == "app2"
    assert moved["pr_url"] == "https://github.com/acme/app2/pull/7"
    assert moved["wait_until"] == deadline
    resume.assert_awaited_once()


@pytest.mark.asyncio
async def test_rename_keeps_everything_when_the_save_fails(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    with patch("mira.core.auto_merge.maybe_auto_merge", AsyncMock(return_value=PENDING)):
        await reactions.maybe_run_auto_merge(**_kwargs())
    wait = reactions._ci_waits[KEY]

    def broken(entries: dict) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ci_wait_store, "_write", broken)
    assert ci_wait_store.follow_rename(object(), "acme", "app", "app2") == 0
    assert not wait.cancelled() and KEY in ci_wait_store.load()
    await _stop(wait)


@pytest.mark.asyncio
async def test_rename_skips_bad_entries_and_keeps_a_newer_wait(
    db: _FakeDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    def wait(number: int, url: str, **extra: Any) -> dict[str, Any]:
        base = {"platform": "github", "owner": "Acme", "repo": "App", "head_sha": "abc"}
        return {
            **base,
            "number": number,
            "pr_url": url,
            "bot_name": "b",
            "score": 5,
            "wait_until": time.time() + 60,
            **extra,
        }

    good = wait(7, "https://github.com/Acme/App/pull/7")
    newer = wait(7, "https://github.com/acme/app2/pull/7", head_sha="new")
    ci_wait_store._write(
        {
            "github:Acme/App#7": good,
            "github:acme/app#8": "garbage",
            "github:Acme/App2#7": newer,
            "github:acme/app#9": wait(9, "https://github.com/Acme/App/pull/9"),
            # Unusable for a resume (bad number), so it does not count as newer.
            "github:ACME/app2#9": {**wait(9, "https://github.com/acme/app2/pull/9"), "number": "x"},
            "github:acme/app2#10": {
                **wait(10, "https://github.com/acme/app2/pull/10"),
                "score": 1e309,
            },
            "github:acme/app#10": wait(10, "https://github.com/Acme/App/pull/10"),
            "github:acme/app2#11": {**wait(11, "x"), "platform": "gitlab"},
            "github:acme/app#11": wait(11, "https://github.com/Acme/App/pull/11"),
        }
    )
    monkeypatch.setattr(ci_wait_store, "resume_pending_waits", AsyncMock(return_value=0))

    assert ci_wait_store.follow_rename(object(), "acme", "app", "app2") == 4

    saved = ci_wait_store.load()
    assert saved["github:acme/app#8"] == "garbage"
    assert saved["github:Acme/App2#7"] == newer and "github:acme/app2#7" not in saved
    assert saved["github:acme/app2#9"]["pr_url"] == "https://github.com/acme/app2/pull/9"
    assert saved["github:acme/app2#9"]["owner"] == "acme"
    assert "github:ACME/app2#9" not in saved
    assert saved["github:acme/app2#10"]["score"] == 5  # overflowing entry replaced
    assert saved["github:acme/app2#11"]["platform"] == "github"
    assert "github:Acme/App#7" not in saved
