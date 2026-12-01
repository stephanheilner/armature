"""App Store Connect tools: TestFlight crash submissions and hang and launch diagnostics, as crash clusters.

A cluster reads only frames, exception types, versions, counts, and dates, so no tester's name, email, comment, or
device identifier leaves App Store Connect. Every page is read, and a list longer than the pages read fails.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any

from armature.server import sanitize
from armature.server.tools import Call
from armature.server.vendors import VendorError
from armature.server.vendors.appstore import DIAGNOSTIC_LOGS, Session

BUILDS_MAX = 50
RELEASES = 3
PAGE = 200
PAGES_MAX = 20
FRAMES_SHOWN = 5
TEXT_MAX = 300
LABELS = {"testflight": "asc-crash-", "HANGS": "asc-hang-", "LAUNCHES": "asc-launch-"}
SOURCES = {"HANGS": "hangs", "LAUNCHES": "launches"}
OFFSET = re.compile(r" \+ \d+$")
TEXT_FRAME = re.compile(r"^\d+\s+(\S+)\s+0x[0-9a-fA-F]+\s+(.+)$")
SYMBOL = re.compile(r"^(.+?)(?: \+ (\d+))?(?: \(([^():]+):(\d+)\))?$")
HEX = re.compile(r"^0x[0-9a-fA-F]+$")


def _text(value: Any, limit: int = TEXT_MAX) -> str:
    return " ".join(sanitize.plain(str(value), limit).split()) if value is not None else ""


def _when(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def _frame(symbol: Any, file: Any = None, line: Any = None, library: Any = None) -> dict[str, Any]:
    number = int(line) if isinstance(line, (int, str)) and str(line).isdigit() else None
    return {"symbol": _text(symbol), "file": _text(file), "line": number, "library": _text(library)}


def _unsymbolicated(library: str, offset: Any) -> str | None:
    """A frame with no symbol, as its library and offset into it, which no launch's load address changes."""
    return f"{library} + {offset}" if library and isinstance(offset, (int, str)) and str(offset).isdigit() else None


def _shown(frame: dict[str, Any]) -> str:
    where = f" ({frame['file']}:{frame['line'] or '?'})" if frame.get("file") else ""
    return f"{frame.get('symbol') or 'unknown symbol'}{where}"


def _text_report(text: str) -> tuple[str, str, list[dict[str, Any]]]:
    """The process, exception type, and the frames of the last exception backtrace, else the crashed thread."""
    process = re.search(r"^Process:\s+(.+?)\s+\[\d+\]", text, re.MULTILINE)
    exception = re.search(r"^Exception Type:\s+(.+)$", text, re.MULTILINE)
    sections: dict[str, list[dict[str, Any]]] = {}
    current = None
    for line in text.splitlines():
        if re.match(r"^Last Exception Backtrace:", line):
            current = sections.setdefault("exception", [])
        elif re.match(r"^Thread \d+ Crashed:", line):
            current = sections.setdefault("crashed", [])
        elif not line.strip():
            current = None
        elif current is not None:
            found = TEXT_FRAME.match(line.strip())
            if found:
                parts = SYMBOL.match(found.group(2).strip())
                symbol = parts.group(1)
                if HEX.fullmatch(symbol):
                    symbol = _unsymbolicated(found.group(1), parts.group(2)) or symbol
                current.append(_frame(symbol, parts.group(3), parts.group(4), found.group(1)))
    frames = sections.get("exception") or sections.get("crashed") or []
    return (process.group(1) if process else ""), (exception.group(1).strip() if exception else ""), frames


def _ips_report(text: str) -> tuple[str, str, list[dict[str, Any]]]:
    """The same from an .ips report: a header line of JSON, then the report's JSON."""
    _, _, rest = text.partition("\n")
    body = json.loads(rest)
    images = [i.get("name") if isinstance(i, dict) else None for i in body.get("usedImages") or []]
    kind = body.get("exception") or {}
    exception = " ".join(x for x in (kind.get("type"), f"({kind['signal']})" if kind.get("signal") else None) if x)
    raw = body.get("lastExceptionBacktrace")
    if not raw:
        threads = body.get("threads") or []
        index = body.get("faultingThread")
        raw = (threads[index].get("frames") if isinstance(index, int) and 0 <= index < len(threads) else None) or []
    frames = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        image = item.get("imageIndex")
        library = images[image] if isinstance(image, int) and 0 <= image < len(images) else None
        frames.append(_frame(item.get("symbol") or _unsymbolicated(library or "", item.get("imageOffset")),
                             item.get("sourceFile"), item.get("sourceLine"), library))
    return str(body.get("procName") or ""), exception, frames


def signature(log: str) -> dict[str, Any]:
    """A crash log's exception type, its first app-owned frame, and its top frames."""
    try:
        process, exception, frames = _ips_report(log) if log.lstrip().startswith("{") else _text_report(log)
    except (ValueError, AttributeError, TypeError):
        process, exception, frames = "", "", []
    owned = next((f for f in frames if process and f["library"] == _text(process)), None)
    frame = owned or (frames[0] if frames else _frame(None))
    if not frame["symbol"] or HEX.fullmatch(frame["symbol"]):
        frame = _frame(None)
    return {"exception": _text(exception) or "unknown exception", "frame": frame,
            "frames": [_shown(f) for f in frames[:FRAMES_SHOWN]]}


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def _pages(asc: Session, path: str, what: str, params: dict[str, Any], done: Any = None) -> list[Any]:
    """Every item of a list, following its next links, until ``done`` says an item ends it. More pages than
    ``PAGES_MAX`` fail rather than answer in part."""
    found = asc.get(path, what, params)
    items: list[Any] = []
    for _ in range(PAGES_MAX):
        batch = found.get("data") if isinstance(found, dict) else None
        if not isinstance(batch, list):
            raise VendorError(f"App Store Connect GET {what} answered without data.")
        for item in batch:
            if done is not None and done(item):
                return items
            items.append(item)
        link = (found.get("links") or {}).get("next")
        if not link:
            return items
        found = asc.follow(link, what)
    raise VendorError(f"App Store Connect GET {what} has more than {PAGES_MAX} pages.")


def _builds(asc: Session, app_id: str) -> list[dict[str, Any]]:
    found = asc.get("/v1/builds", "/v1/builds", {
        "filter[app]": app_id, "sort": "-uploadedDate", "limit": BUILDS_MAX, "include": "preReleaseVersion",
        "fields[builds]": "version,uploadedDate,preReleaseVersion", "fields[preReleaseVersions]": "version"})
    versions = {i.get("id"): (i.get("attributes") or {}).get("version") for i in found.get("included") or []
                if isinstance(i, dict) and i.get("type") == "preReleaseVersions"}
    out = []
    for build in found.get("data") or []:
        if not isinstance(build, dict) or not isinstance(build.get("id"), str):
            continue
        release = ((build.get("relationships") or {}).get("preReleaseVersion") or {}).get("data") or {}
        out.append({"id": build["id"], "version": _text(versions.get(release.get("id"))) or "unknown",
                    "uploaded": (build.get("attributes") or {}).get("uploadedDate")})
    return out


def _released(asc: Session, app_id: str) -> list[dict[str, Any]]:
    """The builds of the app's newest App Store versions, the only builds with diagnostic signatures."""
    found = asc.get(f"/v1/apps/{app_id}/appStoreVersions", "/v1/apps/{id}/appStoreVersions",
                    {"limit": RELEASES, "include": "build"})
    uploaded = {i.get("id"): (i.get("attributes") or {}).get("uploadedDate") for i in found.get("included") or []
                if isinstance(i, dict) and i.get("type") == "builds"}
    out = []
    for item in found.get("data") or []:
        relationships = item.get("relationships") if isinstance(item, dict) else None
        build = ((relationships or {}).get("build") or {}).get("data") if isinstance(relationships, dict) else None
        build_id = build.get("id") if isinstance(build, dict) else None
        if not isinstance(build_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", build_id):
            continue
        attributes = item.get("attributes") or {}
        out.append({"id": build_id, "version": _text(attributes.get("versionString")) or "unknown",
                    "uploaded": uploaded.get(build_id) or attributes.get("createdDate")})
    return out


def _signatures(asc: Session, build_id: str, kind: str) -> list[Any]:
    """One build's signatures of one type. A build App Store Connect has no diagnostics for answers 404."""
    try:
        return _pages(asc, f"/v1/builds/{build_id}/diagnosticSignatures", "/v1/builds/{id}/diagnosticSignatures",
                      {"filter[diagnosticType]": kind, "limit": PAGE})
    except VendorError as exc:
        if exc.status == 404:
            return []
        raise


def _versions(seen: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for version, when in seen:
        found = out.setdefault(version, {"version": version, "users": 0, "last_seen": when})
        found["users"] += 1
        if str(when or "") > str(found["last_seen"] or ""):
            found["last_seen"] = when
    return sorted(out.values(), key=lambda v: (-v["users"], v["version"]))


def _created(item: Any) -> datetime | None:
    return _when(((item.get("attributes") or {}) if isinstance(item, dict) else {}).get("createdDate"))


def _testflight(asc: Session, app_id: str, builds: dict[str, dict[str, Any]], since: datetime, min_submissions: int,
                link: str) -> list[dict[str, Any]]:
    """Newest first, so the first submission from before ``since`` ends the list."""
    found = _pages(asc, f"/v1/apps/{app_id}/betaFeedbackCrashSubmissions", "/v1/apps/{id}/betaFeedbackCrashSubmissions",
                   {"sort": "-createdDate", "limit": PAGE, "include": "build",
                    "fields[betaFeedbackCrashSubmissions]": "createdDate,build", "fields[builds]": "version"},
                   done=lambda item: (_created(item) or since) < since)
    groups: dict[str, dict[str, Any]] = {}
    for item in found:
        if not isinstance(item, dict) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", str(item.get("id") or "")):
            continue
        created = _created(item)
        if created is None:
            continue
        log = asc.get(f"/v1/betaFeedbackCrashSubmissions/{item['id']}/crashLog",
                      "/v1/betaFeedbackCrashSubmissions/{id}/crashLog")
        text = ((log.get("data") or {}).get("attributes") or {}).get("logText") if isinstance(log, dict) else None
        crash = signature(text if isinstance(text, str) else "")
        frame = crash["frame"]
        if not frame["symbol"] and not frame["library"]:
            continue
        key = _digest(crash["exception"], frame["library"], frame["symbol"])
        build = ((item.get("relationships") or {}).get("build") or {}).get("data") or {}
        version = (builds.get(build.get("id")) or {}).get("version") or "unknown"
        group = groups.setdefault(key, {
            "source": "testflight", "issue_id": key, "label": f"{LABELS['testflight']}{key}",
            "title": frame["symbol"] or crash["exception"], "frame": frame, "frames": crash["frames"],
            "exception": crash["exception"], "users": 0, "events": 0, "first_seen": None, "last_seen": None,
            "seen": [], "link": link})
        group["users"] += 1
        group["events"] += 1
        stamp = created.isoformat()
        group["first_seen"] = min(group["first_seen"] or stamp, stamp)
        group["last_seen"] = max(group["last_seen"] or stamp, stamp)
        group["seen"].append((version, stamp))
    kept = [g for g in groups.values() if g["users"] >= min_submissions]
    for group in kept:
        group["versions"] = _versions(group.pop("seen"))
    return sorted(kept, key=lambda g: (-g["users"], g["issue_id"]))


def _heaviest(roots: list[Any]) -> list[dict[str, Any]]:
    """The frames along the most-sampled path of a call stack tree, root first."""
    path: list[dict[str, Any]] = []
    nodes = roots
    while nodes:
        node = max((n for n in nodes if isinstance(n, dict)), key=lambda n: n.get("sampleCount") or 0, default=None)
        if node is None:
            break
        path.append(node)
        nodes = node.get("subFrames") or []
    return path


def _blamed(logs: Any) -> list[dict[str, Any]]:
    """The app's own frames on the heaviest stack of a signature's first log, innermost first."""
    for product in (logs.get("productData") or []) if isinstance(logs, dict) else []:
        for entry in (product.get("diagnosticLogs") or []) if isinstance(product, dict) else []:
            for tree in (entry.get("callStackTree") or []) if isinstance(entry, dict) else []:
                for stack in (tree.get("callStacks") or []) if isinstance(tree, dict) else []:
                    path = _heaviest(stack.get("callStackRootFrames") or []) if isinstance(stack, dict) else []
                    own = [n for n in path if n.get("isBlameFrame") is True]
                    if own:
                        return [_frame(n.get("symbolName"), n.get("fileName"), n.get("lineNumber"),
                                       n.get("binaryName")) for n in reversed(own)]
    return []


def _log_versions(logs: Any) -> list[str]:
    """The app versions a signature's logs came from, newest log first as App Store Connect lists them."""
    found = [_text(((entry.get("diagnosticMetaData") or {}) if isinstance(entry, dict) else {}).get("appVersion"))
             for product in ((logs.get("productData") or []) if isinstance(logs, dict) else [])
             for entry in ((product.get("diagnosticLogs") or []) if isinstance(product, dict) else [])]
    return list(dict.fromkeys(v for v in found if v))


def _diagnostics(asc: Session, builds: list[dict[str, Any]], min_weight: float, link: str) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for build, kind in ((b, k) for b in builds for k in SOURCES):
        for item in _signatures(asc, build["id"], kind):
            attributes = (item.get("attributes") or {}) if isinstance(item, dict) else {}
            weight = attributes.get("weight")
            if attributes.get("diagnosticType") != kind or not isinstance(weight, (int, float)) \
                    or weight < min_weight:
                continue
            text = OFFSET.sub("", _text(attributes.get("signature")))
            key = _digest(kind, text)
            group = groups.get(key)
            if group is None:
                group = groups[key] = {
                    "source": SOURCES[kind], "issue_id": key, "label": f"{LABELS[kind]}{key}", "title": text,
                    "signature_id": item.get("id"), "weight": 0.0, "users": None, "events": None,
                    "first_seen": None, "last_seen": None, "versions": [], "link": link}
            if weight > group["weight"]:
                group["weight"], group["signature_id"] = float(weight), item.get("id")
            stamp = build.get("uploaded")
            if stamp:
                group["first_seen"] = min(group["first_seen"] or stamp, stamp)
                group["last_seen"] = max(group["last_seen"] or stamp, stamp)
            group["versions"].append({"version": build["version"], "weight": float(weight), "last_seen": stamp})
    kept = sorted(groups.values(), key=lambda g: (-g["weight"], g["issue_id"]))
    for group in kept:
        signature_id = group.pop("signature_id")
        logs = asc.get(f"/v1/diagnosticSignatures/{signature_id}/logs", "/v1/diagnosticSignatures/{id}/logs",
                       {"limit": 1}, DIAGNOSTIC_LOGS) \
            if re.fullmatch(r"[A-Za-z0-9-]{1,128}", str(signature_id or "")) else {}
        parsed = SYMBOL.match(group["title"].split(": ", 1)[-1])
        frames = _blamed(logs)
        # The heaviest stack can pass through the signature's frame without ending there, so start the frames at it.
        named = next((n for n, f in enumerate(frames) if parsed and f["symbol"] == parsed.group(1)), 0)
        frames = frames[named:]
        logged = _log_versions(logs)
        for version in group["versions"]:
            if version["version"] == "unknown" and logged:
                version["version"] = logged[0]
        group["frame"] = frames[0] if frames else _frame(parsed.group(1) if parsed else group["title"])
        group["frames"] = [_shown(f) for f in frames[:FRAMES_SHOWN]]
        group["title"] = group["frame"]["symbol"] or group["title"]
    return kept


def clusters(ctx: Call, params: dict[str, Any]) -> dict[str, Any]:
    """TestFlight crash groups and hang and launch signatures of the connection's app, or none without a connection."""
    days = int(params.get("days") or 7)
    min_submissions = int(params.get("min_submissions") or 1)
    min_weight = float(params.get("min_weight") if params.get("min_weight") is not None else 5)
    as_of = ctx.now.replace(microsecond=0)
    since = as_of - timedelta(days=days)
    window = {"as_of": as_of.isoformat(), "since": since.isoformat(), "days": days}
    if ctx.connection is None:
        return {**window, "connected": False, "clusters": [], "labels": []}
    app_id = ctx.config["app_id"]
    link = f"https://appstoreconnect.apple.com/apps/{app_id}/testflight/ios"
    try:
        with Session(ctx.creds, ctx.config, now=ctx.now, transport=ctx.transport) as asc:
            builds = _builds(asc, app_id)
            found = _testflight(asc, app_id, {b["id"]: b for b in builds}, since, min_submissions, link)
            found += _diagnostics(asc, _released(asc, app_id), min_weight,
                                  f"https://appstoreconnect.apple.com/apps/{app_id}")
    except (AttributeError, TypeError) as exc:
        raise VendorError("App Store Connect answered with a malformed resource.") from exc
    return {**window, "connected": True, "clusters": found, "labels": [c["label"] for c in found]}
