"""crash-watch's tools: Crashlytics clusters from BigQuery, App Store Connect clusters, Jira search and the crash
create, release containment, and the broker's dedup of crash issues."""
from __future__ import annotations

import base64
import json
import re
import threading
from datetime import datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import insert, update

from armature.server import broker, connections
from armature.server.db import new_id
from armature.server.db.schema import connections as connections_table
from armature.server.db.schema import projects, settings, tool_calls
from armature.server.tools import github as github_tools
from armature.server.vendors import gcp
from tests.server.tool_support import (  # noqa: F401
    REPO,
    app,
    calls,
    clock,
    dns,
    fresh_members,
    grant,
    pem,
    start_run,
    tool,
    use,
    vendor,
    world,
)

ISSUE_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
LABEL = f"crashlytics-{ISSUE_ID}"
MERGE = "c" * 40
COLUMNS = ["issue_id", "users", "events", "first_seen", "last_seen", "symbol", "file", "line", "library", "version",
           "version_users", "version_last_seen"]
TYPES = ["STRING", "INTEGER", "INTEGER", "TIMESTAMP", "TIMESTAMP", "STRING", "STRING", "INTEGER", "STRING", "STRING",
         "INTEGER", "TIMESTAMP"]
MICROS = 1_761_000_000_000_000


@pytest.fixture
def run(sqlite_engine, keyring, clock, world):
    return start_run(sqlite_engine, keyring, clock, world)


def _setting(engine, key, value, world):
    with engine.begin() as conn:
        conn.execute(insert(settings).values(team_id=world.team, project_id=world.project, key=key, value=value))


@pytest.fixture
def jira_project(sqlite_engine, world):
    _setting(sqlite_engine, "jira.project", "MEMTEMDIS", world)
    with sqlite_engine.begin() as conn:
        conn.execute(update(connections_table).where(connections_table.c.id == world.jira)
                     .values(identity={"account_id": "acct-1", "display": "Engineer"}))


@pytest.fixture
def gcp_connection(sqlite_engine, keyring, clock, world, pem):
    key = gcp.service_account(json.dumps({"type": "service_account", "private_key": pem, "token_uri": "https://evil",
                                          "client_email": "crash-watch@proj-1234.iam.gserviceaccount.com"}))
    row_id = new_id()
    with sqlite_engine.begin() as conn:
        conn.execute(insert(connections_table).values(
            id=row_id, team_id=world.team, project_id=world.project, kind="gcp", name="crashlytics",
            config={"project_id": "proj-1234", "dataset": "firebase_crashlytics", "table": "app_IOS"}, state="ok",
            identity={}, key_id=keyring.key_id, created_at=clock(), updated_at=clock(),
            sealed=keyring.seal(json.dumps({"service_account_json": key}), connections.sealed_aad(row_id, "gcp"),
                                label=connections.LABEL)))
    return row_id


def _row(*values):
    return {"f": [{"v": v} for v in values]}


def _bigquery(rows):
    return {"jobComplete": True, "schema": {"fields": [{"name": n, "type": t} for n, t in zip(COLUMNS, TYPES)]},
            "rows": rows}


def _claims(jwt: str) -> dict:
    body = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


# Crashlytics.


def test_clusters_query_only_allowlisted_columns_of_the_connections_table(app, run, vendor, gcp_connection):
    vendor.bigquery = _bigquery([
        _row(ISSUE_ID, "40", "90", str(MICROS), str(MICROS + 5), "-[TreeView load]", "TreeView.m", "88", "Tree",
             "5.7.1", "30", str(MICROS + 5)),
        _row(ISSUE_ID, "40", "90", str(MICROS), str(MICROS + 5), "-[TreeView load]", "TreeView.m", "88", "Tree",
             "5.7.0", "12", str(MICROS)),
        _row("bad id!", "20", "20", str(MICROS), str(MICROS), "x", "y", "1", "z", "5.7.1", "20", str(MICROS))])
    response = tool(app, run, "clusters", "crashlytics.clusters", {})
    assert response.status_code == 200, response.text
    [cluster] = response.json()["clusters"]
    assert response.json()["labels"] == [LABEL] and response.json()["min_users"] == 10
    assert datetime.fromisoformat(response.json()["as_of"]).tzinfo is not None
    assert cluster["label"] == LABEL and cluster["users"] == 40 and cluster["title"] == "-[TreeView load]"
    assert [(v["version"], v["users"]) for v in cluster["versions"]] == [("5.7.1", 30), ("5.7.0", 12)]
    token, query = vendor.requests
    form = parse_qs(token.content.decode())
    assert (token.headers["host"], token.url.path) == ("oauth2.googleapis.com", "/token")
    assert form["grant_type"] == [gcp.GRANT]
    claims = _claims(form["assertion"][0])
    assert claims["scope"] == gcp.SCOPE and claims["aud"] == gcp.TOKEN_URL
    assert claims["iss"] == "crash-watch@proj-1234.iam.gserviceaccount.com"
    assert query.url.path == "/bigquery/v2/projects/proj-1234/queries"
    assert query.headers["authorization"] == "Bearer ya29.harness"
    body = vendor.body(query)
    sql = body["query"]
    assert "FROM `proj-1234.firebase_crashlytics.app_IOS`" in sql and "_REALTIME" not in sql
    assert "event_timestamp >= TIMESTAMP_SUB(@as_of, INTERVAL @days DAY)" in sql and "error_type = 'FATAL'" in sql
    assert "HAVING users >= @min_users" in sql and "LIMIT" not in sql
    for column in ("exceptions", "logs", "breadcrumbs", "custom_keys", "issue_title", "issue_subtitle", "user",
                   "device", "memory", "storage", "threads", "operating_system", "crashlytics_sdk_version"):
        assert not re.search(rf"\b{column}\b", sql), column
    read = set(re.findall(r"\b(?:blame_frame|application)\.\w+", sql))
    assert read == {"blame_frame.symbol", "blame_frame.file", "blame_frame.line", "blame_frame.library",
                    "application.display_version"}
    assert body["maximumBytesBilled"] == str(10 * 1000 ** 3) and body["useLegacySql"] is False
    params = {p["name"]: p["parameterValue"]["value"] for p in body["queryParameters"]}
    assert params == {"as_of": params["as_of"], "days": "7", "min_users": "10", "versions": "20"}


def test_a_failed_query_fails_the_step_and_reads_need_the_projects_gcp_connection(app, run, vendor, gcp_connection,
                                                                                 sqlite_engine):
    vendor.fail = ("/queries",)
    assert tool(app, run, "clusters", "crashlytics.clusters", {}).status_code == 502
    vendor.fail = ()
    vendor.bigquery = {"jobComplete": False}
    assert tool(app, run, "clusters", "crashlytics.clusters", {}).status_code == 502
    vendor.bigquery = {**_bigquery([]), "pageToken": "next"}
    assert tool(app, run, "clusters", "crashlytics.clusters", {}).status_code == 502
    vendor.bigquery = _bigquery([])
    assert tool(app, run, "clusters", "crashlytics.clusters", {}).json()["clusters"] == []
    with sqlite_engine.begin() as conn:
        conn.execute(connections_table.delete().where(connections_table.c.id == gcp_connection))
    assert tool(app, run, "clusters", "crashlytics.clusters", {}).status_code == 409


def test_a_refused_token_fails_the_clusters_step(app, run, vendor, gcp_connection, monkeypatch):
    real = type(vendor).__call__
    monkeypatch.setattr(type(vendor), "__call__", lambda self, request: httpx.Response(401, json={"error": "x"})
                        if request.url.path == "/token" else real(self, request))
    response = tool(app, run, "clusters", "crashlytics.clusters", {})
    assert response.status_code == 502 and "HTTP 401" in response.text
    assert not [r for r in vendor.requests if r.url.path.endswith("/queries")]


def test_a_service_account_key_keeps_only_what_signing_needs(pem):
    stored = json.loads(gcp.service_account(json.dumps({
        "type": "service_account", "private_key": pem, "client_email": "a-b@proj-1234.iam.gserviceaccount.com",
        "token_uri": "https://evil.example/token", "client_id": "1"})))
    assert set(stored) == {"type", "private_key", "client_email"}
    with pytest.raises(gcp.VendorError):
        gcp.service_account(json.dumps({"type": "authorized_user", "private_key": pem}))


# Jira search and create.


def _issue(key, status="done", resolution="Fixed", resolved="2026-10-01T10:00:00.000-0600", comments=(),
           author="acct-1"):
    return {"key": key, "fields": {
        "summary": "Crash", "labels": [LABEL], "status": {"name": "Closed", "statusCategory": {"key": status}},
        "resolution": {"name": resolution} if resolution else None, "resolutiondate": resolved,
        "comment": {"comments": [{"author": {"accountId": author}, "body": {"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}} for text in comments]}}}


def test_jira_search_asks_for_the_labels_in_the_policy_project_only(app, run, vendor, jira_project):
    vendor.jira_found = [_issue("MEMTEMDIS-5", comments=["Merged fs-eng/mobile-ios#812 by me."])]
    response = tool(app, run, "search", "jira.search", {"labels": [LABEL, "crashlytics-ff"]})
    assert response.status_code == 200, response.text
    [request] = vendor.requests
    query = vendor.query(request)
    assert query["jql"] == f'project = MEMTEMDIS AND labels in ("{LABEL}", "crashlytics-ff") ORDER BY created DESC'
    assert set(query["fields"].split(",")) == {"status", "resolution", "resolutiondate", "labels", "comment"}
    assert query["maxResults"] == "20"
    [found] = response.json()["issues"]
    assert found["merged_prs"] == [{"repo": "fs-eng/mobile-ios", "number": 812}]
    assert (found["status_category"], found["resolution"]) == ("done", "Fixed")


def test_a_merged_comment_from_another_author_names_no_fix(app, run, vendor, jira_project):
    vendor.jira_found = [_issue("MEMTEMDIS-5", comments=["Merged fs-eng/mobile-ios#666"], author="someone-else")]
    [found] = tool(app, run, "search", "jira.search", {"labels": [LABEL]}).json()["issues"]
    assert found["merged_prs"] == []


def test_a_search_with_no_labels_asks_jira_nothing(app, run, vendor, jira_project):
    assert tool(app, run, "search", "jira.search", {"labels": []}).json() == {"issues": [], "count": 0}
    assert not vendor.requests


def test_jira_search_takes_app_store_connect_labels_and_a_marker_with_a_limit(app, run, vendor, jira_project):
    labels = ["asc-crash-0123456789abcdef", "asc-hang-0123456789abcdef", "asc-launch-0123456789abcdef"]
    assert tool(app, run, "search", "jira.search", {"labels": labels}).status_code == 200
    seen = tool(app, run, "search", "jira.search", {"labels": ["crash-watch-ios"], "max_results": 1})
    assert seen.json() == {"issues": [], "count": 0}
    first, second = vendor.requests
    assert all(f'"{x}"' in vendor.query(first)["jql"] for x in labels)
    query = vendor.query(second)
    assert query["jql"] == 'project = MEMTEMDIS AND labels in ("crash-watch-ios") ORDER BY created DESC'
    assert query["maxResults"] == "1"


@pytest.mark.parametrize("labels", [["intake"], ["crashlytics-x) OR project = EVIL"], ["crashlytics-"],
                                    ["crash-watch-IOS"], ["asc-crash-"]])
def test_jira_search_takes_only_crash_labels_and_markers(app, run, vendor, jira_project, labels):
    assert tool(app, run, "search", "jira.search", {"labels": labels}).status_code == 400 and not vendor.requests


@pytest.mark.parametrize("answer", [{"total": 0}, {"issues": [{"fields": {}}]}])
def test_a_malformed_search_answer_fails_closed(app, run, vendor, jira_project, monkeypatch, answer):
    real = vendor.__call__
    monkeypatch.setattr(type(vendor), "__call__", lambda self, request: httpx.Response(200, json=answer)
                        if request.url.path.endswith("/search/jql") else real(request))
    assert tool(app, run, "search", "jira.search", {"labels": [LABEL]}).status_code == 502


CRASH = {"type": "Defect", "summary": "Tree iOS crash in -[TreeView load]", "description": "Blamed frame",
         "labels": [LABEL, "crash-watch", "crash-watch-ios"], "link": "MEMTEMDIS-5"}


def test_a_crash_issue_goes_to_the_backlog_unassigned_with_its_components(app, sqlite_engine, run, vendor, world,
                                                                          jira_project):
    _setting(sqlite_engine, "jira.components", ["Mobile iOS"], world)
    vendor.jira_found = [_issue("MEMTEMDIS-5")]
    response = tool(app, run, "create", "jira.create", CRASH)
    assert response.status_code == 200, response.text
    assert response.json() == {"issue": "MOB-99", "created": True, "url": "https://acme.atlassian.net/browse/MOB-99"}
    assert [(r.method, r.url.path) for r in vendor.requests] == [
        ("GET", "/rest/api/3/search/jql"), ("POST", "/rest/api/3/issue")]
    assert f'labels in ("{LABEL}")' in vendor.query(vendor.requests[0])["jql"]
    body = vendor.body(vendor.requests[1])
    fields = body["fields"]
    assert set(fields) == {"project", "issuetype", "summary", "description", "labels", "components"}
    assert fields["components"] == [{"name": "Mobile iOS"}] and fields["issuetype"] == {"name": "Defect"}
    assert fields["labels"] == [LABEL, "crash-watch", "crash-watch-ios"] and fields["project"] == {"key": "MEMTEMDIS"}
    assert body["update"] == {"issuelinks": [{"add": {"type": {"name": "Relates"},
                                                      "outwardIssue": {"key": "MEMTEMDIS-5"}}}]}
    [call] = calls(sqlite_engine)
    assert (call.outcome, call.target, call.detail) == ("ok", LABEL, {"issue": "MOB-99"})


def test_assign_to_me_is_no_longer_a_param(app, run, vendor, jira_project):
    assert tool(app, run, "create", "jira.create", {**CRASH, "assign_to_me": True}).status_code == 400
    assert not vendor.requests


def test_a_failed_label_search_before_the_post_files_nothing(app, sqlite_engine, run, vendor, jira_project):
    vendor.fail = ("/search/jql",)
    assert tool(app, run, "create", "jira.create", CRASH).status_code == 502
    assert not vendor.writes() and calls(sqlite_engine)[-1].outcome == "failed"


@pytest.mark.parametrize("key,value", [("jira.components", "Mobile iOS"), ("jira.components", [""]),
                                       ("jira.components", [3])])
def test_malformed_crash_settings_are_refused(app, sqlite_engine, run, vendor, world, jira_project, key, value):
    _setting(sqlite_engine, key, value, world)
    assert tool(app, run, "create", "jira.create", CRASH).status_code == 409 and not vendor.requests


def test_an_issue_without_a_crash_label_ignores_the_crash_settings(app, sqlite_engine, run, vendor, world,
                                                                   jira_project):
    _setting(sqlite_engine, "jira.components", ["Mobile iOS"], world)
    response = tool(app, run, "create", "jira.create", {"type": "Task", "summary": "Intake",
                                                        "labels": ["intake", "crash-watch"]})
    assert response.status_code == 200
    [request] = vendor.requests
    assert request.url.path == "/rest/api/3/issue" and "components" not in vendor.body(request)["fields"]
    assert calls(sqlite_engine)[-1].target is None


def test_an_open_issue_with_the_label_files_nothing(app, sqlite_engine, run, vendor, jira_project):
    vendor.jira_found = [_issue("MEMTEMDIS-7", status="indeterminate", resolution=None)]
    response = tool(app, run, "create", "jira.create", CRASH)
    assert response.json() == {"issue": None, "created": False, "reason": "MEMTEMDIS-7 already tracks this crash"}
    assert not vendor.writes() and calls(sqlite_engine)[-1].outcome == "refused"


def test_a_link_goes_only_to_the_policy_project(app, sqlite_engine, run, vendor, jira_project):
    assert tool(app, run, "create", "jira.create", {**CRASH, "link": "EVIL-1"}).status_code == 403
    assert not vendor.writes()


def test_the_same_label_is_refused_in_the_window_and_any_number_of_others_file(app, sqlite_engine, keyring, run,
                                                                               vendor, world, jira_project, clock):
    vendor.fail = ("/rest/api/3/issue",)
    assert tool(app, run, "create", "jira.create", CRASH).status_code == 502
    vendor.fail = ()
    again = tool(app, run, "create", "jira.create", CRASH).json()
    assert again["created"] is False and "already filed today" in again["reason"]
    for n in range(6):
        assert tool(app, run, "create", "jira.create", {**CRASH, "labels": [f"crashlytics-b{n}"]}).json()["created"]
    assert [c.outcome for c in calls(sqlite_engine)] == ["failed", "refused"] + ["ok"] * 6
    clock.advance(hours=20, seconds=1)
    later = start_run(sqlite_engine, keyring, clock, world)
    assert tool(app, later, "create", "jira.create", CRASH).json()["created"]


@pytest.mark.parametrize("label", ["asc-crash-0123456789abcdef", "asc-hang-0123456789abcdef",
                                   "asc-launch-0123456789abcdef"])
def test_app_store_connect_labels_dedup_like_crashlytics_ones(app, sqlite_engine, keyring, clock, run, vendor, world,
                                                              jira_project, label):
    _setting(sqlite_engine, "jira.components", ["Mobile iOS"], world)
    first = tool(app, run, "create", "jira.create", {**CRASH, "labels": [label, "crash-watch"]})
    assert first.json()["created"] and vendor.body(vendor.writes("POST")[0])["fields"]["components"]
    again = tool(app, run, "create", "jira.create", {**CRASH, "labels": [label, "crash-watch"]}).json()
    assert again["created"] is False and "already filed today" in again["reason"]
    vendor.jira_found = [_issue("MEMTEMDIS-8", status="indeterminate", resolution=None)]
    vendor.jira_found[0]["fields"]["labels"] = [label]
    clock.advance(hours=21)
    later = tool(app, start_run(sqlite_engine, keyring, clock, world), "create", "jira.create",
                 {**CRASH, "labels": [label]}).json()
    assert later == {"issue": None, "created": False, "reason": "MEMTEMDIS-8 already tracks this crash"}
    assert [c.target for c in calls(sqlite_engine)] == [label] * 3 and len(vendor.writes("POST")) == 1


def test_a_plain_create_is_not_capped(app, sqlite_engine, run, vendor, jira_project):
    plain = {"type": "Task", "summary": "Follow up", "labels": ["intake"]}
    for _ in range(3):
        assert tool(app, run, "create", "jira.create", plain).json()["created"] is True
    assert [r.url.path for r in vendor.requests] == ["/rest/api/3/issue"] * 3


@pytest.mark.parametrize("labels,created", [([f"crashlytics-x{n}" for n in range(5)], 5),
                                            (["crashlytics-same"] * 5, 1)])
def test_concurrent_runs_file_each_crash_label_once(sqlite_engine, keyring, clock, world, vendor, app, jira_project,
                                                    monkeypatch, labels, created):
    locked, real = [], github_tools.key_lock
    monkeypatch.setattr(github_tools, "key_lock", lambda key: locked.append(key) or real(key))
    token = grant(app, start_run(sqlite_engine, keyring, clock, world), "create")
    barrier, results = threading.Barrier(5), []

    def file(label):
        barrier.wait()
        results.append(broker.call_tool(sqlite_engine, keyring, public_url="https://arm.test", token=token,
                                        tool="jira.create", params={**CRASH, "labels": [label]}, now=clock(), ip=None,
                                        transport=httpx.MockTransport(vendor)))

    threads = [threading.Thread(target=file, args=(label,)) for label in labels]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(r["created"] for r in results) == created
    assert locked == [f"crash:{world.project}"] * 5
    assert len(vendor.writes("POST")) == created


def test_a_dry_run_records_a_crash_create_without_counting_it(app, sqlite_engine, keyring, clock, world, vendor,
                                                              jira_project):
    dry = start_run(sqlite_engine, keyring, clock, world, trigger_ref={"dry_run": True})
    for n in range(3):
        assert tool(app, dry, "create", "jira.create", {**CRASH, "labels": [f"crashlytics-d{n}"]}).json()["dry_run"]
    assert not vendor.requests and {c.mode for c in calls(sqlite_engine)} == {"dry"}
    live = start_run(sqlite_engine, keyring, clock, world)
    assert tool(app, live, "create", "jira.create", {**CRASH, "labels": ["crashlytics-d0"]}).json()["created"]


def _filed(engine, run, world, project, label, at):
    with engine.begin() as conn:
        conn.execute(insert(tool_calls).values(id=new_id(), run_id=run.id, team_id=world.team, project_id=project,
                                               step_id="create", tool="jira.create", mode="live", outcome="ok",
                                               target=label, created_at=at))


@pytest.mark.parametrize("offset,created", [(timedelta(0), False), (timedelta(microseconds=1), True)])
def test_the_same_label_window_is_20_hours_inclusive(app, sqlite_engine, run, vendor, world, jira_project, clock,
                                                     offset, created):
    _filed(sqlite_engine, run, world, world.project, LABEL, clock() - broker.CRASH_WINDOW - offset)
    assert tool(app, run, "create", "jira.create", CRASH).json()["created"] is created


def test_another_projects_crash_issues_dont_count(app, sqlite_engine, run, vendor, world, jira_project, clock):
    other = new_id()
    with sqlite_engine.begin() as conn:
        conn.execute(insert(projects).values(id=other, team_id=world.team, name="android", repo="Acme/Droid",
                                             created_at=clock()))
    for label in ("crashlytics-o1", "crashlytics-o2", LABEL):
        _filed(sqlite_engine, run, world, other, label, clock())
    assert tool(app, run, "create", "jira.create", CRASH).json()["created"] is True


# GitHub release containment.


def _tags(vendor):
    vendor.fix_prs = {812: {"number": 812, "merged": True, "merge_commit_sha": MERGE,
                            "head": {"ref": "memtemdis-5-tree-crash"}, "title": "Fix the tree crash",
                            "merged_at": "2026-09-30T10:00:00Z"}}
    vendor.tags = {"familytree_5.7.1": {"behind_by": 0, "date": "2026-10-05T12:00:00Z"},
                   "familytree_5.7.0": {"behind_by": 3, "date": "2026-09-20T12:00:00Z"}}


def test_release_contains_compares_each_versions_tag_with_the_merge_commit(app, run, vendor):
    _tags(vendor)
    response = tool(app, run, "contains", "github.release-contains",
                    {"repo": REPO, "pr": 812, "issue": "MEMTEMDIS-5", "tag_prefix": "familytree_",
                     "versions": ["5.7.1", "5.7.0", "5.6.9"]})
    assert response.status_code == 200, response.text
    found = response.json()
    assert (found["merged"], found["pr"], found["merge_commit_sha"]) == (True, 812, MERGE)
    assert [(v["version"], v["contained"], v["tag_date"]) for v in found["versions"]] == [
        ("5.7.1", True, "2026-10-05T12:00:00Z"), ("5.7.0", False, None), ("5.6.9", None, None)]
    paths = [r.url.path for r in vendor.requests if "/compare/" in r.url.path]
    assert paths == [f"/repos/{REPO}/compare/{MERGE}...familytree_{v}" for v in ("5.7.1", "5.7.0", "5.6.9")]
    dated = [r.url.path for r in vendor.requests if "/commits/" in r.url.path]
    assert dated == [f"/repos/{REPO}/commits/familytree_5.7.1"]


def test_release_contains_finds_the_fix_on_the_issues_branch_and_needs_a_merge(app, run, vendor):
    _tags(vendor)
    vendor.branch_fixes = {"armature/MEMTEMDIS-5": [{"number": 812, "merged_at": "2026-09-30T10:00:00Z",
                                                      "merge_commit_sha": MERGE},
                                                     {"number": 800, "merged_at": None}]}
    found = tool(app, run, "contains", "github.release-contains",
                 {"repo": REPO, "pr": None, "issue": "MEMTEMDIS-5", "versions": ["5.7.1"],
                  "tag_prefix": "familytree_"}).json()
    assert found["pr"] == 812 and found["versions"][0]["contained"] is True
    [lookup] = [r for r in vendor.requests if r.url.path == f"/repos/{REPO}/pulls"]
    assert vendor.query(lookup)["head"] == "Acme:armature/MEMTEMDIS-5" and vendor.query(lookup)["state"] == "closed"
    vendor.fix_prs[812]["merged"] = False
    unmerged = tool(app, run, "contains", "github.release-contains",
                    {"repo": REPO, "pr": 812, "versions": ["5.7.1"], "tag_prefix": "familytree_"}).json()
    assert unmerged["merged"] is False and unmerged["versions"] == []


def test_release_contains_reads_only_the_projects_own_repository(app, run, vendor):
    response = tool(app, run, "contains", "github.release-contains",
                    {"repo": "Acme/Other", "pr": 1, "versions": [], "tag_prefix": "x"})
    assert response.status_code == 403 and not vendor.requests


def test_a_merged_comment_naming_an_unrelated_pull_request_is_no_fix(app, run, vendor):
    _tags(vendor)
    vendor.fix_prs[812].update(head={"ref": "memtemdis-51-other"}, title="Fix MEMTEMDIS-50 instead")
    found = tool(app, run, "contains", "github.release-contains",
                 {"repo": REPO, "pr": 812, "issue": "MEMTEMDIS-5", "versions": ["5.7.1"],
                  "tag_prefix": "familytree_"}).json()
    assert found["merged"] is False and found["versions"] == []
    vendor.fix_prs[812].update(title="MEMTEMDIS-5: fix the tree crash")
    found = tool(app, run, "contains", "github.release-contains",
                 {"repo": REPO, "pr": 812, "issue": "MEMTEMDIS-5", "versions": ["5.7.1"],
                  "tag_prefix": "familytree_"}).json()
    assert found["merged"] is True


# App Store Connect.

KEY_ID, ISSUER = "J78K7PW67R", "69a6de70-0000-47e3-e053-5b8c7c11a4d1"
HANG = "tree: specialized static DBManager.executeStatements(_:silentInserts:resultsHandler:)"
TEXT_LOG = """Process:               Tree [4120]
Identifier:            org.familysearch.tree
Incident Identifier:   8C1F0000-0000-0000-0000-00000000DEAD
Exception Type:  EXC_BAD_ACCESS (SIGSEGV)

Thread 0 Crashed:
0   libobjc.A.dylib               0x0000000180a1b2c4 objc_msgSend + 16
1   Tree                          0x0000000102f48b74 -[TreeView load] + 112 (TreeView.m:88)
2   Tree                          0x0000000102f3ca74 -[TreeController show] + 20 (TreeController.m:12)
3   UIKitCore                     0x0000000184a1b2c4 -[UIViewController view] + 24

Thread 1:
0   libsystem_kernel.dylib        0x00000001d0f1b2c4 mach_msg_trap + 8
"""
IPS_LOG = json.dumps({"app_name": "Tree", "bug_type": "309"}) + "\n" + json.dumps({
    "procName": "Tree", "exception": {"type": "EXC_CRASH", "signal": "SIGABRT"}, "faultingThread": 0,
    "usedImages": [{"name": "libsystem_kernel.dylib"}, {"name": "Tree"}],
    "threads": [{"frames": [{"imageIndex": 0, "symbol": "__pthread_kill", "imageOffset": 4},
                            {"imageIndex": 1, "symbol": "Tree.Memories.open()", "sourceFile": "Memories.swift",
                             "sourceLine": 41, "imageOffset": 9}]}]})


def _p8():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    return key, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()).decode()


@pytest.fixture
def asc_key():
    return _p8()


def _asc_row(engine, keyring, clock, world, key, state="ok"):
    row_id = new_id()
    with engine.begin() as conn:
        conn.execute(insert(connections_table).values(
            id=row_id, team_id=world.team, project_id=world.project, kind="appstore", name="asc",
            config={"key_id": KEY_ID, "issuer_id": ISSUER, "app_id": "885982973"}, state=state, identity={},
            key_id=keyring.key_id, created_at=clock(), updated_at=clock(),
            sealed=keyring.seal(json.dumps({"private_key_p8": key}), connections.sealed_aad(row_id, "appstore"),
                                label=connections.LABEL)))
    return row_id


@pytest.fixture
def asc_connection(sqlite_engine, keyring, clock, world, asc_key):
    return _asc_row(sqlite_engine, keyring, clock, world, asc_key[1])


def _asc_world(vendor):
    vendor.asc_builds = [{"id": "t1", "version": "61.0.0", "uploaded": "2026-10-21T10:00:00+00:00"},
                         {"id": "b3", "version": "5.7.2", "uploaded": "2026-10-20T10:00:00+00:00"},
                         {"id": "b2", "version": "5.7.1", "uploaded": "2026-10-10T10:00:00+00:00"}]
    vendor.asc_versions = [{"id": "v3", "version": "5.7.2", "build": "b3", "uploaded": "2026-10-20T10:00:00+00:00"},
                           {"id": "v2", "version": None, "build": "b2", "uploaded": "2026-10-10T10:00:00+00:00"},
                           {"id": "v1", "version": "5.7.0", "build": "b1", "uploaded": "2026-09-10T10:00:00+00:00"},
                           {"id": "v0", "version": "5.6.9"}]
    vendor.asc_submissions = [
        {"id": "s1", "created": "2026-10-22T09:00:00+00:00", "build": "b3", "log": TEXT_LOG},
        {"id": "s2", "created": "2026-10-21T09:00:00+00:00", "build": "b2", "log": TEXT_LOG.replace("4120", "77")},
        {"id": "s7", "created": "2026-10-21T08:00:00+00:00", "build": "b2", "log": TEXT_LOG.replace(
            "-[TreeView load] + 112 (TreeView.m:88)", "-[TreeView load] + 140 (TreeView.m:91)")},
        {"id": "s8", "created": "2026-10-21T07:00:00+00:00", "build": "b2", "log": "not a crash log"},
        {"id": "s3", "created": "2026-10-20T09:00:00+00:00", "build": "b3", "log": IPS_LOG},
        {"id": "s4", "created": "2026-10-19T09:00:00+00:00", "build": "b3", "log": IPS_LOG},
        {"id": "s5", "created": "2026-10-18T09:00:00+00:00", "build": "b3",
         "log": TEXT_LOG.replace("-[TreeView load] + 112 (TreeView.m:88)", "-[Other once] + 4 (Other.m:1)")},
        {"id": "s6", "created": "2026-10-01T09:00:00+00:00", "build": "b2", "log": TEXT_LOG}]
    vendor.asc_signatures = {
        "b3": [{"id": "sig-h3", "type": "HANGS", "signature": HANG + " + 320", "weight": 20.0},
               {"id": "sig-l3", "type": "LAUNCHES", "signature": "tree: -[FMResultSet internalStepWithError:] + 40",
                "weight": 98.0},
               {"id": "sig-low", "type": "HANGS", "signature": "Tree: -[Tiny wait] + 1", "weight": 4.0},
               {"id": "sig-disk", "type": "DISK_WRITES", "signature": "Tree: -[Disk write] + 1", "weight": 90.0}],
        "b2": [{"id": "sig-h2", "type": "HANGS", "signature": HANG + " + 31", "weight": 30.0}]}


def test_appstore_clusters_group_testflight_crashes_and_weigh_hangs_and_launches(app, run, vendor, asc_connection,
                                                                                 asc_key, clock):
    _asc_world(vendor)
    response = tool(app, run, "appstore", "appstore.clusters", {})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["connected"] is True and found["since"] == "2026-10-16T12:00:00+00:00"
    by_source = {}
    for cluster in found["clusters"]:
        by_source.setdefault(cluster["source"], []).append(cluster)
    groups = {c["frame"]["symbol"]: c for c in by_source["testflight"]}
    assert set(groups) == {"-[TreeView load]", "Tree.Memories.open()", "-[Other once]"}
    tree, memories = groups["-[TreeView load]"], groups["Tree.Memories.open()"]
    assert groups["-[Other once]"]["users"] == 1
    assert (tree["users"], tree["exception"], tree["frame"]) == (3, "EXC_BAD_ACCESS (SIGSEGV)", {
        "symbol": "-[TreeView load]", "file": "TreeView.m", "line": 88, "library": "Tree"})
    assert tree["frames"][:2] == ["objc_msgSend", "-[TreeView load] (TreeView.m:88)"]
    assert [(v["version"], v["users"]) for v in tree["versions"]] == [("5.7.1", 2), ("5.7.2", 1)]
    assert not any("unknown" in c["label"] or c["users"] == 0 for c in by_source["testflight"])
    assert all("comment" not in c for c in found["clusters"])
    assert (memories["users"], memories["exception"], memories["frame"]["symbol"]) == (
        2, "EXC_CRASH (SIGABRT)", "Tree.Memories.open()")
    assert re.fullmatch(r"asc-crash-[0-9a-f]{16}", tree["label"]) and tree["label"] != memories["label"]
    [hang] = by_source["hangs"]
    [launch] = by_source["launches"]
    assert re.fullmatch(r"asc-hang-[0-9a-f]{16}", hang["label"]) and launch["label"].startswith("asc-launch-")
    assert hang["weight"] == 30.0 and [v["version"] for v in hang["versions"]] == ["5.7.2", "5.7.4"]
    assert (hang["first_seen"], hang["last_seen"]) == ("2026-10-10T10:00:00+00:00", "2026-10-20T10:00:00+00:00")
    assert launch["weight"] == 98.0
    assert hang["frame"] == {"symbol": "specialized static DBManager.executeStatements(_:silentInserts:resultsHandler:)",
                             "file": "DBManager.swift", "line": 436, "library": "tree"}
    assert hang["frames"][:3] == [
        "specialized static DBManager.executeStatements(_:silentInserts:resultsHandler:) (DBManager.swift:436)",
        "static ModelDef.fetchInstances(statement:) (Model.swift:109)",
        "static ModelDef.firstInstanceWhere(_:params:) (Model.swift:85)"]
    assert launch["frame"] == {"symbol": "-[FMResultSet internalStepWithError:]", "file": "FMResultSet.m",
                               "line": 183, "library": "tree"}
    assert launch["frames"][1] == "-[FMResultSet nextWithError:] (FMResultSet.m:169)"
    assert [v["version"] for v in launch["versions"]] == ["5.7.2"]
    logs = [r for r in vendor.requests if r.url.path.endswith("/logs")]
    assert {r.headers["accept"] for r in logs} == {"application/vnd.apple.diagnostic-logs+json"}
    assert found["labels"] == [c["label"] for c in found["clusters"]]
    text = json.dumps(found)
    for secret in ("example.com", "Mail me", "8C1F0000", "s1", "4120", "BEGIN"):
        assert secret not in text, secret
    assert {r.headers["host"] for r in vendor.requests} == {"api.appstoreconnect.apple.com"}
    paths = [r.url.path for r in vendor.requests]
    assert "/v1/betaFeedbackCrashSubmissions/s6/crashLog" not in paths
    assert "/v1/diagnosticSignatures/sig-low/logs" not in paths
    releases = next(r for r in vendor.requests if r.url.path == "/v1/apps/885982973/appStoreVersions")
    assert vendor.query(releases) == {"limit": "3", "include": "build"}
    diagnosed = [(r.url.path.split("/")[3], vendor.query(r)["filter[diagnosticType]"]) for r in vendor.requests
                 if r.url.path.endswith("/diagnosticSignatures")]
    assert diagnosed == [(b, k) for b in ("b3", "b2", "b1") for k in ("HANGS", "LAUNCHES")]
    submissions = next(r for r in vendor.requests if r.url.path.endswith("/betaFeedbackCrashSubmissions"))
    assert vendor.query(submissions)["fields[betaFeedbackCrashSubmissions]"] == "createdDate,build"
    jwt = vendor.requests[0].headers["authorization"].removeprefix("Bearer ")
    header, claims = (json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))) for p in jwt.split(".")[:2])
    assert header == {"alg": "ES256", "kid": KEY_ID, "typ": "JWT"}
    assert claims["iss"] == ISSUER and claims["aud"] == "appstoreconnect-v1"
    assert 0 < claims["exp"] - claims["iat"] <= 20 * 60 and claims["iat"] == int(clock().timestamp())
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    raw = base64.urlsafe_b64decode(jwt.split(".")[2] + "==")
    signature = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    asc_key[0].public_key().verify(signature, jwt.rsplit(".", 1)[0].encode(), ec.ECDSA(hashes.SHA256()))


def test_appstore_thresholds_are_params(app, run, vendor, asc_connection):
    _asc_world(vendor)
    found = tool(app, run, "appstore", "appstore.clusters", {"min_submissions": 3, "min_weight": 25}).json()
    assert sorted(c["source"] for c in found["clusters"]) == ["hangs", "launches", "testflight"]
    assert tool(app, run, "appstore", "appstore.clusters", {"min_weight": 101}).status_code == 400


def test_a_failed_diagnostics_call_other_than_404_fails_the_step(app, run, vendor, asc_connection):
    _asc_world(vendor)
    vendor.fail = ("/diagnosticSignatures",)
    response = tool(app, run, "appstore", "appstore.clusters", {})
    assert response.status_code == 502 and "HTTP 502" in response.text


def test_without_an_appstore_connection_the_clusters_are_empty_and_nothing_is_asked(app, run, vendor):
    found = tool(app, run, "appstore", "appstore.clusters", {}).json()
    assert (found["connected"], found["clusters"], found["labels"]) == (False, [], [])
    assert not vendor.requests


def test_an_unverified_appstore_connection_or_a_failed_call_fails_the_step(app, sqlite_engine, keyring, clock, run,
                                                                           vendor, world, asc_key):
    row = _asc_row(sqlite_engine, keyring, clock, world, asc_key[1], state="unverified")
    assert tool(app, run, "appstore", "appstore.clusters", {}).status_code == 409 and not vendor.requests
    with sqlite_engine.begin() as conn:
        conn.execute(update(connections_table).where(connections_table.c.id == row).values(state="ok"))
    _asc_world(vendor)
    vendor.fail = ("/crashLog",)
    response = tool(app, run, "appstore", "appstore.clusters", {})
    assert response.status_code == 502 and "upstream" not in response.text


def test_a_crash_log_signature_prefers_the_exception_backtrace_and_the_apps_own_frame():
    from armature.server.tools import appstore
    backtrace = TEXT_LOG.replace("Thread 0 Crashed:", "Last Exception Backtrace:\n0   CoreFoundation"
                                 "                0x0000000180000000 __exceptionPreprocess + 164\n"
                                 "1   Tree                          0x0000000102000000 -[Search run] + 8 (Search.m:5)"
                                 "\n\nThread 0 Crashed:")
    assert appstore.signature(backtrace)["frame"]["symbol"] == "-[Search run]"
    assert appstore.signature(TEXT_LOG)["frame"]["file"] == "TreeView.m"
    assert appstore.signature("not a crash log") == {"exception": "unknown exception", "frame": {
        "symbol": "", "file": "", "line": None, "library": ""}, "frames": []}
    assert appstore.signature("{broken json")["exception"] == "unknown exception"


def test_an_unsymbolicated_frame_keys_on_its_library_and_offset_whatever_the_load_address():
    from armature.server.tools import appstore

    def log(base, address):
        return TEXT_LOG.replace("0x0000000102f48b74 -[TreeView load] + 112 (TreeView.m:88)",
                                f"{address} {base} + 297844")
    first = appstore.signature(log("0x102000000", "0x0000000102048b74"))
    second = appstore.signature(log("0x104c00000", "0x0000000104c48b74"))
    assert first["frame"] == second["frame"] == {"symbol": "Tree + 297844", "file": "", "line": None,
                                                 "library": "Tree"}
    assert appstore.signature(TEXT_LOG.replace("-[TreeView load] + 112 (TreeView.m:88)", "0x102f48b74"))["frame"] \
        == {"symbol": "", "file": "", "line": None, "library": ""}
    ips = json.loads(IPS_LOG.split("\n", 1)[1])
    ips["threads"][0]["frames"][1] = {"imageIndex": 1, "imageOffset": 9000}
    found = appstore.signature(IPS_LOG.split("\n", 1)[0] + "\n" + json.dumps(ips))
    assert found["frame"]["symbol"] == "Tree + 9000"
    del ips["threads"][0]["frames"][1]["imageOffset"]
    assert appstore.signature(IPS_LOG.split("\n", 1)[0] + "\n" + json.dumps(ips))["frame"]["symbol"] == ""


def test_two_launches_of_one_unsymbolicated_crash_file_under_one_label(app, run, vendor, asc_connection):
    stamp = "2026-10-22T09:00:00+00:00"
    vendor.asc_submissions = [
        {"id": f"u{n}", "created": stamp, "build": "b3", "log": TEXT_LOG.replace(
            "0x0000000102f48b74 -[TreeView load] + 112 (TreeView.m:88)", f"{address} {base} + 297844")}
        for n, (base, address) in enumerate([("0x102000000", "0x0000000102048b74"),
                                              ("0x104c00000", "0x0000000104c48b74")])]
    vendor.asc_submissions.append({"id": "u9", "created": stamp, "build": "b3", "log": TEXT_LOG.replace(
        "-[TreeView load] + 112 (TreeView.m:88)", "0x102f48b74")})
    [crash] = tool(app, run, "appstore", "appstore.clusters", {}).json()["clusters"]
    assert crash["users"] == 2 and crash["frame"]["symbol"] == "Tree + 297844"


def test_diagnostic_logs_asked_for_as_plain_json_answer_406_and_fail_the_step(app, run, vendor, asc_connection,
                                                                            monkeypatch):
    from armature.server.vendors import appstore as asc_vendor
    _asc_world(vendor)
    monkeypatch.setattr(asc_vendor, "DIAGNOSTIC_LOGS", "application/json")
    monkeypatch.setattr("armature.server.tools.appstore.DIAGNOSTIC_LOGS", "application/json")
    response = tool(app, run, "appstore", "appstore.clusters", {})
    assert response.status_code == 502 and "HTTP 406" in response.text


def test_crashlytics_clusters_link_to_their_console_page(app, run, vendor, gcp_connection):
    vendor.bigquery = _bigquery([_row(ISSUE_ID, "40", "90", str(MICROS), str(MICROS + 5), "-[TreeView load]",
                                      "TreeView.m", "88", "Tree", "5.7.1", "30", str(MICROS + 5))])
    [cluster] = tool(app, run, "clusters", "crashlytics.clusters", {}).json()["clusters"]
    assert cluster["source"] == "crashlytics"
    assert cluster["link"] == ("https://console.firebase.google.com/project/proj-1234/crashlytics/app/"
                               f"ios:app/issues/{ISSUE_ID}")


# Complete reads: every page, or a failure.


def _labeled(n, label=LABEL):
    found = _issue(f"MEMTEMDIS-{n}")
    found["fields"]["labels"] = [label]
    return found


def test_a_label_search_reads_every_page(app, run, vendor, jira_project):
    vendor.jira_found = [_labeled(n) for n in range(1, 46)]
    found = tool(app, run, "search", "jira.search", {"labels": [LABEL]}).json()
    assert found["count"] == 45
    pages = [vendor.query(r) for r in vendor.requests]
    assert [(p.get("nextPageToken"), p["maxResults"]) for p in pages] == [(None, "20"), ("20", "20"), ("40", "20")]


def test_a_label_search_that_hits_its_limit_fails_closed(app, run, vendor, jira_project, monkeypatch):
    from armature.server.tools import jira as jira_tools
    monkeypatch.setattr(jira_tools, "SEARCH_PAGES", 2)
    vendor.jira_found = [_labeled(n) for n in range(1, 46)]
    response = tool(app, run, "search", "jira.search", {"labels": [LABEL]})
    assert response.status_code == 502 and "incomplete" in response.text


def test_many_labels_go_in_a_few_queries_and_the_answers_join(app, run, vendor, jira_project):
    labels = [f"crashlytics-x{n}" for n in range(120)]
    vendor.jira_found = [_labeled(n, label) for n, label in enumerate(labels[::10], 1)]
    found = tool(app, run, "search", "jira.search", {"labels": labels}).json()
    assert found["count"] == 12 and len(vendor.requests) == 3
    assert all(vendor.query(r)["jql"].count('"crashlytics-') <= 50 for r in vendor.requests)


def test_a_marker_search_reads_labels_only_and_can_stop_at_one(app, run, vendor, jira_project):
    vendor.jira_found = [_labeled(n, "crash-watch-ios") for n in range(1, 4)]
    assert tool(app, run, "search", "jira.search", {"labels": ["crash-watch-ios"], "created": "before_today",
                                                    "max_results": 1}).json()["count"] == 1
    assert tool(app, run, "search", "jira.search", {"labels": ["crash-watch-ios"], "created": "today"}).json() \
        == {"issues": [], "count": 0}
    first, second = (vendor.query(r) for r in vendor.requests)
    assert first["fields"] == "labels" and first["maxResults"] == "1"
    assert first["jql"] == ('project = MEMTEMDIS AND labels in ("crash-watch-ios") AND created < startOfDay() '
                            'ORDER BY created DESC')
    assert "AND created >= startOfDay()" in second["jql"]


def test_the_create_pre_check_reads_status_and_labels_only(app, run, vendor, jira_project):
    tool(app, run, "create", "jira.create", CRASH)
    assert vendor.query(vendor.requests[0])["fields"] == "status,labels"


def test_a_jira_4xx_on_create_leaves_the_label_free_and_a_5xx_or_timeout_holds_it(app, sqlite_engine, run, vendor,
                                                                                  jira_project, monkeypatch):
    real = type(vendor).__call__
    answers = iter([httpx.Response(400, json={"errors": {}}), None, httpx.Response(503), None])

    def answer(self, request):
        if request.method == "POST" and request.url.path == "/rest/api/3/issue":
            found = next(answers)
            if found is not None:
                return found
        return real(self, request)

    monkeypatch.setattr(type(vendor), "__call__", answer)
    assert tool(app, run, "create", "jira.create", CRASH).status_code == 502
    assert tool(app, run, "create", "jira.create", CRASH).json()["created"] is True
    other = {**CRASH, "labels": ["crashlytics-b2"]}
    assert tool(app, run, "create", "jira.create", other).status_code == 502
    held = tool(app, run, "create", "jira.create", other).json()
    assert held["created"] is False and "already filed today" in held["reason"]
    outcomes = [(c.outcome, (c.detail or {}).get("status")) for c in calls(sqlite_engine)]
    assert outcomes == [("refused", 400), ("ok", None), ("failed", 503), ("refused", None)]


def test_clusters_read_every_page_of_the_query(app, run, vendor, gcp_connection):
    row = _row(ISSUE_ID, "40", "90", str(MICROS), str(MICROS + 5), "-[TreeView load]", "TreeView.m", "88", "Tree",
               "5.7.1", "30", str(MICROS + 5))
    other = _row("ff11", "12", "12", str(MICROS), str(MICROS), "-[Other]", "Other.m", "1", "Tree", "5.7.1", "12",
                 str(MICROS))
    vendor.bigquery = {**_bigquery([row]), "pageToken": "p2",
                       "jobReference": {"projectId": "proj-1234", "jobId": "job_1", "location": "US"}}
    vendor.bigquery_pages = {"p2": {"jobComplete": True, "rows": [other]}}
    found = tool(app, run, "clusters", "crashlytics.clusters", {}).json()
    assert [c["issue_id"] for c in found["clusters"]] == [ISSUE_ID, "ff11"]
    [page] = [r for r in vendor.requests if r.url.path == "/bigquery/v2/projects/proj-1234/queries/job_1"]
    assert vendor.query(page)["pageToken"] == "p2" and vendor.query(page)["location"] == "US"


def test_clusters_with_more_pages_than_read_fail(app, run, vendor, gcp_connection, monkeypatch):
    monkeypatch.setattr(gcp, "PAGES_MAX", 2)
    vendor.bigquery = {**_bigquery([]), "pageToken": "p2", "jobReference": {"jobId": "job_1"}}
    vendor.bigquery_pages = {"p2": {"jobComplete": True, "rows": [], "pageToken": "p3"}}
    response = tool(app, run, "clusters", "crashlytics.clusters", {})
    assert response.status_code == 502 and "more than 2 pages" in response.text


def test_testflight_submissions_page_until_one_predates_the_window(app, run, vendor, asc_connection):
    vendor.asc_page = 2
    vendor.asc_submissions = [
        {"id": f"s{n}", "created": f"2026-10-2{2 - n}T09:00:00+00:00", "build": "b3", "log": TEXT_LOG}
        for n in range(3)] + [{"id": f"old{n}", "created": "2026-10-01T09:00:00+00:00", "build": "b3",
                                "log": TEXT_LOG} for n in range(4)]
    [tree] = tool(app, run, "appstore", "appstore.clusters", {}).json()["clusters"]
    assert tree["users"] == 3
    asked = [r for r in vendor.requests if r.url.path.endswith("/betaFeedbackCrashSubmissions")]
    assert [vendor.query(r).get("cursor") for r in asked] == [None, "2"]
    assert not any("old" in r.url.path for r in vendor.requests)


def test_a_next_link_off_the_api_is_never_followed(app, run, vendor, asc_connection, monkeypatch):
    real = vendor._appstore

    def elsewhere(request, path):
        found = real(request, path)
        if path.endswith("/betaFeedbackCrashSubmissions"):
            body = json.loads(found.content)
            body["links"] = {"next": "https://evil.example/v1/steal"}
            return httpx.Response(200, json=body)
        return found

    monkeypatch.setattr(vendor, "_appstore", elsewhere)
    response = tool(app, run, "appstore", "appstore.clusters", {})
    assert response.status_code == 502 and "next link elsewhere" in response.text
    assert {r.headers["host"] for r in vendor.requests} == {"api.appstoreconnect.apple.com"}
