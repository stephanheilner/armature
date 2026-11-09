"""Jira Cloud connections: Verify with GET /myself, and search issues with JQL, as the email and API token's account."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from armature.server.vendors import (
    POLL_BODY_MAX,
    POLL_TIMEOUT,
    Item,
    VendorError,
    Verified,
    call,
    client,
    json_of,
)

SEARCH_FIELDS = "summary,status,assignee,project,issuetype"
PAGES_MAX = 3


def verify(creds: dict[str, str], config: dict[str, Any], *, now: datetime,
           transport: httpx.BaseTransport | None = None) -> Verified:
    what = "Jira GET /rest/api/3/myself"
    with client(transport) as http:
        found = json_of(call(http, "GET", f"{config['site_url']}/rest/api/3/myself", what,
                             auth=(config["email"], creds["api_token"]), headers={"Accept": "application/json"}),
                        what)
    if not isinstance(found, dict) or not found.get("accountId"):
        raise VendorError(f"{what} named no account.")
    return Verified(identity={"account_id": found["accountId"], "display": found.get("displayName")})


def _name(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else None


def _item(site_url: str, issue: dict[str, Any]) -> Item:
    fields = issue.get("fields") if isinstance(issue.get("fields"), dict) else {}
    key = issue.get("key") if isinstance(issue.get("key"), str) else ""
    return Item(key=key, title=fields.get("summary"), url=f"{site_url}/browse/{key}",
                fields={"key": key, "summary": fields.get("summary"), "status": _name(fields.get("status"), "name"),
                        "assignee": _name(fields.get("assignee"), "displayName"),
                        "project": _name(fields.get("project"), "key"),
                        "issuetype": _name(fields.get("issuetype"), "name")})


def issues(creds: dict[str, str], config: dict[str, Any], jql: str, *, limit: int, fields: str,
           transport: httpx.BaseTransport | None = None, page_size: int | None = None, pages: int = PAGES_MAX,
           complete: bool = False) -> list[dict[str, Any]]:
    """Up to ``limit`` raw issues the JQL returns with ``fields``, following at most ``pages`` page tokens.

    With ``complete``, a search with issues left over fails rather than answer in part.
    """
    what = "Jira GET /rest/api/3/search/jql"
    found: list[dict[str, Any]] = []
    token, last = None, False
    with client(transport, POLL_TIMEOUT) as http:
        for _ in range(pages):
            params = {"jql": jql, "fields": fields, "maxResults": min(page_size or limit, limit - len(found)),
                      **({"nextPageToken": token} if token else {})}
            page = json_of(call(http, "GET", f"{config['site_url']}/rest/api/3/search/jql", what,
                                auth=(config["email"], creds["api_token"]), headers={"Accept": "application/json"},
                                params=params, stream=True), what, POLL_BODY_MAX)
            batch = page.get("issues") if isinstance(page, dict) else None
            if not isinstance(batch, list):
                raise VendorError(f"{what} answered without issues.")
            found += [issue for issue in batch if isinstance(issue, dict)]
            token = page.get("nextPageToken")
            last = not isinstance(token, str) or not token or page.get("isLast") is True
            if last or len(found) >= limit:
                break
    if complete and (not last or len(found) > limit):
        raise VendorError(f"{what} matched more than the {len(found)} issues read, so the answer is incomplete.")
    return found[:limit]


def search(creds: dict[str, str], config: dict[str, Any], jql: str, *, limit: int,
           transport: httpx.BaseTransport | None = None) -> list[Item]:
    """Up to ``limit`` issues the JQL returns, as poll items."""
    return [_item(config["site_url"], issue)
            for issue in issues(creds, config, jql, limit=limit, fields=SEARCH_FIELDS, transport=transport)]
