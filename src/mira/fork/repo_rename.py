"""Catch repo renames whose webhook never arrived (fork feature).

GitHub keeps answering on a renamed repo's old name and points to the new one, so a
repo sync can tell a rename apart from a removal and keep the repo's data.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


async def renamed_to(auth: Any, installation_id: int, owner: str, repo: str) -> str | None:
    """Return the repo's new name if GitHub reports it renamed within the same owner."""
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
        if resp.status_code != 200:
            return None
        new_owner, _, new = str(resp.json().get("full_name", "")).partition("/")
    except Exception as exc:
        logger.warning("Could not check whether %s/%s was renamed: %s", owner, repo, exc)
        return None
    # A transfer to another owner is left to the normal remove/add path.
    if new_owner.lower() != owner.lower() or not new or new == repo:
        return None
    return new
