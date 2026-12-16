"""repository.renamed moves a repo's registry row, history, and index to the new name."""

from __future__ import annotations

from pathlib import Path

import pytest

from mira.dashboard.db import AppDatabase
from mira.index.pg_store import PgIndexStore, rename_repo_pg
from mira.index.relationships import RelationshipStore
from mira.index.store import FileSummary, IndexingSuperseded, IndexStore
from mira.platforms.github import webhook


async def test_repo_renamed_moves_all_repo_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="admin")
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)

    db.register_repo("o", "old")
    db.upsert_pull_request("o", "old", 1, author="alice")
    store = IndexStore.open("o", "old")
    rule_id = store.create_learned_rule("rule", "bug", status="pending").id
    store.close()

    payload = {
        "action": "renamed",
        "repository": {"name": "new", "owner": {"login": "o"}},
        "changes": {"repository": {"name": {"from": "old"}}},
    }
    await webhook.handle_repo_renamed(payload, None, "mira")  # type: ignore[arg-type]

    assert db.get_repo("o", "new") is not None
    assert db.get_repo("o", "old") is None
    assert db._sqlite_conn.execute("SELECT repo FROM pull_requests").fetchall() == [("new",)]
    assert not (tmp_path / "o" / "old.db").exists()
    store = IndexStore.open("o", "new")
    rule = store.get_learned_rule(rule_id)
    store.close()
    assert rule is not None and rule.status == "pending"


async def test_repo_renamed_after_sync_drops_stale_registry_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="admin")
    db.register_repo("o", "old")
    db.set_repo_status("o", "old", "ready", files_indexed=12)
    db.register_repo("o", "new")  # a repo sync already picked up the new name

    db.rename_repo("o", "old", "new")

    assert [r.repo for r in db.get_repo_any_platform("o", "new")] == ["new"]
    assert db.get_repo("o", "old") is None
    renamed = db.get_repo("o", "new")
    assert renamed is not None and renamed.status == "ready" and renamed.files_indexed == 12


def test_pg_rename_moves_rows_and_fences_a_running_index(postgres_url: str) -> None:
    old = PgIndexStore("o", "old", postgres_url)
    run = old.claim_index_run()  # an indexing run still in flight under the old name
    rule_id = old.create_learned_rule("rule", "bug", status="pending").id

    rename_repo_pg(postgres_url, "o", "old", "new")

    new = PgIndexStore("o", "new", postgres_url)
    assert new.get_learned_rule(rule_id) is not None
    with pytest.raises(IndexingSuperseded), old.index_write(run):
        pass
    assert new.claim_index_run().needs_reconciliation  # the unfinished run needs recovery


_RENAMED = {
    "action": "renamed",
    "repository": {"name": "new", "owner": {"login": "o"}},
    "changes": {"repository": {"name": {"from": "old"}}},
}


def _sqlite_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppDatabase:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="admin")
    monkeypatch.setattr(webhook, "_get_app_db", lambda: db)
    db.register_repo("o", "old")
    store = IndexStore.open("o", "old")
    store.upsert_summary(FileSummary(path="a.py", language="python", summary="old"))
    store.close()
    return db


async def test_leftover_empty_index_under_new_name_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _sqlite_setup(tmp_path, monkeypatch)
    IndexStore.open("o", "new").close()  # created, then interrupted before indexing

    await webhook.handle_repo_renamed(_RENAMED, None, "mira")  # type: ignore[arg-type]

    assert db.get_repo("o", "new") is not None
    store = IndexStore.open("o", "new")
    assert store.all_paths() == {"a.py"}
    store.close()


async def test_populated_index_under_new_name_moves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _sqlite_setup(tmp_path, monkeypatch)
    store = IndexStore.open("o", "new")
    store.upsert_summary(FileSummary(path="b.py", language="python", summary="new"))
    store.close()

    await webhook.handle_repo_renamed(_RENAMED, None, "mira")  # type: ignore[arg-type]

    assert db.get_repo("o", "old") is not None and db.get_repo("o", "new") is None
    assert (tmp_path / "o" / "old.db").exists()


async def test_failed_registry_rename_moves_the_index_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _sqlite_setup(tmp_path, monkeypatch)

    def conflict(*args: object) -> None:
        raise RuntimeError("rows already exist under the new name")

    monkeypatch.setattr(db, "rename_repo", conflict)

    await webhook.handle_repo_renamed(_RENAMED, None, "mira")  # type: ignore[arg-type]

    assert (tmp_path / "o" / "old.db").exists()
    assert not (tmp_path / "o" / "new.db").exists()


async def test_duplicate_override_under_new_name_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sqlite_setup(tmp_path, monkeypatch)
    rel = RelationshipStore(index_dir=str(tmp_path))
    rel.set_override("o/old", "x/y", "denied")
    rel.set_override("o/new", "x/y", "confirmed")
    rel.close()

    await webhook.handle_repo_renamed(_RENAMED, None, "mira")  # type: ignore[arg-type]

    rel = RelationshipStore(index_dir=str(tmp_path))
    overrides = [(o.source_repo, o.target_repo, o.status) for o in rel.list_overrides()]
    rel.close()
    assert overrides == [("o/new", "x/y", "confirmed")]


def test_pg_app_database_rename_moves_registry_and_history(postgres_url: str) -> None:
    db = AppDatabase(url=postgres_url, admin_password="admin")
    db.register_repo("o", "old")
    db.upsert_pull_request("o", "old", 1, author="alice")

    db.rename_repo("o", "old", "new")

    assert db.get_repo("o", "new") is not None and db.get_repo("o", "old") is None
    with db._pg_cursor() as cur:
        cur.execute("SELECT repo FROM pull_requests")
        assert cur.fetchall() == [("new",)]


async def test_repo_renamed_moves_the_merge_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mira.dashboard import api
    from mira.fork.merge_policy import MergePolicy, load_policy, save_policy

    db = _sqlite_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(api, "_app_db", db)
    save_policy("o", "old", MergePolicy(keep_commits_for=["alice"]))

    await webhook.handle_repo_renamed(_RENAMED, None, "mira")  # type: ignore[arg-type]

    assert load_policy("o", "new").keep_commits_for == ["alice"]
    assert db.get_setting("fork.merge_policy:o/old") is None


def _sync_client(db: AppDatabase, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient

    from mira.dashboard import api
    from mira.dashboard.auth import SESSION_COOKIE
    from mira.platforms.server import create_app

    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setenv("MIRA_GITHUB_APP_ID", "1")
    monkeypatch.setenv("MIRA_GITHUB_PRIVATE_KEY", "synthetic")
    auth = AsyncMock()
    auth.get_bot_identity.return_value = "mira"
    client = TestClient(create_app(auth, "secret", "mira"))
    client.cookies.set(SESSION_COOKIE, db.create_session(1))
    return client


@pytest.mark.parametrize(("github_name", "kept"), [("o/new", True), ("someone/new", False)])
def test_sync_moves_a_repo_renamed_while_the_webhook_was_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, github_name: str, kept: bool
) -> None:
    from unittest.mock import AsyncMock, patch

    db = _sqlite_setup(tmp_path, monkeypatch)
    db.register_repo("o", "old", installation_id=7)
    db.set_repo_status("o", "old", "ready", files_indexed=3)
    client = _sync_client(db, monkeypatch)
    auth = AsyncMock()
    auth.list_installations.return_value = [{"id": 7}]
    auth.list_installation_repos.return_value = [{"full_name": "o/new"}]
    renamed_to = AsyncMock(return_value="new" if kept else None)

    with (
        patch("mira.platforms.github.auth.GitHubAppAuth", return_value=auth),
        patch("mira.platforms.github.webhook._count_files_for_repos", new=AsyncMock()),
        patch("mira.fork.repo_rename.renamed_to", new=renamed_to),
    ):
        body = client.post("/api/repos/sync").json()

    renamed_to.assert_awaited_once_with(auth, 7, "o", "old")
    assert body["renamed"] == int(kept)
    assert db.get_repo("o", "old") is None
    repo = db.get_repo("o", "new")
    assert repo is not None and repo.status == ("ready" if kept else "pending")
    assert (tmp_path / "o" / "new.db").exists() is kept
