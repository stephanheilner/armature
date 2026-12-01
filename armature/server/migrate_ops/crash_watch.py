"""crash-watch: each morning, the Tree iOS or Tree Android app's new or regressed crashes become MEMTEMDIS Defects.

Every crash goes in the backlog, unassigned and in no sprint, so bug-triage's poll picks it up and routes it. The
sources are Crashlytics' fatal crashes and, for iOS, App Store Connect's TestFlight crash submissions and hang and
launch diagnostics. A crash with an open issue is left alone. One whose issue was resolved Fixed is filed again,
linked to the old issue, only when a release tag holding the fix crashed after the tag. A platform's first run files
only its top crashes. The decisions are armature.server.crash_triage's pure functions and the description is a
template, so no model sees crash data.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from armature.server.migrate_ops import MigrateError, Poll, Rows

CRON = "30 6 * * *"
TIMEZONE = "America/Denver"
DAYS = 7
MIN_USERS = 10
INPUTS = {"first_run_top": 10}
ASC_INPUTS = {"asc_min_submissions": 1, "asc_min_weight": 5}


@dataclass(frozen=True)
class Platform:
    key: str
    name: str
    component: str
    table: str
    tag_prefix: str
    appstore: bool


PLATFORMS = {
    "fs-eng/mobile-ios": Platform("ios", "Tree iOS", "Mobile iOS", "org_familysearch_tree_IOS", "familytree_", True),
    "fs-eng/android-tree": Platform("android", "Tree Android", "Android", "org_familysearch_mobile_ANDROID", "",
                                    False),
}

APPSTORE = f"""
  - id: appstore
    adapter: appstore/clusters
    fail_as_value: true
    with:
      days: {DAYS}
      min_submissions: "{{{{ asc_min_submissions | default({ASC_INPUTS['asc_min_submissions']}, true) | int }}}}"
      min_weight: "{{{{ asc_min_weight | default({ASC_INPUTS['asc_min_weight']}, true) | int }}}}"
    depends_on: []
"""


def body(repo: str) -> str:
    platform = PLATFORMS[repo]
    inputs = [*INPUTS, *(ASC_INPUTS if platform.appstore else ())]
    sources = "Crashlytics and App Store Connect" if platform.appstore else "Crashlytics"
    appstore_arg = '        appstore: "{{ appstore }}"\n' if platform.appstore else ""
    # With two sources, either one failing leaves the other to file.
    fallible = "    fail_as_value: true\n" if platform.appstore else ""
    return f"""\
name: crash-watch
version: "1.0"
description: "File every new or regressed {platform.name} crash of the last week from {sources} as a backlog Defect."
tools:
  - module: armature.server.crash_triage
contracts:
  inputs:
{"".join(f"    - name: {name}{chr(10)}" for name in inputs)}  timeout_hours: 0.5
stages:
  - id: clusters
    adapter: crashlytics/clusters
{fallible}    with: {{days: {DAYS}, min_users: {MIN_USERS}}}
    depends_on: []
{APPSTORE if platform.appstore else ""}
  - id: found
    tool_call:
      name: crash_watch_collect
      args:
        crashlytics: "{{{{ clusters }}}}"
{appstore_arg}    depends_on: [clusters{", appstore" if platform.appstore else ""}]

  - id: issues
    adapter: jira/search
    with:
      labels: "{{{{ found.labels }}}}"
    depends_on: [found]

  - id: seen
    adapter: jira/search
    with:
      labels: [crash-watch-{platform.key}]
      created: before_today
      max_results: 1
    depends_on: []

  - id: today
    adapter: jira/search
    with:
      labels: [crash-watch-{platform.key}]
      created: today
    depends_on: []

  - id: fixed
    tool_call:
      name: crash_watch_checks
      args:
        clusters: "{{{{ found.clusters }}}}"
        issues: "{{{{ issues.issues }}}}"
        repo: {repo}
    depends_on: [issues]

  - id: shipped
    adapter: github/release-contains
    fan_out: 5
    fan_in: list
    partition_source: "{{{{ fixed.checks }}}}"
    partition_key: check
    with:
      repo: {repo}
      pr: "{{{{ check.pr }}}}"
      issue: "{{{{ check.issue }}}}"
      versions: "{{{{ check.versions }}}}"
      tag_prefix: "{platform.tag_prefix}"
    depends_on: [fixed]

  - id: triage
    tool_call:
      name: crash_watch_triage
      args:
        clusters: "{{{{ found.clusters }}}}"
        issues: "{{{{ issues.issues }}}}"
        shipped: "{{{{ shipped }}}}"
        as_of: "{{{{ found.as_of }}}}"
        since: "{{{{ found.since }}}}"
        platform: {platform.name}
        repo: {repo}
        markers: [crash-watch, crash-watch-{platform.key}]
        seen: "{{{{ seen.count }}}}"
        filed_today: "{{{{ today.count }}}}"
        checked: "{{{{ fixed.checks }}}}"
        first_run_top: "{{{{ first_run_top | default({INPUTS['first_run_top']}, true) | int }}}}"
    depends_on: [shipped, seen, today]

  - id: file
    adapter: jira/create
    fan_out: 5
    fan_in: list
    partition_source: "{{{{ triage.actions }}}}"
    partition_key: action
    with:
      type: Defect
      summary: "{{{{ action.summary }}}}"
      description: "{{{{ action.description }}}}"
      labels: "{{{{ action.labels }}}}"
      link: "{{{{ action.link }}}}"
    depends_on: [triage]

  - id: check
    tool_call:
      name: crash_watch_check
      args:
        failed: "{{{{ found.failed }}}}"
        shipped: "{{{{ shipped }}}}"
        filed: "{{{{ file }}}}"
    depends_on: [file]
"""


def _notes(repo: str, platform: Platform) -> tuple[str, ...]:
    notes = [
        ("Before enabling the schedule, add a GCP connection on this project with the crash-watch service account's "
         "JSON key and the Crashlytics export's project_id, dataset (firebase_crashlytics), and daily table "
         f"({platform.table}), then Verify it."),
        ("The jira.project setting (MEMTEMDIS) must name the Jira project, on the team or this project. This import "
         f"sets jira.components to {platform.component}, which applies only to a jira.create with a crash label, so "
         "other workflows' issues in this project go out as before."),
        ("Issues are unassigned and in no sprint, so bug-triage's poll picks them up and routes them to "
         f"{repo}. Each carries the crash-watch and crash-watch-{platform.key} labels."),
        (f"On the first day, while no issue from an earlier day has the crash-watch-{platform.key} label, runs file "
         f"only the {INPUTS['first_run_top']} crashes with the most users, counting what a failed run filed that "
         "day. Change first_run_top in the schedule's inputs to change that. Later days file every new or regressed "
         "crash."),
    ]
    if platform.appstore:
        notes.append("For TestFlight crashes and hang and launch diagnostics, add an App Store Connect connection on "
                     "this project with an API key's key_id, issuer_id, and .p8 private key, and app_id 885982973, "
                     "then Verify it. Without one, the appstore stage reads nothing and Crashlytics still files. "
                     "If either source fails, the other still files and the run ends failed. "
                     "asc_min_submissions and asc_min_weight in the schedule's inputs set its thresholds.")
    notes.append("The schedule starts disabled. Enable it on the Triggers page after a dry run.")
    return tuple(notes)


def rows(setting: Callable[[str], Any], project: Any = None) -> Rows:
    repo = (getattr(project, "repo", None) or "").lower()
    platform = PLATFORMS.get(repo)
    if platform is None:
        raise MigrateError(f"crash-watch runs only on {' and '.join(PLATFORMS)}, not {repo or 'this project'}.")
    config = {"name": f"Daily crash watch of {repo}", "cron": CRON, "timezone": TIMEZONE,
              "inputs": {**INPUTS, **(ASC_INPUTS if platform.appstore else {})}, "project_id": project.id}
    return Rows(name="crash-watch", kind="other", body=body(repo), polls=(Poll("schedule", config),),
                settings={"jira.components": [platform.component]}, notes=_notes(repo, platform))
