"""Incremental crew route revisions with signed records and whole-release switch.

A dispatcher submits only the crews whose route changed or were withdrawn.  Every
packet names the source publication version it is grounded on and every item may
carry the shift signature (当班签字) of the record it comes from (field survey or
the offline review desk, for example).

Publishing a revision materialises a complete, self-contained effective catalog for
the new route release and flips a single active pointer inside the same
transaction.  Recommendations therefore read exactly one coherent network: they
never join rows from two releases.  Retrying the same ``revision_id`` returns the
stored revision / release and never mints another version.  A crew once withdrawn
by a published release stays withdrawn in the revision lineage; no later revision
can put a route back for that crew.
"""
import json
import re
import time

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import feeds

RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
ACTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}\Z")

REROUTE = "reroute"
WITHDRAW = "withdraw"
STATE_ROUTE = "route"
STATE_WITHDRAWN = "withdrawn"
KINDS = {
    "reroute": REROUTE,
    "reroute-route": REROUTE,
    "route": REROUTE,
    "change-route": REROUTE,
    "change_route": REROUTE,
    "route-change": REROUTE,
    "route_change": REROUTE,
    "change": REROUTE,
    "update": REROUTE,
    "replace": REROUTE,
    "revise": REROUTE,
    "modify": REROUTE,
    "改线": REROUTE,
    "改道": REROUTE,
    "绕行": REROUTE,
    "变更路线": REROUTE,
    "路线变更": REROUTE,
    "withdraw": WITHDRAW,
    "withdrawn": WITHDRAW,
    "pull": WITHDRAW,
    "remove": WITHDRAW,
    "removed": WITHDRAW,
    "retract": WITHDRAW,
    "cancel": WITHDRAW,
    "撤下": WITHDRAW,
    "撤回": WITHDRAW,
    "下线": WITHDRAW,
    "移除": WITHDRAW,
    "撤销": WITHDRAW,
    "撤线": WITHDRAW,
}

_MISSING = object()


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS route_revisions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            revision_id TEXT NOT NULL UNIQUE,
            base_version INTEGER NOT NULL REFERENCES feed_publications(version),
            submitted_by TEXT NOT NULL,
            reason TEXT NOT NULL,
            submitted_at INTEGER NOT NULL,
            digest TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'staged',
            release_version INTEGER,
            published_by TEXT,
            published_at INTEGER
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS route_revision_items (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            revision_id TEXT NOT NULL REFERENCES route_revisions(revision_id),
            record_id TEXT NOT NULL,
            crew TEXT NOT NULL,
            change_kind TEXT NOT NULL,
            route_label TEXT,
            origin TEXT,
            signed_by TEXT,
            signed_at INTEGER,
            note TEXT,
            payload TEXT NOT NULL,
            UNIQUE(revision_id, crew),
            UNIQUE(revision_id, record_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS route_releases (
            version INTEGER PRIMARY KEY,
            revision_id TEXT NOT NULL REFERENCES route_revisions(revision_id),
            base_version INTEGER NOT NULL,
            published_by TEXT NOT NULL,
            published_at INTEGER NOT NULL,
            digest TEXT NOT NULL,
            crew_count INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS route_release_rows (
            release_version INTEGER NOT NULL REFERENCES route_releases(version),
            crew TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('route', 'withdrawn')),
            row TEXT,
            record_id TEXT NOT NULL,
            revision_id TEXT,
            signed_by TEXT,
            origin TEXT,
            route_label TEXT,
            PRIMARY KEY(release_version, crew)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS route_release_pointer (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            version INTEGER NOT NULL REFERENCES route_releases(version)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS route_item_crew ON route_revision_items(crew, sequence)")
    db.execute("CREATE INDEX IF NOT EXISTS route_release_crew ON route_release_rows(crew, release_version)")


# ---------------------------------------------------------------------------
# Input parsing (tolerant of the vocabulary used by operators and other clients)
# ---------------------------------------------------------------------------

def _pick(data, *names, default=_MISSING):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    if default is _MISSING:
        raise ValueError(f"Missing required field: {names[0]}")
    return default


def _id(value, name, pattern=RECORD_ID):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"{name} needs a short stable identifier")
    return value


def _actor(value, name):
    if not isinstance(value, str) or ACTOR.fullmatch(value) is None:
        raise ValueError(f"{name} needs a short operator identifier")
    return value


def _optional_text(value, name, limit):
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValueError(f"{name} requires 1–{limit} characters of text")
    return value.strip()


def _kind(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Each revision item needs a change kind (reroute or withdraw)")
    raw = value.strip()
    mapped = KINDS.get(raw.lower())
    if mapped is None:
        low = raw.lower()
        withdraw_words = ("withdraw", "remove", "pull", "retract", "cancel")
        withdraw_cn = ("撤", "移除", "下线", "撤回", "撤销")
        reroute_words = ("reroute", "route", "change", "update", "replace", "revise")
        reroute_cn = ("改线", "改道", "绕行", "路线", "改")
        if any(token in low for token in withdraw_words) or any(token in raw for token in withdraw_cn):
            mapped = WITHDRAW
        elif any(token in low for token in reroute_words) or any(token in raw for token in reroute_cn):
            mapped = REROUTE
    if mapped is None:
        raise ValueError(f"Unknown revision change kind: {value}")
    return mapped


def _edges(raw, crew):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 80:
        raise ValueError(f"Route for {crew} needs 1–80 directed edges")
    edges, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each edge needs from, to and seconds")
        try:
            a = feeds.token(item["from"], "edge.from")
            b = feeds.token(item["to"], "edge.to")
            seconds = feeds.number(item["seconds"], "edge.seconds", 10, 12000)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Invalid edge for {crew}: {exc}") from exc
        if a == b or (a, b) in seen:
            raise ValueError(f"Route for {crew} repeats an edge or has a self loop")
        seen.add((a, b))
        edges.append([a, b, seconds])
    return edges


def _route_spec(item, crew):
    """Normalise the replacement route carried by a reroute item."""
    spec = item.get("route")
    if spec is None and any(key in item for key in ("edges", "base", "capacity", "from_at", "until_at")):
        spec = item
    if not isinstance(spec, dict):
        raise ValueError(f"Reroute item for {crew} needs a route object with edges")
    route = {}
    if "edges" in spec and spec["edges"] is not None:
        route["edges"] = _edges(spec["edges"], crew)
    if "base" in spec and spec["base"] is not None:
        route["base"] = feeds.token(spec["base"], "route.base")
    if "capacity" in spec and spec["capacity"] is not None:
        route["capacity"] = feeds.number(spec["capacity"], "route.capacity", 1, 20)
    if "from_at" in spec or "until_at" in spec:
        start = feeds.timestamp(spec["from_at"], "from_at")
        end = feeds.timestamp(spec["until_at"], "until_at")
        if not 0 < end - start <= 86400 * 90:
            raise ValueError("Supply a nonempty shift interval of at most 90 days")
        route["from_at"], route["until_at"] = start, end
    if "edges" not in route:
        raise ValueError(f"Reroute item for {crew} must replace the road network (edges)")
    if route.get("base") and not any(a == route["base"] for a, _, _ in route["edges"]):
        raise ValueError(f"Route for {crew} must link its base {route['base']} to the network")
    return route


def _parse_item(item, index, revision_id):
    if not isinstance(item, dict):
        raise ValueError(f"Revision item {index} must be an object")
    crew = feeds.token(_pick(item, "crew", "crew_id", "team", "team_id", "subject", "shift", "shift_id"),
                      "crew")
    kind = _kind(_pick(item, "change", "change_type", "kind", "type", "op", "action"))
    record_id = item.get("record_id") or item.get("record") or item.get("id")
    if record_id is None:
        # Derived from two validated identifiers; keep it stable for retries.
        record_id = f"{revision_id}:{crew}"
    else:
        record_id = _id(str(record_id), "record_id")
    label = _optional_text(item.get("route_label") or item.get("label") or item.get("via")
                           or item.get("gate") or item.get("route_name"), "route_label", 60)
    origin = _optional_text(item.get("origin") or item.get("channel") or item.get("source")
                            or item.get("report_source"), "origin", 60)
    signed_by = _optional_text(item.get("signed_by") or item.get("signer") or item.get("signature")
                               or item.get("签字人") or item.get("当班签字") or item.get("签名"),
                               "signed_by", 40)
    signed_at = item.get("signed_at") or item.get("signed_time") or item.get("signed_at_time")
    if signed_at is not None:
        signed_at = feeds.timestamp(signed_at, "signed_at")
    note = _optional_text(item.get("note") or item.get("remark") or item.get("comment"), "note", 200)
    route = _route_spec(item, crew) if kind == REROUTE else None
    parsed = {"record_id": record_id, "crew": crew, "change": kind, "route_label": label,
              "origin": origin, "signed_by": signed_by, "signed_at": signed_at, "note": note,
              "route": route}
    return parsed


def _parse_submission(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    revision_id = _id(_pick(data, "revision_id", "revision", "id"), "revision_id")
    base_version = feeds.number(_pick(data, "base_version", "source_version", "based_on_version",
                                      "base_publication"), "base_version", 1, 2**62)
    submitted_by = _actor(_pick(data, "submitted_by", "dispatcher", "submitter", "actor", "operator"),
                          "submitted_by")
    reason = feeds.text(_pick(data, "reason", "summary", "description"), "reason", 180)
    submitted_at = data.get("submitted_at")
    if submitted_at is None:
        submitted_at = data.get("recorded_at")
    if submitted_at is None:
        submitted_at = data.get("at")
    if submitted_at is None:
        submitted_at = int(time.time())
    else:
        submitted_at = feeds.timestamp(submitted_at, "submitted_at")
    raw_items = _pick(data, "items", "changes", "records", "entries", "revisions")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 100:
        raise ValueError("items must be an array of 1–100 changed or withdrawn crews")
    items = [_parse_item(item, index, revision_id) for index, item in enumerate(raw_items, 1)]
    crews = [item["crew"] for item in items]
    if len(set(crews)) != len(crews):
        raise ValueError("A revision must name each crew at most once")
    record_ids = [item["record_id"] for item in items]
    if len(set(record_ids)) != len(record_ids):
        raise ValueError("Record identifiers must be unique within a revision")
    return revision_id, base_version, submitted_by, reason, submitted_at, items


# ---------------------------------------------------------------------------
# Reads and presentation
# ---------------------------------------------------------------------------

def publication(db, version):
    return db.execute("SELECT version, label AS feed, reason FROM feed_publications WHERE version=?",
                      (version,)).fetchone()


def pointer_version(db):
    row = db.execute("SELECT version FROM route_release_pointer WHERE id=1").fetchone()
    return row["version"] if row else 0


def active_release(db):
    return db.execute("""
        SELECT r.* FROM route_release_pointer p
        JOIN route_releases r ON r.version = p.version
        WHERE p.id = 1
    """).fetchone()


def _prov(row):
    return {"record_id": row["record_id"], "revision_id": row["revision_id"],
            "signed_by": row["signed_by"], "origin": row["origin"],
            "route_label": row["route_label"], "state": row["state"]}


def _item_present(row):
    parsed = json.loads(row["payload"])
    return {
        "record_id": row["record_id"], "crew": row["crew"], "change": row["change_kind"],
        "route_label": row["route_label"], "origin": row["origin"],
        "signed_by": row["signed_by"], "signed_at": row["signed_at"], "note": row["note"],
        "route": parsed.get("route"),
    }


def _revision_row(db, revision_id):
    row = db.execute("SELECT * FROM route_revisions WHERE revision_id=?", (revision_id,)).fetchone()
    if not row:
        raise ServiceError(404, "revision_unknown", f"No route revision {revision_id}")
    return row


def _revision_present(db, row, idempotent=False):
    items = [_item_present(r) for r in db.execute(
        "SELECT * FROM route_revision_items WHERE revision_id=? ORDER BY sequence", (row["revision_id"],))]
    release = None
    if row["release_version"]:
        rel = db.execute("SELECT * FROM route_releases WHERE version=?",
                         (row["release_version"],)).fetchone()
        if rel:
            release = _release_summary(rel)
    return {
        "revision_id": row["revision_id"], "base_version": row["base_version"],
        "submitted_by": row["submitted_by"], "reason": row["reason"],
        "submitted_at": row["submitted_at"], "digest": row["digest"],
        "status": row["status"], "item_count": len(items), "items": items,
        "release_version": row["release_version"], "published_by": row["published_by"],
        "published_at": row["published_at"], "release": release, "idempotent": idempotent,
    }


def _release_summary(row):
    return {"release_version": row["version"], "revision_id": row["revision_id"],
            "base_version": row["base_version"], "published_by": row["published_by"],
            "published_at": row["published_at"], "crew_count": row["crew_count"]}


def _release_crew(row):
    crew = {"crew": row["crew"], "state": row["state"], "record": _prov(row)}
    if row["state"] == "route":
        crew["route"] = json.loads(row["row"])
    return crew


def _release_present(db, version, already_published=False):
    rel = db.execute("SELECT * FROM route_releases WHERE version=?", (version,)).fetchone()
    if not rel:
        raise ServiceError(404, "release_unknown", f"No route release version {version}")
    rows = db.execute("SELECT * FROM route_release_rows WHERE release_version=? ORDER BY crew",
                      (version,)).fetchall()
    crews = [_release_crew(row) for row in rows]
    return {
        "release_version": version, "version": version,
        "revision_id": rel["revision_id"],
        "base_version": rel["base_version"], "published_by": rel["published_by"],
        "published_at": rel["published_at"], "crew_count": rel["crew_count"],
        "switch": "whole_version", "already_published": already_published,
        "crews": crews,
        "route_crews": [crew["crew"] for crew in crews if crew["state"] == STATE_ROUTE],
        "withdrawn_crews": [crew["crew"] for crew in crews if crew["state"] == STATE_WITHDRAWN],
        "adopted": {crew["crew"]: crew["record"] for crew in crews},
    }


def effective_catalog(db):
    """Return one coherent catalog for recommendation: (source pub, release, rows, withdrawn).

    When a route release is active every row comes from that release's materialised
    snapshot, so a recommendation can never read a mix of old and new networks.
    """
    release = active_release(db)
    if release is None:
        source = feeds.active(db)
        return source, None, feeds.rows(db, source["feed"]), {}
    source_row = publication(db, release["base_version"])
    source = dict(source_row) if source_row else {"version": release["base_version"], "feed": None}
    rows, withdrawn = [], {}
    for row in db.execute("SELECT * FROM route_release_rows WHERE release_version=? ORDER BY crew",
                          (release["version"],)):
        provenance = _prov(row)
        if row["state"] == STATE_WITHDRAWN:
            withdrawn[row["crew"]] = provenance
        else:
            crew_row = json.loads(row["row"])
            crew_row["_record"] = provenance
            rows.append(crew_row)
    return source, dict(release), rows, withdrawn


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def submit(db, data):
    revision_id, base_version, submitted_by, reason, submitted_at, items = _parse_submission(data)
    if publication(db, base_version) is None:
        raise ServiceError(404, "source_version_unknown",
                           f"Source publication version {base_version} does not exist; publish a source feed first")
    base_pub = publication(db, base_version)
    base_rows = {row["id"]: row for row in feeds.rows(db, base_pub["feed"])}
    for item in items:
        if item["crew"] not in base_rows:
            raise ServiceError(422, "crew_unknown_in_source",
                               f"Crew {item['crew']} is not present in source version {base_version}")
    digest = payload_hash(data)
    before = db.execute("SELECT * FROM route_revisions WHERE revision_id=?", (revision_id,)).fetchone()
    if before:
        if before["digest"] != digest:
            raise ServiceError(409, "revision_conflict",
                               "Revision identifier was already used for different incremental data")
        return _revision_present(db, before, idempotent=True)
    db.execute("""
        INSERT INTO route_revisions(revision_id, base_version, submitted_by, reason, submitted_at, digest)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (revision_id, base_version, submitted_by, reason, submitted_at, digest))
    db.executemany("""
        INSERT INTO route_revision_items(revision_id, record_id, crew, change_kind, route_label, origin,
                                         signed_by, signed_at, note, payload)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, [(revision_id, item["record_id"], item["crew"], item["change"], item["route_label"],
           item["origin"], item["signed_by"], item["signed_at"], item["note"], encode(item))
          for item in items])
    row = _revision_row(db, revision_id)
    return _revision_present(db, row)


def _normalize_shift(row):
    """Validate a complete crew shift row whose edges are already normalized [from, to, seconds]."""
    if not isinstance(row, dict):
        raise ValueError("Route row must be an object")
    crew = feeds.token(row.get("id"), "id")
    first, last = feeds.interval(row, "from_at", "until_at")
    base = feeds.token(row["base"], "base")
    capacity = feeds.number(row["capacity"], "capacity", 1, 20)
    raw = row["edges"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 80:
        raise ValueError("Shift road network needs 1–80 directed edges")
    edges, seen = [], set()
    for item in raw:
        if isinstance(item, dict):
            a = feeds.token(item.get("from"), "edge.from")
            b = feeds.token(item.get("to"), "edge.to")
            seconds = feeds.number(item.get("seconds"), "edge.seconds", 10, 12000)
        else:
            if not isinstance(item, (list, tuple)) or len(item) != 3:
                raise ValueError("Each edge needs from, to and seconds")
            a = feeds.token(item[0], "edge.from")
            b = feeds.token(item[1], "edge.to")
            seconds = feeds.number(item[2], "edge.seconds", 10, 12000)
        if a == b or (a, b) in seen:
            raise ValueError("Network contains repeated edges or a self loop")
        seen.add((a, b))
        edges.append([a, b, seconds])
    if not any(a == base for a, _, _ in edges):
        raise ValueError("Shift must link the pickup hub to the road network")
    return {"id": crew, "base": base, "capacity": capacity, "edges": edges,
            "from_at": first, "until_at": last}


def _merge_route(crew, current, base_row, override):
    """Merge a per-crew delta onto the coherent catalog row and re-run shift validation."""
    merged = dict(current) if current else dict(base_row)
    merged["id"] = crew
    for key in ("base", "capacity", "edges", "from_at", "until_at"):
        if override and key in override and override[key] is not None:
            merged[key] = override[key]
    return _normalize_shift(merged)


def publish(db, data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    revision_id = _id(_pick(data, "revision_id", "revision", "id"), "revision_id")
    expected = feeds.number(_pick(data, "expected_release", "expected_version", "expected_pointer",
                                 default=0), "expected_release", 0, 2**62)
    actor = data.get("actor") or data.get("published_by") or data.get("operator")
    at = data.get("at") or data.get("published_at")
    revision = _revision_row(db, revision_id)
    if revision["status"] == "published" and revision["release_version"]:
        # Retrying the same revision must return the original release, never mint a new version.
        result = _release_present(db, revision["release_version"], already_published=True)
        return result
    if actor is not None:
        actor = _actor(actor, "actor")
    published_at = int(time.time()) if at is None else feeds.timestamp(at, "published_at")
    if actor is None:
        actor = revision["submitted_by"]

    pointer = pointer_version(db)
    if expected != pointer:
        raise ServiceError(409, "release_moved",
                           f"Route release pointer is at {pointer}; expected {expected}")

    items = [_item_present(row) for row in db.execute(
        "SELECT * FROM route_revision_items WHERE revision_id=? ORDER BY sequence", (revision_id,))]

    # Build the next whole catalog from the current coherent snapshot (or the named source).
    catalog = {}
    if pointer:
        for row in db.execute("SELECT * FROM route_release_rows WHERE release_version=?", (pointer,)):
            catalog[row["crew"]] = {
                "state": row["state"], "route": json.loads(row["row"]) if row["row"] else None,
                "prov": _prov(row),
            }
    else:
        base_pub = publication(db, revision["base_version"])
        for row in feeds.rows(db, base_pub["feed"]):
            catalog[row["id"]] = {
                "state": STATE_ROUTE, "route": row,
                "prov": {"record_id": f"source:{revision['base_version']}:{row['id']}",
                         "revision_id": None, "signed_by": None, "origin": "source-feed",
                         "route_label": None, "state": STATE_ROUTE},
            }
    base_rows = {row["id"]: row for row in feeds.rows(db, publication(db, revision["base_version"])["feed"])}

    applied = []
    for item in items:
        crew = item["crew"]
        current = catalog.get(crew)
        if current is not None and current["state"] == STATE_WITHDRAWN:
            adopted = current["prov"].get("record_id")
            raise ServiceError(
                409, "route_withdrawn_terminal",
                f"Crew {crew} was withdrawn by record {adopted}; a published withdrawal is final "
                "in the incremental revision lineage and the route cannot be restored by another revision")
        if item["change"] == WITHDRAW:
            catalog[crew] = {"state": STATE_WITHDRAWN, "route": None, "prov": {
                "record_id": item["record_id"], "revision_id": revision_id,
                "signed_by": item["signed_by"], "origin": item["origin"],
                "route_label": item["route_label"], "state": STATE_WITHDRAWN}}
        else:
            normalized = _merge_route(crew, current["route"] if current else None,
                                     base_rows.get(crew, {}), item["route"])
            catalog[crew] = {"state": STATE_ROUTE, "route": normalized, "prov": {
                "record_id": item["record_id"], "revision_id": revision_id,
                "signed_by": item["signed_by"], "origin": item["origin"],
                "route_label": item["route_label"], "state": STATE_ROUTE}}
        applied.append(crew)

    version = pointer + 1
    release_digest = payload_hash({"release_version": version, "revision_id": revision_id,
                                   "catalog": sorted(catalog)})
    db.execute("""
        INSERT INTO route_releases(version, revision_id, base_version, published_by, published_at,
                                   digest, crew_count) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (version, revision_id, revision["base_version"], actor, published_at, release_digest,
          len(catalog)))
    db.executemany("""
        INSERT INTO route_release_rows(release_version, crew, state, row, record_id, revision_id,
                                       signed_by, origin, route_label)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, [(version, crew, entry["state"],
           encode(entry["route"]) if entry["state"] == STATE_ROUTE else None,
           entry["prov"]["record_id"], entry["prov"]["revision_id"], entry["prov"]["signed_by"],
           entry["prov"]["origin"], entry["prov"]["route_label"])
          for crew, entry in sorted(catalog.items())])
    db.execute("INSERT INTO route_release_pointer(id, version) VALUES (1, ?) "
               "ON CONFLICT(id) DO UPDATE SET version=excluded.version", (version,))
    db.execute("""
        UPDATE route_revisions SET status='published', release_version=?, published_by=?, published_at=?
        WHERE revision_id=?
    """, (version, actor, published_at, revision_id))
    result = _release_present(db, version)
    result["applied_crews"] = applied
    return result


def history(db, data):
    feeds.fields(data, (), ("limit",))
    limit = feeds.number(data.get("limit", 25), "limit", 1, 100)
    pointer = pointer_version(db)
    revisions = [_revision_present(db, row) for row in db.execute(
        "SELECT * FROM route_revisions ORDER BY seq DESC LIMIT ?", (limit,))]
    releases = [_release_summary(row) for row in db.execute(
        "SELECT * FROM route_releases ORDER BY version DESC LIMIT ?", (limit,))]
    return {"active_release_version": pointer, "active_version": pointer,
            "release_count": db.execute("SELECT COUNT(*) FROM route_releases").fetchone()[0],
            "revisions": revisions, "releases": releases}


def inspect(db, data):
    feeds.fields(data, ("revision_id",))
    row = _revision_row(db, _id(data["revision_id"], "revision_id"))
    present = _revision_present(db, row)
    active = active_release(db)
    active_rows = {}
    if active:
        for r in db.execute("SELECT * FROM route_release_rows WHERE release_version=?",
                            (active["version"],)):
            active_rows[r["crew"]] = r
    for item in present["items"]:
        current = active_rows.get(item["crew"])
        item["adopted"] = bool(current and current["record_id"] == item["record_id"]
                               and current["revision_id"] == present["revision_id"])
        item["active_record_id"] = current["record_id"] if current else None
    present["active_release_version"] = active["version"] if active else 0
    return present


def current_network(db, data):
    feeds.fields(data, (), ("crew",))
    crew_filter = None
    if "crew" in data:
        crew_filter = feeds.token(data["crew"], "crew")
    release = active_release(db)
    if release is None:
        source = feeds.active(db)
        crews = []
        for row in feeds.rows(db, source["feed"]):
            prov = {"record_id": f"source:{source['version']}:{row['id']}", "revision_id": None,
                    "signed_by": None, "origin": "source-feed", "route_label": None, "state": "route"}
            crews.append({"crew": row["id"], "state": "route", "route": row, "record": prov})
        result = {"release_version": 0, "base_version": source["version"], "source_feed": source["feed"],
                  "revision_id": None, "published_by": None, "published_at": None, "crews": crews}
    else:
        source = publication(db, release["base_version"])
        rows = db.execute("SELECT * FROM route_release_rows WHERE release_version=? ORDER BY crew",
                          (release["version"],)).fetchall()
        crews = [_release_crew(row) for row in rows]
        result = {"release_version": release["version"], "base_version": release["base_version"],
                  "source_feed": source["feed"] if source else None,
                  "revision_id": release["revision_id"], "published_by": release["published_by"],
                  "published_at": release["published_at"], "crews": crews}
    if crew_filter is not None:
        result["crews"] = [crew for crew in result["crews"] if crew["crew"] == crew_filter]
    result["route_crews"] = [crew["crew"] for crew in result["crews"] if crew["state"] == STATE_ROUTE]
    result["withdrawn_crews"] = [crew["crew"] for crew in result["crews"] if crew["state"] == STATE_WITHDRAWN]
    result["adopted"] = {crew["crew"]: crew["record"] for crew in result["crews"]}
    result["version"] = result["release_version"]
    result["routes"] = result["crews"]
    if crew_filter is not None:
        only = result["crews"][0] if result["crews"] else None
        result["current"] = only
        result["current_record_id"] = only["record"]["record_id"] if only else None
    return result


def crew_history(db, data):
    feeds.fields(data, ("crew",))
    crew = feeds.token(data["crew"], "crew")
    rows = db.execute("""
        SELECT i.sequence, i.record_id, i.crew, i.change_kind, i.route_label, i.origin,
               i.signed_by, i.signed_at, i.note, i.payload, i.revision_id,
               r.base_version, r.status AS revision_status, r.release_version AS revision_release,
               r.submitted_by, r.submitted_at
        FROM route_revision_items i JOIN route_revisions r USING(revision_id)
        WHERE i.crew=? ORDER BY i.sequence
    """, (crew,)).fetchall()
    active = active_release(db)
    active_row = None
    active_version = 0
    if active:
        active_version = active["version"]
        active_row = db.execute("SELECT * FROM route_release_rows WHERE release_version=? AND crew=?",
                                (active_version, crew)).fetchone()
    release_roots = db.execute(
        "SELECT MIN(release_version) AS first_release, record_id, revision_id "
        "FROM route_release_rows WHERE crew=? GROUP BY record_id, revision_id", (crew,)).fetchall()
    adopted_releases = {(row["record_id"], row["revision_id"]): row["first_release"]
                        for row in release_roots}
    records = []
    for row in rows:
        key = (row["record_id"], row["revision_id"])
        adopted_now = bool(active_row and active_row["record_id"] == row["record_id"]
                           and active_row["revision_id"] == row["revision_id"])
        records.append({
            "record_id": row["record_id"], "revision_id": row["revision_id"],
            "base_version": row["base_version"], "change": row["change_kind"],
            "route_label": row["route_label"], "origin": row["origin"],
            "signed_by": row["signed_by"], "signed_at": row["signed_at"], "note": row["note"],
            "revision_status": row["revision_status"],
            "revision_release": row["revision_release"],
            "adopted": adopted_now,
            "adopted_release": adopted_releases.get(key),
        })
    current = None
    current_record_id = None
    if active_row:
        current = _release_crew(active_row)
        current_record_id = active_row["record_id"]
    else:
        source = feeds.active(db, required=False)
        if source and source.get("feed"):
            base_pub = publication(db, source["version"])
            for row in feeds.rows(db, base_pub["feed"]):
                if row["id"] == crew:
                    current = {"crew": crew, "state": "route", "route": row,
                               "record": {"record_id": f"source:{source['version']}:{crew}",
                                          "revision_id": None, "signed_by": None,
                                          "origin": "source-feed", "route_label": None, "state": "route"}}
                    current_record_id = current["record"]["record_id"]
    return {"crew": crew, "active_release_version": active_version,
            "current_record_id": current_record_id, "current": current,
            "records": records, "history": records}
