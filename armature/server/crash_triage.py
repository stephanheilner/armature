"""crash-watch's decisions, as pure functions a tool_call stage runs: which clusters to consider, which fixes to
check, and what to file.

They read only their arguments, so the same inputs always give the same issues to file. The runner imports this
module for the workflow's tools, so it imports nothing of the server.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from armature.registry.registry import PermissionLevel, ToolDescriptor

GRACE = timedelta(days=21)
FIRST_RUN_TOP = 10
REASON_MAX = 500
SUMMARY_MAX = 200
VERSIONS_SHOWN = 10
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SOURCES = {"crashlytics": "Firebase Crashlytics, fatal crashes",
           "testflight": "App Store Connect, TestFlight crash submissions",
           "hangs": "App Store Connect, hang diagnostics", "launches": "App Store Connect, launch diagnostics"}
KINDS = {"hangs": "hang", "launches": "slow launch"}
VERBS = {"hangs": "hangs", "launches": "stalls at launch"}
EXPECTED = {"hangs": "The app should not hang at {where}.",
            "launches": "The app should launch without stalling at {where}."}


def _when(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def _list(value: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{what} must be a list of objects.")
    return value


def _tracking(issues: list[dict[str, Any]], label: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The open issues carrying ``label``, and the one resolved last."""
    mine = [i for i in issues if label in (i.get("labels") or [])]
    open_ = [i for i in mine if i.get("status_category") != "done"]
    resolved = [i for i in mine if i.get("status_category") == "done"]
    latest = max(resolved, key=lambda i: (_when(i.get("resolved_at")) or EPOCH, i.get("issue") or "")) \
        if resolved else None
    return open_, latest


def _fix_pr(issue: dict[str, Any], repo: str) -> int | None:
    found = [p.get("number") for p in issue.get("merged_prs") or []
             if isinstance(p, dict) and str(p.get("repo") or "").lower() == repo.lower()]
    return next((n for n in reversed(found) if isinstance(n, int)), None)


def _versions(cluster: dict[str, Any]) -> list[str]:
    return [v["version"] for v in cluster.get("versions") or [] if isinstance(v, dict)
            and isinstance(v.get("version"), str) and v["version"] != "unknown"]


def collect(sources: Any) -> dict[str, Any]:
    """Every source's clusters in one list, the first of each label kept, their labels, the window, and the sources
    that failed as a value, so one failed source never stops another's filing.

    A source with no connection answers nothing, so with no connected source answering, it fails.
    """
    found: dict[str, dict[str, Any]] = {}
    window: dict[str, Any] = {}
    failed = []
    for name, value in (sources.items() if isinstance(sources, dict) else ()):
        if not isinstance(value, dict):
            continue
        if value.get("_failed"):
            failed.append({"source": name, "type": str(value.get("_failed_type") or ""),
                           "reason": str(value.get("_failed_reason") or "")[:REASON_MAX]})
            continue
        if value.get("connected") is False:
            continue
        for key in ("as_of", "since"):
            if isinstance(value.get(key), str) and key not in window:
                window[key] = value[key]
        for cluster in value.get("clusters") if isinstance(value.get("clusters"), list) else []:
            if isinstance(cluster, dict) and isinstance(cluster.get("label"), str):
                found.setdefault(cluster["label"], cluster)
    if "as_of" not in window:
        raise ValueError("No crash source answered: " + "; ".join(f"{f['source']}: {f['reason']}" for f in failed))
    return {**window, "clusters": list(found.values()), "labels": list(found), "failed": failed}


def check(failed: Any, filed: Any = None, shipped: Any = None) -> dict[str, Any]:
    """Fails the run, after everything that could file did, when a source, a release check, or a create failed.

    A create that refused on purpose, as for an open issue or a label filed today, answers without an error.
    """
    if type(failed) is not list:
        raise ValueError("failed must list the sources that failed.")
    problems = [f"a source failed: {f.get('source')}: {f.get('reason')}" for f in failed if isinstance(f, dict)]
    problems += _errors("a release check failed", shipped) + _errors("a create failed", filed)
    if problems:
        raise ValueError("Filed what it could, but " + "; ".join(problems))
    return {"failed": []}


def checks(clusters: Any, issues: Any, repo: str) -> list[dict[str, Any]]:
    """For each cluster whose label is only on resolved issues, and whose last one is Fixed: the fix to look for."""
    clusters, issues = _list(clusters, "clusters"), _list(issues, "issues")
    out = []
    for cluster in clusters:
        open_, latest = _tracking(issues, cluster.get("label") or "")
        if open_ or latest is None or latest.get("resolution") != "Fixed":
            continue
        out.append({"issue": latest.get("issue"), "pr": _fix_pr(latest, repo), "versions": _versions(cluster)})
    return out


def _regressed(cluster: dict[str, Any], shipped: dict[str, Any]) -> dict[str, Any] | None:
    """The first crashing version whose tag holds the fix and that crashed after the tag was made."""
    tags = {v.get("version"): v for v in shipped.get("versions") or [] if isinstance(v, dict)}
    for version in cluster.get("versions") or []:
        tag = tags.get(version.get("version")) if isinstance(version, dict) else None
        made, seen = _when((tag or {}).get("tag_date")), _when(version.get("last_seen") if tag else None)
        if tag and tag.get("contained") is True and made and seen and seen > made:
            return {**tag, "last_seen": version.get("last_seen")}
    return None


def _decide(cluster: dict[str, Any], issues: list[dict[str, Any]], shipped: dict[str, dict[str, Any]],
            as_of: datetime) -> dict[str, Any]:
    base = {"issue_id": cluster.get("issue_id"), "label": cluster.get("label"), "users": cluster.get("users")}
    open_, latest = _tracking(issues, cluster.get("label") or "")
    if open_:
        return {**base, "decision": "skip", "reason": f"{open_[0].get('issue')} is open", "issue": open_[0].get("issue")}
    if latest is None:
        return {**base, "decision": "new", "reason": "no issue tracks it"}
    key = latest.get("issue")
    if latest.get("resolution") != "Fixed":
        return {**base, "decision": "ignore", "reason": f"{key} was resolved {latest.get('resolution')}", "issue": key}
    fix = shipped.get(key) or {}
    if fix.get("_fan_out_error") is not None:
        return {**base, "decision": "unchecked", "reason": f"the release check for {key} failed", "issue": key}
    if fix.get("merged") is not True:
        return {**base, "decision": "ignore", "reason": f"{key} has no merged pull request", "issue": key}
    tag = _regressed(cluster, fix)
    if tag is not None:
        return {**base, "decision": "regression", "issue": key, "fix": fix, "tag": tag,
                "reason": f"{tag['tag']} holds the fix for {key} and crashed after it"}
    resolved = _when(latest.get("resolved_at"))
    if resolved is not None and as_of - resolved < GRACE:
        return {**base, "decision": "wait", "reason": f"{key}'s fix has not shipped yet", "issue": key}
    return {**base, "decision": "ignore", "reason": f"{key}'s fix never shipped to a crashing version", "issue": key}


def _where(frame: dict[str, Any]) -> str:
    return f"{frame.get('file') or 'unknown file'}:{frame.get('line') or '?'}"


def _impact(cluster: dict[str, Any], since: str, as_of: str) -> list[str]:
    source = cluster.get("source") or "crashlytics"
    if source in KINDS:
        weight = cluster.get("weight") if isinstance(cluster.get("weight"), (int, float)) else 0
        return [(f"This signature carries {weight:g}% of the {KINDS[source]} weight App Store Connect reports "
                 f"for the app's recent App Store versions."), "", "Versions"] + [
            f"{v.get('version')}: weight {v.get('weight') or 0:g}%, build uploaded {v.get('last_seen')}"
            for v in (cluster.get("versions") or [])[:VERSIONS_SHOWN] if isinstance(v, dict)]
    what = "TestFlight crash submissions" if source == "testflight" else "users"
    lines = [f"{cluster.get('users')} {what} from {since} to {as_of}"
             + (f" ({cluster.get('events')} crashes)." if source == "crashlytics" else "."), "", "Crashing versions"]
    lines += [f"{v.get('version')}: {v.get('users')} {what}, last seen {v.get('last_seen')}"
              for v in (cluster.get("versions") or [])[:VERSIONS_SHOWN] if isinstance(v, dict)]
    return lines


def _description(cluster: dict[str, Any], decision: dict[str, Any], platform: str, repo: str, since: str,
                 as_of: str) -> str:
    source = cluster.get("source") or "crashlytics"
    frame = cluster.get("frame") or {}
    symbol = frame.get("symbol") or cluster.get("title") or "unknown symbol"
    lines = [f"Platform: {platform} ({repo})", f"Source: {SOURCES.get(source, source)}", "",
             f"The app {VERBS.get(source, 'crashes')} in {symbol} at {_where(frame)}.", "",
             "Expected behavior",
             EXPECTED.get(source, "The app should not crash at {where}.").format(where=f"{symbol} ({_where(frame)})"),
             "",
             "Blamed frame", symbol, _where(frame) + (f" in {frame['library']}" if frame.get("library") else "")]
    if cluster.get("exception"):
        lines += ["", f"Exception type: {cluster['exception']}"]
    if cluster.get("frames"):
        lines += ["", "Top frames"] + [str(f) for f in cluster["frames"]]
    lines += ["", *_impact(cluster, since, as_of)]
    lines += ["", f"First seen {cluster.get('first_seen')}, last seen {cluster.get('last_seen')} in this window."]
    if decision["decision"] == "regression":
        fix, tag = decision["fix"], decision["tag"]
        lines += ["", (f"Regression of {decision['issue']}: it was resolved Fixed by {fix.get('repo')} pull request "
                       f"{fix.get('pr')}, which {tag['tag']} holds, and this happened on {tag['version']} at "
                       f"{tag['last_seen']}, after that tag.")]
    if cluster.get("link"):
        lines += ["", f"Details: {cluster['link']}"]
    lines += ["", f"Filed by crash-watch. Label {cluster.get('label')}."]
    return "\n".join(lines)


def _summary(cluster: dict[str, Any], regression: bool, platform: str) -> str:
    frame = cluster.get("frame") or {}
    symbol = " ".join(str(frame.get("symbol") or cluster.get("title") or cluster.get("issue_id")).split())
    kind = KINDS.get(cluster.get("source") or "crashlytics", "crash")
    return f"{platform} {kind}{' regression' if regression else ''} in {symbol}"[:SUMMARY_MAX]


def _rank(cluster: dict[str, Any]) -> tuple[Any, ...]:
    users = cluster.get("users") if isinstance(cluster.get("users"), int) else 0
    weight = cluster.get("weight") if isinstance(cluster.get("weight"), (int, float)) else 0
    return -users, -weight, str(cluster.get("issue_id"))


def _failed_checks(shipped: Any, checked: Any) -> dict[str, dict[str, Any]]:
    """The fixes whose release check failed, by issue, matched to ``checked`` by position as fan-out keeps order."""
    shipped = shipped if isinstance(shipped, list) else []
    failed = [n for n, s in enumerate(shipped) if isinstance(s, dict) and "_fan_out_error" in s]
    if not failed:
        return {}
    if not isinstance(checked, list) or len(checked) != len(shipped):
        raise ValueError("A release check failed and can't be matched to its issue.")
    return {checked[n]["issue"]: shipped[n] for n in failed
            if isinstance(checked[n], dict) and isinstance(checked[n].get("issue"), str)}


def _errors(stage: str, value: Any) -> list[str]:
    return [f"{stage}: {item['_fan_out_error']}" for item in (value if isinstance(value, list) else [])
            if isinstance(item, dict) and item.get("_fan_out_error") is not None]


def triage(clusters: Any, issues: Any, shipped: Any, as_of: str, since: str = "", platform: str = "",
           repo: str = "", markers: Any = (), seen: Any = None, first_run_top: Any = None,
           filed_today: Any = 0, checked: Any = None) -> dict[str, Any]:
    """Every cluster's decision, and each new or regressed one to file, most users first.

    ``seen`` counts the issues that carried the platform's marker before today. With none, today is the platform's
    first day, and only the ``first_run_top`` most-used are filed, less the ``filed_today`` a failed run already
    filed, so a rerun keeps the bound.
    """
    clusters, issues = _list(clusters, "clusters"), _list(issues, "issues")
    now = _when(as_of)
    if now is None:
        raise ValueError("as_of must be an ISO time with a zone.")
    if type(seen) is not int or type(filed_today) is not int:
        raise ValueError("seen and filed_today must count the issues with the marker.")
    limit = first_run_top if isinstance(first_run_top, int) and not isinstance(first_run_top, bool) \
        and first_run_top > 0 else FIRST_RUN_TOP
    labels = [m for m in markers if isinstance(m, str)] if isinstance(markers, list) else []
    fixes = {s["issue"]: s for s in (shipped or []) if isinstance(s, dict) and isinstance(s.get("issue"), str)}
    fixes.update(_failed_checks(shipped, checked))
    ranked = sorted(clusters, key=_rank)
    decisions = [_decide(c, issues, fixes, now) for c in ranked]
    actions = []
    for cluster, decision in zip(ranked, decisions):
        if decision["decision"] not in ("new", "regression"):
            continue
        if not seen and len(actions) >= limit - filed_today:
            decision.update(decision="later", reason=f"the first run files only the top {limit}")
            continue
        regression = decision["decision"] == "regression"
        actions.append({"kind": decision["decision"], "issue_id": cluster.get("issue_id"),
                        "labels": [cluster.get("label"), *labels], "link": decision["issue"] if regression else "",
                        "summary": _summary(cluster, regression, platform),
                        "description": _description(cluster, decision, platform, repo, since, as_of)})
    shown = [{k: v for k, v in d.items() if k not in ("fix", "tag")} for d in decisions]
    return {"as_of": as_of, "actions": actions, "count": len(actions), "first_run": not seen, "decisions": shown}


def register(registry: Any) -> None:
    async def run_checks(args: dict[str, Any]) -> dict[str, Any]:
        return {"checks": checks(args.get("clusters"), args.get("issues"), str(args.get("repo") or ""))}

    async def run_collect(args: dict[str, Any]) -> dict[str, Any]:
        return collect({"crashlytics": args.get("crashlytics"), "appstore": args.get("appstore")})

    async def run_triage(args: dict[str, Any]) -> dict[str, Any]:
        return triage(args.get("clusters"), args.get("issues"), args.get("shipped"), str(args.get("as_of") or ""),
                      str(args.get("since") or ""), str(args.get("platform") or ""), str(args.get("repo") or ""),
                      args.get("markers"), args.get("seen"), args.get("first_run_top"), args.get("filed_today"),
                      args.get("checked"))

    registry.register(ToolDescriptor(name="crash_watch_collect", permission=PermissionLevel.READ_ONLY,
                                     handler=run_collect, description="The clusters crash-watch considers."))
    async def run_check(args: dict[str, Any]) -> dict[str, Any]:
        return check(args.get("failed"), args.get("filed"), args.get("shipped"))

    registry.register(ToolDescriptor(name="crash_watch_check", permission=PermissionLevel.READ_ONLY,
                                     handler=run_check, description="Fails the run when a crash source failed."))
    registry.register(ToolDescriptor(name="crash_watch_checks", permission=PermissionLevel.READ_ONLY,
                                     handler=run_checks, description="The fixes crash-watch checks for release."))
    registry.register(ToolDescriptor(name="crash_watch_triage", permission=PermissionLevel.READ_ONLY,
                                     handler=run_triage, description="The crashes crash-watch files."))
