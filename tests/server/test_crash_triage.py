"""crash-watch's pure decisions: which clusters to consider, which fixes to check, and which crashes to file as new
or regressed."""
from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from armature.registry.registry import ToolRegistry
from armature.server import crash_triage as triage

AS_OF = "2026-11-09T13:30:00+00:00"
REPO = "fs-eng/mobile-ios"
MARKERS = ["crash-watch", "crash-watch-ios"]


def cluster(issue_id="a1", users=40, versions=(("5.7.1", "2026-11-08T10:00:00+00:00"),)):
    return {"issue_id": issue_id, "label": f"crashlytics-{issue_id}", "title": f"-[Tree {issue_id}]", "users": users,
            "events": users * 2, "first_seen": "2026-11-02T10:00:00+00:00", "last_seen": "2026-11-08T10:00:00+00:00",
            "frame": {"symbol": f"-[Tree {issue_id}]", "file": "Tree.m", "line": 88, "library": "Tree"},
            "versions": [{"version": v, "users": users, "last_seen": seen} for v, seen in versions]}


def issue(key, issue_id="a1", category="done", resolution="Fixed", resolved="2026-10-01T10:00:00.000-0600",
          prs=((REPO, 812),)):
    return {"issue": key, "labels": [f"crashlytics-{issue_id}"], "status_category": category,
            "resolution": resolution if category == "done" else None, "resolved_at": resolved,
            "merged_prs": [{"repo": r, "number": n} for r, n in prs]}


def shipped(key, *tags, merged=True):
    return {"issue": key, "merged": merged, "pr": 812, "repo": REPO,
            "versions": [{"version": v, "tag": f"familytree_{v}", "contained": c, "tag_date": d} for v, c, d in tags]}


def decide(clusters, issues=(), fixes=(), as_of=AS_OF, seen=1, first_run_top=None, filed_today=0):
    return triage.triage(list(clusters), list(issues), list(fixes), as_of, "2026-11-02T13:30:00+00:00", "Tree iOS",
                         REPO, MARKERS, seen, first_run_top, filed_today)


def decisions(result):
    return [(d["issue_id"], d["decision"]) for d in result["decisions"]]


def test_a_crash_with_no_issue_is_new():
    result = decide([cluster("b10", users=10)])
    assert decisions(result) == [("b10", "new")]
    [action] = result["actions"]
    assert action == {**action, "kind": "new", "issue_id": "b10", "labels": ["crashlytics-b10", *MARKERS],
                      "link": "", "summary": "Tree iOS crash in -[Tree b10]"}


def test_an_open_issue_wins_over_a_resolved_one_with_the_same_label():
    result = decide([cluster("a1")], [issue("MEMTEMDIS-1"), issue("MEMTEMDIS-8", category="indeterminate")],
                    [shipped("MEMTEMDIS-1", ("5.7.1", True, "2026-10-05T12:00:00Z"))])
    assert decisions(result) == [("a1", "skip")] and result["actions"] == []


def test_an_open_issue_skips_and_a_resolution_other_than_fixed_ignores():
    result = decide([cluster("a1"), cluster("b2")],
                    [issue("MEMTEMDIS-1", "a1", category="indeterminate"),
                     issue("MEMTEMDIS-2", "b2", resolution="Won't Do")])
    assert decisions(result) == [("a1", "skip"), ("b2", "ignore")] and result["actions"] == []


def test_a_fix_with_no_merged_pull_request_is_ignored():
    result = decide([cluster("a1"), cluster("b2")], [issue("MEMTEMDIS-1", "a1"), issue("MEMTEMDIS-2", "b2")],
                    [shipped("MEMTEMDIS-1", merged=False)])
    assert decisions(result) == [("a1", "ignore"), ("b2", "ignore")]
    assert all("no merged pull request" in d["reason"] for d in result["decisions"])


def test_a_tag_holding_the_fix_that_crashed_after_it_is_a_regression_linked_to_the_old_issue():
    crash = cluster("a1", versions=(("5.7.0", "2026-11-08T10:00:00+00:00"), ("5.7.1", "2026-11-08T11:00:00+00:00")))
    result = decide([crash], [issue("MEMTEMDIS-1")],
                    [shipped("MEMTEMDIS-1", ("5.7.0", False, "2026-09-20T12:00:00Z"),
                             ("5.7.1", True, "2026-10-05T12:00:00Z"))])
    assert decisions(result) == [("a1", "regression")]
    [action] = result["actions"]
    assert action["link"] == "MEMTEMDIS-1" and action["labels"] == ["crashlytics-a1", *MARKERS]
    assert action["summary"] == "Tree iOS crash regression in -[Tree a1]"
    assert "familytree_5.7.1 holds" in action["description"] and "on 5.7.1" in action["description"]


def test_containment_is_per_crashing_version_with_no_version_ordering():
    # 5.7.1 holds the fix, but only 5.7.0 still crashes, so nothing regressed.
    crash = cluster("a1", versions=(("5.7.0", "2026-11-08T10:00:00+00:00"),))
    result = decide([crash], [issue("MEMTEMDIS-1", resolved="2026-11-01T10:00:00Z")],
                    [shipped("MEMTEMDIS-1", ("5.7.0", False, "2026-09-20T12:00:00Z"))])
    assert decisions(result) == [("a1", "wait")]


def test_a_version_with_no_tag_is_unknown_and_never_a_regression():
    result = decide([cluster("a1")], [issue("MEMTEMDIS-1", resolved="2026-11-01T10:00:00Z")],
                    [shipped("MEMTEMDIS-1", ("5.7.1", None, None))])
    assert decisions(result) == [("a1", "wait")]


def test_a_crash_from_before_the_tag_is_not_a_regression():
    crash = cluster("a1", versions=(("5.7.1", "2026-10-04T10:00:00+00:00"),))
    result = decide([crash], [issue("MEMTEMDIS-1")], [shipped("MEMTEMDIS-1", ("5.7.1", True, "2026-10-05T12:00:00Z"))])
    assert decisions(result) == [("a1", "ignore")]


@pytest.mark.parametrize("resolved,decision", [("2026-10-19T13:30:01+00:00", "wait"),
                                               ("2026-10-19T13:30:00+00:00", "ignore")])
def test_an_unshipped_fix_waits_21_days(resolved, decision):
    result = decide([cluster("a1")], [issue("MEMTEMDIS-1", resolved=resolved)],
                    [shipped("MEMTEMDIS-1", ("5.7.1", False, "2026-10-05T12:00:00Z"))])
    assert decisions(result) == [("a1", decision)]


def test_every_new_crash_is_filed_most_users_first_then_by_issue_id():
    result = decide([cluster("c3", users=40), cluster("b2", users=50), cluster("a1", users=50),
                     cluster("d4", users=60)], [issue("MEMTEMDIS-4", "d4", category="new")])
    assert [a["issue_id"] for a in result["actions"]] == ["a1", "b2", "c3"] and result["count"] == 3
    assert decisions(result) == [("d4", "skip"), ("a1", "new"), ("b2", "new"), ("c3", "new")]
    assert result["first_run"] is False


def test_a_later_run_has_no_cap():
    result = decide([cluster(f"c{n:02d}", users=100 - n) for n in range(30)])
    assert result["count"] == 30


def test_the_first_run_files_only_the_top_ten_by_users():
    result = decide([cluster(f"c{n:02d}", users=100 - n) for n in range(12)], seen=0)
    assert [a["issue_id"] for a in result["actions"]] == [f"c{n:02d}" for n in range(10)]
    assert result["first_run"] is True
    assert decisions(result)[10:] == [("c10", "later"), ("c11", "later")]
    assert "top 10" in result["decisions"][10]["reason"]


@pytest.mark.parametrize("top,filed", [(3, 3), ("", 10), (0, 10), (True, 10)])
def test_the_first_run_bound_is_a_setting_with_a_default_of_ten(top, filed):
    assert decide([cluster(f"c{n:02d}", users=100 - n) for n in range(12)], seen=0, first_run_top=top)["count"] == filed


def test_a_first_run_files_the_top_and_the_next_run_files_the_rest():
    clusters = [cluster("a1", users=50), cluster("b2", users=40), cluster("c3", users=30)]
    first = decide(clusters, seen=0, first_run_top=2)
    filed = [issue(f"MEMTEMDIS-{n}", a["issue_id"], category="new") for n, a in enumerate(first["actions"], 1)]
    second = decide(clusters, filed, seen=len(filed))
    assert [a["issue_id"] for a in first["actions"]] == ["a1", "b2"]
    assert [a["issue_id"] for a in second["actions"]] == ["c3"]


@pytest.mark.parametrize("seen,filed_today", [(None, 0), ("", 0), ("1", 0), (True, 0), (0, None), (0, "2")])
def test_a_missing_marker_count_files_nothing(seen, filed_today):
    with pytest.raises(ValueError):
        decide([cluster()], seen=seen, filed_today=filed_today)


def test_a_rerun_on_the_first_day_counts_what_it_already_filed_against_the_bound():
    clusters = [cluster(f"c{n:02d}", users=100 - n) for n in range(14)]
    filed = [issue(f"MEMTEMDIS-{n}", f"c{n:02d}", category="new") for n in range(4)]
    result = decide(clusters, filed, seen=0, filed_today=4)
    assert [a["issue_id"] for a in result["actions"]] == [f"c{n:02d}" for n in range(4, 10)]
    assert decide(clusters, filed, seen=0, filed_today=12)["count"] == 0
    assert decide(clusters, filed, seen=1, filed_today=4)["count"] == 10


def test_the_latest_resolved_issue_decides_and_its_fix_is_checked_in_this_repo_only():
    issues = [issue("MEMTEMDIS-1", resolved="2026-09-01T10:00:00Z", prs=((REPO, 700),)),
              issue("MEMTEMDIS-9", resolved="2026-10-01T10:00:00Z", prs=(("fs-eng/android-tree", 5), (REPO, 812))),
              issue("MEMTEMDIS-3", "b2", category="indeterminate"),
              issue("MEMTEMDIS-4", "c3", resolution="Duplicate")]
    crash = cluster("a1", versions=(("5.7.1", "x"), ("unknown", "x")))
    assert triage.checks([crash, cluster("b2"), cluster("c3"), cluster("d4")], issues, REPO) == [
        {"issue": "MEMTEMDIS-9", "pr": 812, "versions": ["5.7.1"]}]
    assert triage.checks([cluster("a1")], [issue("MEMTEMDIS-1", prs=())], REPO) == [
        {"issue": "MEMTEMDIS-1", "pr": None, "versions": ["5.7.1"]}]


@pytest.mark.parametrize("bad", [None, "not a list", [1, 2]])
def test_malformed_input_files_nothing(bad):
    with pytest.raises(ValueError):
        triage.triage(bad, [], [], AS_OF, seen=1)
    with pytest.raises(ValueError):
        triage.triage([cluster()], bad, [], AS_OF, seen=1)
    with pytest.raises(ValueError):
        triage.checks([cluster()], bad, REPO)


def test_as_of_must_carry_a_zone():
    with pytest.raises(ValueError):
        triage.triage([cluster()], [], [], "2026-11-09T13:30:00", seen=1)


def test_the_description_is_a_template_of_the_crash_data():
    crash = {**cluster("a1"), "source": "crashlytics", "link": "https://console.firebase.google.com/x/issues/a1"}
    [action] = decide([crash])["actions"]
    text = action["description"]
    assert text.startswith("Platform: Tree iOS (fs-eng/mobile-ios)\nSource: Firebase Crashlytics, fatal crashes")
    assert "The app crashes in -[Tree a1] at Tree.m:88." in text
    assert "Expected behavior\nThe app should not crash at -[Tree a1] (Tree.m:88)." in text
    assert "-[Tree a1]\nTree.m:88 in Tree" in text and "5.7.1: 40 users, last seen" in text
    assert "40 users from 2026-11-02T13:30:00+00:00 to 2026-11-09T13:30:00+00:00 (80 crashes)." in text
    assert "Details: https://console.firebase.google.com/x/issues/a1" in text
    assert text.endswith("Label crashlytics-a1.")


def _testflight(issue_id="f1", users=3):
    return {**cluster(issue_id, users=users), "source": "testflight", "label": f"asc-crash-{issue_id}",
            "exception": "EXC_BAD_ACCESS (SIGSEGV)", "frames": ["-[Tree f1] (Tree.m:88)", "main (main.m:9)"],
            "events": users,
            "link": "https://appstoreconnect.apple.com/apps/885982973/testflight/ios"}


def _hang(issue_id="h1", weight=12.0):
    return {"source": "hangs", "issue_id": issue_id, "label": f"asc-hang-{issue_id}", "title": "-[Tree draw]",
            "frame": {"symbol": "-[Tree draw]", "file": "Tree.m", "line": 120, "library": "Tree"},
            "frames": ["-[Tree draw] (Tree.m:120)"], "weight": weight, "users": None, "events": None,
            "first_seen": "2026-11-01T10:00:00+00:00", "last_seen": "2026-11-05T10:00:00+00:00",
            "versions": [{"version": "5.7.1", "weight": weight, "last_seen": "2026-11-05T10:00:00+00:00"}],
            "link": "https://appstoreconnect.apple.com/apps/885982973"}


def test_a_testflight_crash_names_its_submissions_exception_and_frames():
    [action] = decide([_testflight()])["actions"]
    text = action["description"]
    assert action["summary"] == "Tree iOS crash in -[Tree f1]" and action["labels"][0] == "asc-crash-f1"
    assert "Source: App Store Connect, TestFlight crash submissions" in text
    assert "Exception type: EXC_BAD_ACCESS (SIGSEGV)" in text
    assert "Top frames\n-[Tree f1] (Tree.m:88)\nmain (main.m:9)" in text
    assert "3 TestFlight crash submissions from" in text and "5.7.1: 3 TestFlight crash submissions" in text
    assert "comment" not in text.lower()


def test_a_hang_names_its_weight_and_ranks_after_crashes_with_users():
    result = decide([_hang(), cluster("a1", users=10)])
    assert [a["issue_id"] for a in result["actions"]] == ["a1", "h1"]
    hang = result["actions"][1]
    assert hang["summary"] == "Tree iOS hang in -[Tree draw]"
    assert "The app should not hang at -[Tree draw] (Tree.m:120)." in hang["description"]
    assert "carries 12% of the hang weight" in hang["description"]
    assert "5.7.1: weight 12%, build uploaded 2026-11-05T10:00:00+00:00" in hang["description"]
    launch = decide([{**_hang("l1"), "source": "launches", "label": "asc-launch-l1"}])["actions"][0]
    assert launch["summary"] == "Tree iOS slow launch in -[Tree draw]"
    assert "The app should launch without stalling at" in launch["description"]


def test_an_open_issue_dedups_only_its_own_label_across_sources():
    result = decide([cluster("a1"), _testflight("a1")], [issue("MEMTEMDIS-3", "a1", category="new")])
    assert [(d["label"], d["decision"]) for d in result["decisions"]] == [("crashlytics-a1", "skip"),
                                                                          ("asc-crash-a1", "new")]


def _source(*clusters, as_of=AS_OF):
    return {"as_of": as_of, "since": "2026-11-02T13:30:00+00:00", "clusters": list(clusters)}


def test_collect_joins_the_sources_and_keeps_the_first_of_each_label():
    first, again = cluster("a1"), {**cluster("a1"), "users": 1}
    found = triage.collect({"crashlytics": _source(first, again, {"label": None}),
                            "appstore": _source(_testflight(), as_of="2026-11-09T13:30:05+00:00"), "none": None})
    assert found["labels"] == ["crashlytics-a1", "asc-crash-f1"] and found["clusters"][0] is first
    assert (found["as_of"], found["failed"]) == (AS_OF, [])


@pytest.mark.parametrize("failed,kept", [("appstore", "crashlytics-a1"), ("crashlytics", "asc-crash-f1")])
def test_a_source_that_failed_as_a_value_is_named_and_the_other_still_counts(failed, kept):
    sources = {"crashlytics": _source(cluster("a1")), "appstore": _source(_testflight())}
    sources[failed] = {"_failed": True, "_failed_type": "ToolError", "_failed_reason": "HTTP 502 " + "x" * 900}
    found = triage.collect(sources)
    assert found["labels"] == [kept] and found["as_of"] == AS_OF
    [named] = found["failed"]
    assert (named["source"], named["type"]) == (failed, "ToolError") and len(named["reason"]) == 500


def test_an_unconnected_source_never_answers_for_the_run():
    with pytest.raises(ValueError, match="crashlytics: down"):
        triage.collect({"crashlytics": {"_failed": True, "_failed_reason": "down"},
                        "appstore": {"connected": False, "as_of": AS_OF, "clusters": []}})
    found = triage.collect({"crashlytics": _source(cluster("a1"), as_of="2026-11-09T13:30:09+00:00"),
                            "appstore": {"connected": False, "as_of": AS_OF, "since": "x", "clusters": []}})
    assert found["as_of"] == "2026-11-09T13:30:09+00:00" and found["failed"] == []


def test_check_fails_the_run_after_filing_when_a_source_failed():
    assert triage.check([]) == {"failed": []}
    with pytest.raises(ValueError, match="appstore: HTTP 503"):
        triage.check([{"source": "appstore", "reason": "HTTP 503"}])
    with pytest.raises(ValueError):
        triage.check(None)


def test_check_fails_on_a_failed_create_or_release_check_but_not_on_a_refusal():
    refused = {"issue": None, "created": False, "reason": "MEMTEMDIS-7 already tracks this crash"}
    assert triage.check([], [refused, {"issue": "MEMTEMDIS-9", "created": True}], [{"merged": True}]) == {
        "failed": []}
    with pytest.raises(ValueError, match="a create failed: HTTP 400; a create failed: HTTP 503"):
        triage.check([], [{"_fan_out_error": "HTTP 400"}, refused, {"_fan_out_error": "HTTP 503"}], [])
    with pytest.raises(ValueError, match="a release check failed: HTTP 502"):
        triage.check([], [], [{"_fan_out_error": "HTTP 502"}])


def test_a_failed_release_check_leaves_its_crash_unchecked_never_ignored():
    crash = cluster("a1")
    issues = [issue("MEMTEMDIS-1"), issue("MEMTEMDIS-2", "b2")]
    checked = [{"issue": "MEMTEMDIS-1", "pr": 812, "versions": ["5.7.1"]},
               {"issue": "MEMTEMDIS-2", "pr": None, "versions": ["5.7.1"]}]
    shipped_ = [{"_fan_out_error": "HTTP 502", "vulnerabilities": []}, shipped("MEMTEMDIS-2", merged=False)]
    result = triage.triage([crash, cluster("b2")], issues, shipped_, AS_OF, seen=1, checked=checked)
    assert decisions(result) == [("a1", "unchecked"), ("b2", "ignore")] and result["actions"] == []
    assert "release check for MEMTEMDIS-1 failed" in result["decisions"][0]["reason"]
    with pytest.raises(ValueError, match="can't be matched"):
        triage.triage([crash], issues, shipped_, AS_OF, seen=1)


def test_collect_fails_when_no_source_answered():
    with pytest.raises(ValueError, match="crashlytics: down; appstore: also down"):
        triage.collect({"crashlytics": {"_failed": True, "_failed_reason": "down"},
                        "appstore": {"_failed": True, "_failed_reason": "also down"}})


def test_the_module_registers_its_steps_as_read_only_tools():
    registry = ToolRegistry()
    triage.register(registry)
    found = asyncio.run(registry.dispatch("crash_watch_triage", {
        "clusters": [cluster("a1")], "issues": [], "shipped": [], "as_of": AS_OF, "seen": 0, "filed_today": 0,
        "markers": MARKERS}))
    assert decisions(found) == [("a1", "new")] and found["actions"][0]["labels"][1:] == MARKERS
    joined = asyncio.run(registry.dispatch("crash_watch_collect", {"crashlytics": _source(cluster("a1"))}))
    assert joined["labels"] == ["crashlytics-a1"]
    checks = asyncio.run(registry.dispatch("crash_watch_checks", {"clusters": [], "issues": [], "repo": REPO}))
    assert checks == {"checks": []}


def test_the_runner_imports_the_triage_module_without_the_server():
    code = ("import sys, armature.server.crash_triage; "
            "print(sorted(m for m in ('sqlalchemy', 'armature.server.broker', 'armature.server.migrate_ops') "
            "if m in sys.modules))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
