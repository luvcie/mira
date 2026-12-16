"""Per-repo auto-merge method, set from the dashboard.

``keep_commits_for`` lists GitHub logins whose commits must stay in history one by
one (e.g. a school project graded on each member's commit count). A PR containing
any of their commits is merged with a merge commit instead of being squashed.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)

_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")


class MergePolicy(BaseModel):
    # "inherit" uses auto_merge.method from mira.yaml.
    method: Literal["inherit", "merge", "squash", "rebase", "auto"] = "inherit"
    keep_commits_for: list[str] = Field(default_factory=list)

    @field_validator("keep_commits_for")
    @classmethod
    def _clean_logins(cls, logins: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in logins:
            login = raw.strip().removeprefix("@")
            if not login:
                continue
            if not _LOGIN.fullmatch(login):
                raise ValueError(f"{raw!r} is not a GitHub username")
            if login.lower() not in {c.lower() for c in cleaned}:
                cleaned.append(login)
        return cleaned


def _key(owner: str, repo: str) -> str:
    return f"fork.merge_policy:{owner.lower()}/{repo.lower()}"


def load_policy(owner: str, repo: str) -> MergePolicy:
    from mira.dashboard.api import _app_db

    if _app_db is None:
        return MergePolicy()
    try:
        raw = _app_db.get_setting(_key(owner, repo))
        return MergePolicy.model_validate(json.loads(raw)) if raw else MergePolicy()
    except Exception as exc:
        logger.warning("Ignoring unreadable merge policy for %s/%s: %s", owner, repo, exc)
        return MergePolicy()


def save_policy(owner: str, repo: str, policy: MergePolicy) -> None:
    from mira.dashboard.api import _app_db

    if _app_db is None:
        raise RuntimeError("dashboard database is not available")
    _app_db.set_setting(_key(owner, repo), policy.model_dump_json())


def move_policy(owner: str, old: str, new: str) -> None:
    """Carry a renamed repo's policy to its new name; one set under the new name wins."""
    from mira.dashboard.api import _app_db

    if _app_db is None:
        return
    try:
        raw = _app_db.get_setting(_key(owner, old))
        if raw is None or _key(owner, old) == _key(owner, new):
            return
        if _app_db.get_setting(_key(owner, new)) is None:
            _app_db.set_setting(_key(owner, new), raw)
        _app_db.delete_setting(_key(owner, old))
    except Exception as exc:
        logger.warning("Could not move merge policy %s/%s -> %s: %s", owner, old, new, exc)
