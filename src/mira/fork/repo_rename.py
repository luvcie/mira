"""Catch repo renames whose webhook never arrived (fork feature).

GitHub keeps answering on a renamed repo's old name and points to the new one, so a
repo sync can tell a rename apart from a removal and keep the repo's data.
"""

from __future__ import annotations

from typing import Any

import httpx


class LookupInconclusive(Exception):
    """GitHub gave no clear answer; keep the repo and ask again on the next sync."""


async def renamed_to(auth: Any, installation_id: int, owner: str, repo: str) -> str | None:
    """Return the repo's new name if GitHub reports it renamed within the same owner.

    ``None`` means GitHub answered and it is not a rename (gone, or moved to another
    owner). Anything less certain raises ``LookupInconclusive``.
    """
    try:
        token = await auth.get_installation_token(installation_id)
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
            )
    except Exception as exc:
        raise LookupInconclusive(str(exc)) from exc
    if resp.status_code in (404, 410):
        return None
    if resp.status_code != 200:
        raise LookupInconclusive(f"HTTP {resp.status_code}")
    try:
        full_name = resp.json()["full_name"]
    except Exception as exc:
        raise LookupInconclusive("unreadable response") from exc
    parts = full_name.split("/") if isinstance(full_name, str) else []
    if len(parts) != 2 or not all(parts):
        raise LookupInconclusive(f"unexpected full_name {full_name!r}")
    new_owner, new = parts
    # Owner spelling must match exactly: the registry keys on it, so an owner change,
    # even in case only, goes through the normal remove/add path.
    if new_owner != owner or new == repo:
        return None
    return new
