"""crash-watch imported for mobile-ios and android-tree: a disabled daily schedule, the Jira settings it files with,
and runs that file backlog Defects from fake Crashlytics, App Store Connect, Jira, and GitHub answers."""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import insert, select

from armature.server.db import new_id
from armature.server.db.schema import projects, settings, teams, triggers, workflows
from armature.server.migrate_ops import MigrateError, import_ops
from armature.server.vendors import gcp
from armature.server.vendors import github as github_vendor
from tests.server import ops_harness
from tests.server.tool_support import Vendors

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
MERGE = "c" * 40
COLUMNS = [("issue_id", "STRING"), ("users", "INTEGER"), ("events", "INTEGER"), ("first_seen", "TIMESTAMP"),
           ("last_seen", "TIMESTAMP"), ("symbol", "STRING"), ("file", "STRING"), ("line", "INTEGER"),
           ("library", "STRING"), ("version", "STRING"), ("version_users", "INTEGER"),
           ("version_last_seen", "TIMESTAMP")]
SEEN = "2026-11-08T10:00:00+00:00"


@pytest.fixture
def fs(sqlite_engine):
    team, ios, android, api = new_id(), new_id(), new_id(), new_id()
    with sqlite_engine.begin() as conn:
        conn.execute(insert(teams).values(id=team, name="FamilySearch", slug="familysearch", created_at=NOW))
        conn.execute(insert(projects).values([
            {"id": ios, "team_id": team, "name": "mobile-ios", "repo": "fs-eng/mobile-ios", "created_at": NOW},
            {"id": android, "team_id": team, "name": "android-tree", "repo": "fs-eng/android-tree", "created_at": NOW},
            {"id": api, "team_id": team, "name": "mobile-api", "repo": "fs-eng/mobile-api-nodejs", "created_at": NOW}]))
        notes = {}
        for project in (ios, android):
            _, notes[project] = import_ops(conn, "crash-watch", team_id=team, project_id=project, now=NOW)
        found = dict(conn.execute(select(workflows.c.project_id, workflows.c.id)).all())
    return {"team": team, "ios": ios, "android": android, "api": api, "workflows": found, "notes": notes}


def _settings(conn, project):
    return dict(conn.execute(select(settings.c.key, settings.c.value).where(settings.c.scope == project)).all())


def test_each_platform_gets_a_disabled_daily_schedule_and_its_jira_component(sqlite_engine, fs):
    with sqlite_engine.connect() as conn:
        found = {t.config["project_id"]: t for t in conn.execute(select(triggers)).all()}
        ios, android = _settings(conn, fs["ios"]), _settings(conn, fs["android"])
    for trigger in found.values():
        assert trigger.kind == "schedule" and not trigger.enabled
        assert (trigger.config["cron"], trigger.config["timezone"]) == ("30 6 * * *", "America/Denver")
    assert found[fs["ios"]].config["inputs"] == {"first_run_top": 10, "asc_min_submissions": 1,
                                                 "asc_min_weight": 5}
    assert found[fs["android"]].config["inputs"] == {"first_run_top": 10}
    assert ios == {"jira.components": ["Mobile iOS"]} and android == {"jira.components": ["Android"]}
    ios_notes, android_notes = fs["notes"][fs["ios"]], fs["notes"][fs["android"]]
    assert any("org_familysearch_tree_IOS" in n for n in ios_notes)
    assert any("org_familysearch_mobile_ANDROID" in n for n in android_notes)
    assert any("App Store Connect" in n for n in ios_notes)
    assert not any("App Store Connect" in n for n in android_notes)
    assert any("unassigned and in no sprint" in n for n in ios_notes)


def test_crash_watch_runs_only_on_the_two_tree_apps(sqlite_engine, fs):
    with sqlite_engine.begin() as conn, pytest.raises(MigrateError, match="fs-eng/mobile-ios and fs-eng/android-tree"):
        import_ops(conn, "crash-watch", team_id=fs["team"], project_id=fs["api"], now=NOW)


def test_a_second_import_changes_nothing(sqlite_engine, fs):
    with sqlite_engine.begin() as conn:
        for project in (fs["ios"], fs["android"]):
            changes, _ = import_ops(conn, "crash-watch", team_id=fs["team"], project_id=project, now=NOW)
            assert {c.action for c in changes} == {"unchanged"}


def _micros(text: str) -> str:
    return str(int(datetime.fromisoformat(text).timestamp() * 1_000_000))


def _row(issue_id, users, symbol, version="5.7.1", seen=SEEN):
    values = [issue_id, str(users), str(users * 2), _micros("2026-11-02T10:00:00+00:00"), _micros(seen), symbol,
              "Tree.m", "88", "Tree", version, str(users), _micros(seen)]
    return {"f": [{"v": v} for v in values]}


def _issue(key, label, category, resolution=None, resolved=None, comment=None):
    comments = [{"author": {"accountId": ops_harness.JIRA_ACCOUNT}, "body": {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": comment}]}]}}] if comment else []
    return {"key": key, "fields": {"labels": label if isinstance(label, list) else [label],
                                   "status": {"statusCategory": {"key": category}},
                                   "resolution": {"name": resolution} if resolution else None,
                                   "resolutiondate": resolved, "comment": {"comments": comments}}}


def _vendor(rows, found=()):
    vendor = Vendors()
    vendor.bigquery = {"jobComplete": True, "schema": {"fields": [{"name": n, "type": t} for n, t in COLUMNS]},
                       "rows": rows}
    vendor.jira_found = list(found)
    return vendor


@pytest.fixture
def stubs(monkeypatch):
    monkeypatch.setattr(gcp, "token", lambda creds, now, http: "ya29.test")
    monkeypatch.setattr(github_vendor, "_tokens", {})
    monkeypatch.setattr(github_vendor, "run_gh", lambda host: "gho_" + "c" * 36)


def _creates(replay):
    return [c["params"] for c in replay.calls if c["tool"] == "jira.create"]


def test_a_later_day_files_the_regression_and_every_new_crash_to_the_backlog(sqlite_engine, fs, tmp_path,
                                                                              monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]"), _row("b2", 40, "-[Memories open]"),
                      _row("c3", 30, "-[Search run]"), _row("d4", 60, "-[Photos show]")], [
        _issue("MEMTEMDIS-1", "crashlytics-a1", "done", "Fixed", "2026-10-01T10:00:00.000-0600",
               "Merged fs-eng/mobile-ios#812 by stephan."),
        _issue("MEMTEMDIS-4", ["crashlytics-d4", "crash-watch", "crash-watch-ios"], "indeterminate")])
    vendor.fix_prs = {812: {"number": 812, "merged": True, "merge_commit_sha": MERGE,
                            "head": {"ref": "armature/MEMTEMDIS-1"}, "merged_at": "2026-09-30T10:00:00Z"}}
    vendor.tags = {"familytree_5.7.1": {"behind_by": 0, "date": "2026-10-05T12:00:00Z"}}
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert Counter(c["tool"] for c in replay.calls) == Counter({
        "crashlytics.clusters": 1, "appstore.clusters": 1, "jira.search": 3, "github.release-contains": 1,
        "jira.create": 3})
    searches = [c["params"] for c in replay.calls if c["tool"] == "jira.search"]
    assert {"labels": ["crash-watch-ios"], "created": "before_today", "max_results": 1} in searches
    assert {"labels": ["crash-watch-ios"], "created": "today"} in searches
    assert {"labels": ["crashlytics-a1", "crashlytics-b2", "crashlytics-c3", "crashlytics-d4"]} in searches
    contains = next(c for c in replay.calls if c["tool"] == "github.release-contains")
    assert contains["params"] == {"repo": "fs-eng/mobile-ios", "pr": 812, "issue": "MEMTEMDIS-1",
                                  "versions": ["5.7.1"], "tag_prefix": "familytree_"}
    creates = sorted(_creates(replay), key=lambda p: p["labels"][0])
    markers = ["crash-watch", "crash-watch-ios"]
    assert [(p["labels"], p["link"], p["summary"]) for p in creates] == [
        (["crashlytics-a1", *markers], "MEMTEMDIS-1", "Tree iOS crash regression in -[Tree load]"),
        (["crashlytics-b2", *markers], "", "Tree iOS crash in -[Memories open]"),
        (["crashlytics-c3", *markers], "", "Tree iOS crash in -[Search run]")]
    assert all(p["type"] == "Defect" and "assign_to_me" not in p for p in creates)
    assert "Platform: Tree iOS (fs-eng/mobile-ios)" in creates[1]["description"]
    assert "The app should not crash at -[Memories open] (Tree.m:88)." in creates[1]["description"]
    made = [e for e in replay.effects if e.get("op") == "create"]
    assert [e["project"] for e in made] == ["MEMTEMDIS"] * 3 and replay.sessions == []
    assert not [e for e in replay.effects if e.get("vendor") == "other"]


def test_the_first_run_files_only_the_top_ten(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row(f"c{n:02d}", 100 - n, f"-[Crash c{n:02d}]") for n in range(12)])
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert sorted(p["labels"][0] for p in _creates(replay)) == [f"crashlytics-c{n:02d}" for n in range(10)]


def _today(key, label):
    found = _issue(key, [label, "crash-watch", "crash-watch-ios"], "new")
    found["fields"]["today"] = True
    return found


def test_a_rerun_on_the_first_day_keeps_the_top_ten_bound(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row(f"c{n:02d}", 100 - n, f"-[Crash c{n:02d}]") for n in range(14)],
                     [_today(f"MEMTEMDIS-{n}", f"crashlytics-c{n:02d}") for n in range(4)])
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert sorted(p["labels"][0] for p in _creates(replay)) == [f"crashlytics-c{n:02d}" for n in range(4, 10)]


def test_a_marker_from_an_earlier_day_lifts_the_bound(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row(f"c{n:02d}", 100 - n, f"-[Crash c{n:02d}]") for n in range(14)],
                     [_today(f"MEMTEMDIS-{n}", f"crashlytics-c{n:02d}") for n in range(4)]
                     + [_issue("MEMTEMDIS-90", ["crashlytics-old", "crash-watch-ios"], "done", "Fixed")])
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert len(_creates(replay)) == 10


def test_the_schedules_first_run_top_input_sets_the_bound(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row(f"c{n:02d}", 100 - n, f"-[Crash c{n:02d}]") for n in range(12)])
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {"first_run_top": 3}, tmp_path,
                                    monkeypatch, vendor=vendor)
    assert len(_creates(replay)) == 3


def test_android_files_from_crashlytics_alone_with_bare_tags(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "org.familysearch.mobile.TreeFragment.load", "5.5.0"),
                      _row("b2", 20, "org.familysearch.mobile.Memories.open", "5.5.1-RC1")], [
        _issue("MEMTEMDIS-1", "crashlytics-a1", "done", "Fixed", "2026-10-01T10:00:00.000-0600",
               "Merged fs-eng/android-tree#90 by stephan."),
        _issue("MEMTEMDIS-2", ["crashlytics-zz", "crash-watch", "crash-watch-android"], "indeterminate")])
    vendor.fix_prs = {90: {"number": 90, "merged": True, "merge_commit_sha": MERGE,
                           "head": {"ref": "armature/MEMTEMDIS-1"}, "merged_at": "2026-09-30T10:00:00Z"}}
    vendor.tags = {"5.5.0": {"behind_by": 0, "date": "2026-10-05T12:00:00Z"}}
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["android"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert "appstore.clusters" not in {c["tool"] for c in replay.calls}
    markers = [c["params"]["labels"] for c in replay.calls if c["tool"] == "jira.search"
               and c["params"].get("created")]
    assert markers == [["crash-watch-android"]] * 2
    contains = next(c for c in replay.calls if c["tool"] == "github.release-contains")
    assert contains["params"] == {"repo": "fs-eng/android-tree", "pr": 90, "issue": "MEMTEMDIS-1",
                                  "versions": ["5.5.0"], "tag_prefix": ""}
    assert any(r.url.path.endswith(f"/compare/{MERGE}...5.5.0") for r in vendor.requests)
    creates = sorted(_creates(replay), key=lambda p: p["labels"][0])
    assert [(p["labels"], p["summary"]) for p in creates] == [
        (["crashlytics-a1", "crash-watch", "crash-watch-android"],
         "Tree Android crash regression in org.familysearch.mobile.TreeFragment.load"),
        (["crashlytics-b2", "crash-watch", "crash-watch-android"],
         "Tree Android crash in org.familysearch.mobile.Memories.open")]
    assert "Platform: Tree Android (fs-eng/android-tree)" in creates[0]["description"]


def test_with_an_appstore_connection_testflight_crashes_file_beside_crashlytics(sqlite_engine, fs, tmp_path,
                                                                                monkeypatch, stubs):
    from tests.server.test_crash_tools import TEXT_LOG
    key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    monkeypatch.setitem(ops_harness.CONNECTIONS, "appstore", (
        {"private_key_p8": key},
        {"key_id": "J78K7PW67R", "issuer_id": "69a6de70-0000-47e3-e053-5b8c7c11a4d1", "app_id": "885982973"}))
    vendor = _vendor([_row("a1", 50, "-[Tree load]")], [
        _issue("MEMTEMDIS-4", ["crashlytics-zz", "crash-watch-ios"], "indeterminate")])
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    vendor.asc_builds = [{"id": "b1", "version": "5.7.1", "uploaded": stamp}]
    vendor.asc_submissions = [{"id": f"s{n}", "created": stamp, "build": "b1", "log": TEXT_LOG} for n in range(2)]
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=vendor)
    creates = _creates(replay)
    sources = sorted(p["labels"][0].split("-")[0] for p in creates)
    assert sources == ["asc", "crashlytics"]
    testflight = next(p for p in creates if p["labels"][0].startswith("asc-crash-"))
    assert testflight["summary"] == "Tree iOS crash in -[TreeView load]"
    assert "2 TestFlight crash submissions" in testflight["description"]
    assert "Incident Identifier" not in testflight["description"]


def _with_appstore(monkeypatch, vendor):
    from tests.server.test_crash_tools import TEXT_LOG
    key = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    monkeypatch.setitem(ops_harness.CONNECTIONS, "appstore", (
        {"private_key_p8": key},
        {"key_id": "J78K7PW67R", "issuer_id": "69a6de70-0000-47e3-e053-5b8c7c11a4d1", "app_id": "885982973"}))
    stamp = datetime.now(UTC).replace(microsecond=0).isoformat()
    vendor.asc_builds = [{"id": "b1", "version": "5.7.1", "uploaded": stamp}]
    vendor.asc_submissions = [{"id": "s1", "created": stamp, "build": "b1", "log": TEXT_LOG}]


@pytest.mark.parametrize("how", ["http", "timeout"])
def test_a_failed_appstore_read_still_files_crashlytics_then_fails_the_run(sqlite_engine, fs, tmp_path, monkeypatch,
                                                                           stubs, how):
    vendor = _vendor([_row("a1", 50, "-[Tree load]")], [_issue("MEMTEMDIS-4", "crash-watch-ios", "indeterminate")])
    _with_appstore(monkeypatch, vendor)
    real = type(vendor).__call__

    def answer(self, request):
        if request.headers.get("host") == "api.appstoreconnect.apple.com":
            if how == "timeout":
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(503)
        return real(self, request)

    monkeypatch.setattr(type(vendor), "__call__", answer)
    replay = ops_harness.Replay()
    reason = "could not be reached" if how == "timeout" else "HTTP 503"
    with pytest.raises(Exception, match=f"a source failed: appstore: .*{reason}"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch, vendor=vendor,
                               out=replay)
    assert [p["labels"][0] for p in _creates(replay)] == ["crashlytics-a1"]


def test_a_failed_crashlytics_read_on_ios_still_files_testflight_crashes_then_fails_the_run(
        sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]")], [_issue("MEMTEMDIS-4", "crash-watch-ios", "indeterminate")])
    _with_appstore(monkeypatch, vendor)
    vendor.fail = ("/queries",)
    replay = ops_harness.Replay()
    with pytest.raises(Exception, match="a source failed: crashlytics: .*HTTP 502"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch, vendor=vendor,
                               out=replay)
    [created] = _creates(replay)
    assert created["labels"][0].startswith("asc-crash-")


def _creates_answer(monkeypatch, vendor, answers):
    """Jira's answer to each issue POST in turn: a status code, or None to create it."""
    real, left = type(vendor).__call__, iter(answers)

    def answer(self, request):
        if request.method == "POST" and request.url.path == "/rest/api/3/issue":
            status = next(left)
            if status is not None:
                return httpx.Response(status, json={"errors": {}})
        return real(self, request)

    monkeypatch.setattr(type(vendor), "__call__", answer)


def test_when_every_create_fails_the_run_fails(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]"), _row("b2", 40, "-[Memories open]")],
                     [_issue("MEMTEMDIS-4", "crash-watch-android", "indeterminate")])
    _creates_answer(monkeypatch, vendor, [400, 400])
    replay = ops_harness.Replay()
    with pytest.raises(Exception, match="a create failed: .*HTTP 400.*a create failed: .*HTTP 400"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["android"]], {}, tmp_path, monkeypatch,
                               vendor=vendor, out=replay)
    assert len(_creates(replay)) == 2 and not [e for e in ops_harness._effects(vendor, []) if e["op"] == "create"]


def test_one_failed_create_files_the_others_and_fails_the_run(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]"), _row("b2", 40, "-[Memories open]")],
                     [_issue("MEMTEMDIS-4", "crash-watch-android", "indeterminate")])
    _creates_answer(monkeypatch, vendor, [None, 503])
    with pytest.raises(Exception, match="a create failed: .*HTTP 503"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["android"]], {}, tmp_path, monkeypatch,
                               vendor=vendor)
    assert len([e for e in ops_harness._effects(vendor, []) if e["op"] == "create"]) == 1


def test_a_failed_release_check_fails_the_run_and_neither_files_nor_ignores_that_crash(sqlite_engine, fs, tmp_path,
                                                                                       monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]")], [
        _issue("MEMTEMDIS-1", "crashlytics-a1", "done", "Fixed", "2026-10-01T10:00:00.000-0600",
               "Merged fs-eng/mobile-ios#812 by stephan."),
        _issue("MEMTEMDIS-4", "crash-watch-ios", "indeterminate")])
    vendor.fail = ("/pulls/812",)
    replay = ops_harness.Replay()
    with pytest.raises(Exception, match="a release check failed: .*HTTP 502"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch, vendor=vendor,
                               out=replay)
    assert [c["tool"] for c in replay.calls].count("github.release-contains") == 1 and _creates(replay) == []


def test_on_ios_without_an_appstore_connection_a_failed_crashlytics_read_fails_the_run(sqlite_engine, fs, tmp_path,
                                                                                       monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]")])
    vendor.fail = ("/queries",)
    replay = ops_harness.Replay()
    with pytest.raises(Exception, match="No crash source answered: crashlytics: .*HTTP 502"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch, vendor=vendor,
                               out=replay)
    assert _creates(replay) == []


def test_on_android_a_failed_crashlytics_read_fails_the_run(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    vendor = _vendor([_row("a1", 50, "-[Tree load]")])
    vendor.fail = ("/queries",)
    with pytest.raises(Exception, match="502"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["android"]], {}, tmp_path, monkeypatch,
                               vendor=vendor)


def test_the_rendered_bodies_pin_every_source_limit(fs):
    from ruamel.yaml import YAML

    from armature.server.migrate_ops import crash_watch
    for repo, sources in (("fs-eng/mobile-ios", {"clusters", "appstore"}), ("fs-eng/android-tree", {"clusters"})):
        stages = {s["id"]: s for s in YAML(typ="safe").load(crash_watch.body(repo))["stages"]}
        assert stages["clusters"]["with"] == {"days": 7, "min_users": 10}
        assert {k for k, s in stages.items() if s.get("fail_as_value")} == (sources if len(sources) > 1 else set())
        if "appstore" in sources:
            assert stages["appstore"]["with"] == {
                "days": 7, "min_submissions": "{{ asc_min_submissions | default(1, true) | int }}",
                "min_weight": "{{ asc_min_weight | default(5, true) | int }}"}
        assert "max_results" not in stages["issues"]["with"] and "max_results" not in stages["today"]["with"]
        assert stages["seen"]["with"]["max_results"] == 1
        assert "partition_source" in stages["file"] and stages["check"]["depends_on"] == ["file"]


def test_a_quiet_day_files_nothing(sqlite_engine, fs, tmp_path, monkeypatch, stubs):
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch,
                                    vendor=_vendor([]))
    assert Counter(c["tool"] for c in replay.calls) == Counter({"crashlytics.clusters": 1, "appstore.clusters": 1,
                                                                "jira.search": 3})
    assert replay.effects == []


def test_a_failed_appstore_read_fails_the_run_even_when_crashlytics_has_nothing_to_file(sqlite_engine, fs, tmp_path,
                                                                                        monkeypatch, stubs):
    vendor = _vendor([], [_issue("MEMTEMDIS-4", "crash-watch-ios", "indeterminate")])
    _with_appstore(monkeypatch, vendor)
    real = type(vendor).__call__

    def answer(self, request):
        if request.headers.get("host") == "api.appstoreconnect.apple.com":
            return httpx.Response(503)
        return real(self, request)

    monkeypatch.setattr(type(vendor), "__call__", answer)
    replay = ops_harness.Replay()
    with pytest.raises(Exception, match="a source failed: appstore: .*HTTP 503"):
        ops_harness.run_stored(sqlite_engine, fs["workflows"][fs["ios"]], {}, tmp_path, monkeypatch, vendor=vendor,
                               out=replay)
    assert _creates(replay) == []


@pytest.mark.parametrize("platform", ["ios", "android"])
def test_schedule_inputs_given_as_strings_reach_every_stage_as_numbers(sqlite_engine, fs, tmp_path, monkeypatch,
                                                                       stubs, platform):
    vendor = _vendor([_row(f"c{n:02d}", 100 - n, f"-[Crash c{n:02d}]") for n in range(12)])
    inputs = {"first_run_top": "3"}
    if platform == "ios":
        _with_appstore(monkeypatch, vendor)
        inputs.update(asc_min_submissions="1", asc_min_weight="5")
    replay = ops_harness.run_stored(sqlite_engine, fs["workflows"][fs[platform]], inputs, tmp_path, monkeypatch,
                                    vendor=vendor)
    assert len(_creates(replay)) == 3
    if platform == "ios":
        assert replay.outputs["found"]["failed"] == []
        [asked] = [c["params"] for c in replay.calls if c["tool"] == "appstore.clusters"]
        assert asked == {"days": 7, "min_submissions": 1, "min_weight": 5}
