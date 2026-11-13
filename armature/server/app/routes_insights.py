"""The Insights screens' read-only API, and a team lead's corrections to people. Every route is team-scoped."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy import Connection, select

from armature.server import rbac
from armature.server.app.deps import Granted, Server, by_team, require, server
from armature.server.app.http import ApiError, client_ip
from armature.server.db.schema import gh_repos, people
from armature.server.insights import metrics, people_admin, taxonomy

router = APIRouter()

BASE = "/api/teams/{team_id}/insights"
LEAD = "team_lead"
NAME_MAX = 64
CACHE_TTL_S = 300.0
CACHE_SIZE = 256


class Answers:
    """Computed answers kept for ``ttl`` seconds, at most ``size`` of them, least recently used out first. Concurrent
    requests for one key compute it once. Callers check access before asking, since a hit skips the computation."""

    def __init__(self, ttl: float = CACHE_TTL_S, size: int = CACHE_SIZE,
                 clock: Callable[[], float] = time.monotonic):
        self._ttl, self._size, self._clock = ttl, size, clock
        self._entries: OrderedDict[tuple[Any, ...], tuple[float, Any]] = OrderedDict()
        self._locks: dict[tuple[Any, ...], threading.Lock] = {}
        self._guard = threading.Lock()

    def _fresh(self, key: tuple[Any, ...]) -> tuple[float, Any] | None:
        found = self._entries.get(key)
        if found is None or found[0] <= self._clock():
            return None
        self._entries.move_to_end(key)
        return found

    def get(self, key: tuple[Any, ...], compute: Callable[[], Any]) -> Any:
        with self._guard:
            hit = self._fresh(key)
            if hit is not None:
                return hit[1]
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            with self._guard:
                hit = self._fresh(key)
                if hit is not None:
                    return hit[1]
            try:
                value = compute()
            except BaseException:
                with self._guard:
                    self._locks.pop(key, None)
                raise
            with self._guard:
                self._entries[key] = (self._clock() + self._ttl, value)
                self._entries.move_to_end(key)
                while len(self._entries) > self._size:
                    evicted, _ = self._entries.popitem(last=False)
                    self._locks.pop(evicted, None)
            return value

    def forget_team(self, team_id: str) -> None:
        with self._guard:
            for key in [k for k in self._entries if k[0] == team_id]:
                del self._entries[key]
                self._locks.pop(key, None)

    def clear(self) -> None:
        with self._guard:
            self._entries.clear()
            self._locks.clear()


answers = Answers()


def _cached(team_id: str, route: str, params: tuple[Any, ...], compute: Callable[[], Any]) -> Any:
    return answers.get((team_id, route, params), compute)


@contextmanager
def _refusals() -> Iterator[None]:
    try:
        yield
    except people_admin.PeopleError as exc:
        raise ApiError(exc.status, exc.message) from exc


def _days(days: str) -> int:
    if not days.isdecimal() or int(days) not in metrics.DAYS:
        raise ApiError(400, "days must be 7, 30, or 90.")
    return int(days)


def _repo(conn: Connection, team_id: str, repo: str | None, status: int = 400) -> str | None:
    if not repo:
        return None
    if conn.execute(select(gh_repos.c.id).where(gh_repos.c.team_id == team_id, gh_repos.c.id == repo)).first() is None:
        raise ApiError(status, "No such tracked repository in this team.")
    return repo


def _person(conn: Connection, team_id: str, person_id: str | None) -> str | None:
    if not person_id:
        return None
    if conn.execute(select(people.c.id).where(people.c.team_id == team_id, people.c.id == person_id)).first() is None:
        raise ApiError(404, "No such person.")
    return person_id


def _lead(granted: Granted) -> bool:
    return rbac.at_least(granted.role, LEAD)


def _read(srv: Server, team_id: str, route: str, params: tuple[Any, ...], compute: Callable[[Connection], Any]) -> Any:
    def run() -> Any:
        with srv.engine.connect() as conn:
            return compute(conn)
    return _cached(team_id, route, params, run)


@router.get(f"{BASE}/overview")
def get_overview(request: Request, days: str = Query("30", max_length=3), repo: str | None = Query(None, max_length=36),
                 granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    srv, team_id, chosen, lead = server(request), granted.target.team_id, _days(days), _lead(granted)
    with srv.engine.connect() as conn:
        repo_id = _repo(conn, team_id, repo)
    return _read(srv, team_id, "overview", (chosen, repo_id, lead), lambda conn: metrics.overview(
        conn, team_id, srv.now(), chosen, repo_id, with_people=lead))


@router.get(f"{BASE}/repos")
def get_repos(request: Request, granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    with server(request).engine.connect() as conn:
        return {"repos": metrics.repos_list(conn, granted.target.team_id)}


@router.get(BASE + "/repos/{repo_id}")
def get_repo(repo_id: str, request: Request, days: str = Query("30", max_length=3),
             granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    srv, team_id, chosen = server(request), granted.target.team_id, _days(days)
    with srv.engine.connect() as conn:
        _repo(conn, team_id, repo_id, 404)
    return _read(srv, team_id, "repo", (chosen, repo_id), lambda conn: metrics.repo_view(
        conn, team_id, srv.now(), chosen, repo_id))


@router.get(f"{BASE}/people")
def get_people(request: Request, days: str = Query("30", max_length=3), repo: str | None = Query(None, max_length=36),
               view: str = Query("shipping", max_length=16),
               granted: Granted = Depends(require(LEAD, by_team()))) -> dict[str, Any]:
    if view not in metrics.VIEWS:
        raise ApiError(400, f"view must be one of {', '.join(metrics.VIEWS)}.")
    srv, team_id, chosen = server(request), granted.target.team_id, _days(days)
    with srv.engine.connect() as conn:
        repo_id = _repo(conn, team_id, repo)
    return _read(srv, team_id, "people", (chosen, repo_id, view), lambda conn: metrics.people_view(
        conn, team_id, srv.now(), chosen, repo_id, view))


@router.get(BASE + "/people/{person_id}")
def get_person(person_id: str, request: Request, days: str = Query("30", max_length=3),
               granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    srv, team_id, chosen = server(request), granted.target.team_id, _days(days)
    with srv.engine.connect() as conn:
        row = conn.execute(select(people).where(people.c.team_id == team_id, people.c.id == person_id)).first()
    # Someone who may only see their own page can't learn whether another person exists.
    if not _lead(granted) and (row is None or row.user_id is None or row.user_id != granted.user_id):
        raise ApiError(403, "Not allowed.")
    if row is None or row.kind != "human":
        raise ApiError(404, "No such person.")
    return _read(srv, team_id, "person", (chosen, person_id), lambda conn: metrics.person_view(
        conn, team_id, srv.now(), chosen, person_id))


@router.get(f"{BASE}/findings")
def get_findings(request: Request, days: str = Query("30", max_length=3),
                 repo: str | None = Query(None, max_length=36), category: str | None = Query(None, max_length=64),
                 person: str | None = Query(None, max_length=36),
                 granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    if category and category not in taxonomy.CATEGORIES:
        raise ApiError(400, "No such category.")
    if person and not _lead(granted):
        raise ApiError(403, "Not allowed.")
    srv, team_id, chosen = server(request), granted.target.team_id, _days(days)
    with srv.engine.connect() as conn:
        repo_id, person_id = _repo(conn, team_id, repo), _person(conn, team_id, person)
    return _read(srv, team_id, "findings", (chosen, repo_id, category or None, person_id),
                 lambda conn: metrics.findings_screen(conn, team_id, srv.now(), chosen, repo_id=repo_id,
                                                      category=category or None, person_id=person_id))


@router.get(f"{BASE}/models")
def get_models(request: Request, days: str = Query("30", max_length=3),
               specialist: str | None = Query(None, max_length=NAME_MAX),
               granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    srv, team_id, chosen = server(request), granted.target.team_id, _days(days)

    def compute(conn: Connection) -> dict[str, Any]:
        w = metrics.window(srv.now(), chosen)
        return {"scope": metrics.scope(w, chosen, None), "specialist": specialist or None,
                **metrics.models_view(conn, team_id, w, specialist or None)}
    return _read(srv, team_id, "models", (chosen, specialist or None), compute)


@router.get(f"{BASE}/fixes")
def get_fixes(status: str | None = Query(None, max_length=16),
              granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    if status and status not in metrics.FIX_STATUSES:
        raise ApiError(400, f"status must be one of {', '.join(metrics.FIX_STATUSES)}.")
    return metrics.fixes_view()


@router.get(BASE + "/prs/{pr_id}")
def get_pr(pr_id: str, request: Request, granted: Granted = Depends(require("viewer", by_team()))) -> dict[str, Any]:
    srv, team_id = server(request), granted.target.team_id
    found = _read(srv, team_id, "pr", (pr_id,), lambda conn: metrics.pr_detail(conn, team_id, pr_id, srv.now()))
    if found is None:
        raise ApiError(404, "No such pull request.")
    return found


@router.post(BASE + "/people/{person_id}/merge")
def merge_person(person_id: str, request: Request, payload: dict[str, Any] = Body(...),
                 granted: Granted = Depends(require(LEAD, by_team()))) -> dict[str, Any]:
    srv = server(request)
    with _refusals(), srv.engine.begin() as conn:
        kept = people_admin.merge(conn, granted.target.team_id, person_id, payload.get("into"),
                                  actor_id=granted.user_id, ip=client_ip(request))
    answers.forget_team(granted.target.team_id)
    return {"person": people_admin.public(kept)}


@router.post(BASE + "/people/{person_id}/delete")
def delete_person(person_id: str, request: Request,
                  granted: Granted = Depends(require(LEAD, by_team(), step_up=True))) -> dict[str, Any]:
    with _refusals(), server(request).engine.begin() as conn:
        people_admin.remove(conn, granted.target.team_id, person_id, actor_id=granted.user_id,
                            ip=client_ip(request))
    answers.forget_team(granted.target.team_id)
    return {"ok": True}
