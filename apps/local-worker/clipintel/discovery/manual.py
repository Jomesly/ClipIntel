"""Durable user-owned links and selections, independent of provider readiness."""
import base64
import binascii
import json
import sqlite3
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from clipintel.management.errors import ManagementError
from .manual_models import ManualInput, SegmentInput
from .manual_urls import normalize_manual_link
from .models import stamp, utc
from .store import DiscoveryStore, digest


_META = ("platform_id", "source_id", "title", "notes", "priority", "creator_ids", "group_ids")
_MANILA = ZoneInfo("Asia/Manila")


def _validate(model, value):
    try:
        return model.model_validate(value).model_dump(mode="json")
    except ValidationError:
        raise ManagementError(422, "validation", "Check the manual input fields.") from None


def _identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise ManagementError(422, "identifier", "Use a valid record UUID.") from None


def _operation_key(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 200 or any(not 33 <= ord(c) <= 126 for c in value):
        raise ManagementError(422, "idempotency_key", "Use a nonempty opaque operation key of at most 200 visible ASCII characters.")
    return value


class ManualDiscoveryService:
    def __init__(self, store):
        self.discovery = store if isinstance(store, DiscoveryStore) else DiscoveryStore(store)
        self.store, self.db, self.owner = self.discovery.store, self.discovery.db, self.discovery.owner
        self.manager = self.discovery.manager
        self.origin = "fixture" if self.discovery.provenance == "fixture" else "user"

    def _row(self, link_id):
        row = self.db.execute("SELECT * FROM manual_links WHERE owner_id=? AND id=?", (self.owner, _identifier(link_id))).fetchone()
        if row is None:
            raise ManagementError(404, "not_found", "Manual link not found for this owner.")
        return dict(row)

    def get(self, link_id):
        row = self._row(link_id)
        row.pop("owner_id")
        for kind in ("creator", "group"):
            row[kind + "_ids"] = [r[0] for r in self.db.execute(
                f"SELECT {kind}_id FROM manual_link_{kind}s WHERE owner_id=? AND link_id=? ORDER BY {kind}_id", (self.owner, row["id"]))]
        segments = []
        for record in self.db.execute("SELECT * FROM manual_segments WHERE owner_id=? AND link_id=? ORDER BY start_ms,end_ms,id", (self.owner, row["id"])):
            segment = dict(record)
            segment.pop("owner_id")
            segment["selection_state"] = "start-only" if segment["end_ms"] is None else "bounded"
            segments.append(segment)
        row["segments"] = segments
        row["selection_state"] = "none" if not segments else segments[0]["selection_state"] if len(segments) == 1 else "multiple"
        row["fixture"] = row["origin"] == "fixture"
        # Optional references are provider-owned and never hydrate user fields.
        return row

    def _input(self, data):
        clean = _validate(ManualInput, data)
        clean["creator_ids"] = sorted(set(clean["creator_ids"]))
        clean["group_ids"] = sorted(set(clean["group_ids"]))
        if clean["source_id"] is not None:
            try:
                source = self.manager._row("sources", clean["source_id"])
            except ManagementError:
                raise ManagementError(403, "foreign_reference", "Reference is unavailable to this owner.") from None
            if clean["platform_id"] is not None and clean["platform_id"] != source["platform_id"]:
                raise ManagementError(422, "source_platform", "The source and platform must match.")
            clean["platform_id"] = source["platform_id"]
        normalized = normalize_manual_link(clean["url"], clean["start_ms"], clean["end_ms"])
        return clean, normalized

    def _references(self, clean, normalized, current=None):
        current = current or {}
        for kind in ("creator", "group"):
            for entity_id in clean[kind + "_ids"]:
                lookup = self.manager._row if entity_id in current.get(kind + "_ids", []) else self.manager._reference
                lookup(kind + "s", entity_id)
        if clean["source_id"] is not None:
            lookup = self.manager._row if clean["source_id"] == current.get("source_id") else self.manager._reference
            lookup("sources", clean["source_id"])
        if clean["platform_id"] is not None:
            lookup = self.manager._row if clean["platform_id"] == current.get("platform_id") else self.manager._reference
            lookup("platforms", clean["platform_id"])
        if normalized.provider_namespace and clean["platform_id"]:
            adapter = self.manager._row("platforms", clean["platform_id"])["adapter_key"]
            if adapter and adapter != normalized.provider_namespace:
                raise ManagementError(422, "source_platform", "The public link and configured adapter must match.")

    def _payload(self, kind, clean, normalized):
        return {"operation": kind, "canonical_identity": normalized.canonical_identity,
                "start_ms": normalized.start_ms, "end_ms": normalized.end_ms,
                **{key: clean[key] for key in _META}}

    def _replay(self, key, fingerprint):
        existing = self.db.execute("SELECT payload_digest,result_json FROM manual_operations WHERE owner_id=? AND idempotency_key=?", (self.owner, key)).fetchone()
        if existing is None:
            return None
        if existing["payload_digest"] != fingerprint:
            raise ManagementError(409, "idempotency_conflict", "This operation key was already used for different input.")
        if not existing["result_json"]:
            raise ManagementError(409, "operation_unavailable", "The saved operation result is unavailable.")
        return json.loads(existing["result_json"])

    def _record_operation(self, key, fingerprint, link_id, segment_id, result, now):
        rendered=json.dumps(result,ensure_ascii=False)
        # Durable replay stores the whole response, including existing selections.
        # Reserve for that actual payload plus B-tree/WAL/page overhead before writing.
        self.discovery.capacity(reservation=65_536+4*len(rendered.encode('utf-8')))
        self.db.execute("INSERT INTO manual_operations(owner_id,idempotency_key,payload_digest,link_id,segment_id,result_json,created_at) VALUES(?,?,?,?,?,?,?)",
                        (self.owner, key, fingerprint, link_id, segment_id, rendered, stamp(now)))

    def _reserve_operation(self,result):
        self.discovery.capacity(reservation=65_536+4*len(json.dumps(result,ensure_ascii=False).encode('utf-8')))

    def _associations(self, link_id, clean):
        for kind in ("creator", "group"):
            self.db.execute(f"DELETE FROM manual_link_{kind}s WHERE owner_id=? AND link_id=?", (self.owner, link_id))
            self.db.executemany(f"INSERT INTO manual_link_{kind}s(owner_id,link_id,{kind}_id) VALUES(?,?,?)", [(self.owner, link_id, value) for value in clean[kind + "_ids"]])

    def _segment(self, link, normalized, now):
        if normalized.start_ms is None:
            return None, False
        existing = self.db.execute("SELECT id FROM manual_segments WHERE owner_id=? AND link_id=? AND start_ms=? AND end_ms IS ?", (self.owner, link["id"], normalized.start_ms, normalized.end_ms)).fetchone()
        if existing:
            return existing[0], False
        segment_id = str(uuid4())
        self.db.execute("INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,revision,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (segment_id, self.owner, link["id"], normalized.start_ms, normalized.end_ms, normalized.selection_method, link["origin"], 1, stamp(now)))
        return segment_id, True

    def create(self, data, idempotency_key, now):
        key = _operation_key(idempotency_key)
        with self.store.transaction():
            clean, normalized = self._input(data)
            fingerprint = digest(self._payload("create", clean, normalized))
            replay = self._replay(key, fingerprint)
            if replay is not None:
                return replay
            self._references(clean, normalized)
            self._reserve_operation(clean)
            current = self.db.execute("SELECT id FROM manual_links WHERE owner_id=? AND canonical_identity=?", (self.owner, normalized.canonical_identity)).fetchone()
            created = current is None
            if created:
                link_id = str(uuid4())
                local = utc(now).astimezone(_MANILA)
                self.db.execute("INSERT INTO manual_links(id,owner_id,platform_id,source_id,url,canonical_identity,title,notes,discovered_at,discovery_date,discovery_time,priority,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (link_id, self.owner, clean["platform_id"], clean["source_id"], normalized.typed_url, normalized.canonical_identity, clean["title"], clean["notes"], stamp(now), local.strftime("%Y-%m-%d"), local.strftime("%H%M%S"), clean["priority"], self.origin))
                self._associations(link_id, clean)
                link = self.get(link_id)
            else:
                link = self.get(current[0])
                link_id = link["id"]
                if any(link[field] != clean[field] for field in _META):
                    raise ManagementError(409, "duplicate_conflict", "This link exists with different details. Review it and use an explicit revision-checked update.")
                self._reserve_operation(link)
            segment_id, new_segment = self._segment(link, normalized, now)
            if new_segment and not created:
                self.db.execute("UPDATE manual_links SET revision=revision+1 WHERE owner_id=? AND id=?", (self.owner, link_id))
            if created or new_segment:
                revision = 1 if created else link["revision"] + 1
                self.manager._audit("manual_links", link_id, revision, "create" if created else "select", list(clean) if created else ["segments"])
            result = self.get(link_id)
            self._record_operation(key, fingerprint, link_id, segment_id, result, now)
            return result

    def update(self, link_id, patch, expected_revision, now):
        if not isinstance(patch, dict) or not patch or set(patch) - {"url", *_META}:
            raise ManagementError(422, "validation", "Supply supported manual-link fields to update.")
        with self.store.transaction():
            current = self.get(link_id)
            self.manager._expect(current, expected_revision)
            clean, normalized = self._input({key: current[key] for key in ("url", *_META)} | patch)
            self._references(clean, normalized, current)
            identity_changed = normalized.canonical_identity != current["canonical_identity"]
            if identity_changed and current["segments"]:
                raise ManagementError(409, "selection_conflict", "Create a new link for different footage; existing selections retain their original source.")
            if normalized.start_ms is not None and not any(segment["start_ms"] == normalized.start_ms for segment in current["segments"]):
                raise ManagementError(409, "selection_conflict", "Add timestamp selections through the explicit selection operation.")
            self.discovery.capacity(reservation=30_000)
            try:
                self.db.execute("UPDATE manual_links SET platform_id=?,source_id=?,url=?,canonical_identity=?,title=?,notes=?,priority=?,revision=revision+1 WHERE owner_id=? AND id=?",
                                (clean["platform_id"], clean["source_id"], normalized.typed_url, normalized.canonical_identity, clean["title"], clean["notes"], clean["priority"], self.owner, current["id"]))
            except sqlite3.IntegrityError:
                raise ManagementError(409, "duplicate_conflict", "The target manual link already exists.") from None
            self._associations(current["id"], clean)
            if "url" in patch or "source_id" in patch or "platform_id" in patch:
                # Attachment requires an explicitly authorized provider scope;
                # this offline service never creates one implicitly.
                self.db.execute("DELETE FROM manual_content_references WHERE owner_id=? AND link_id=?", (self.owner, current["id"]))
            self.manager._audit("manual_links", current["id"], current["revision"]+1, "update", list(patch))
            return self.get(current["id"])

    def add_segment(self, link_id, data, idempotency_key, now):
        key, link_id = _operation_key(idempotency_key), _identifier(link_id)
        clean = _validate(SegmentInput, data)
        fingerprint = digest({"operation": "segment", "link_id": link_id, **clean})
        with self.store.transaction():
            replay = self._replay(key, fingerprint)
            if replay is not None:
                return replay
            link = self.get(link_id)
            self.manager._expect(link, clean["expected_link_revision"])
            selection_url = ("https://www.youtube.com/watch?v=" + link["canonical_identity"].removeprefix("youtube:")
                             if link["canonical_identity"].startswith("youtube:") else link["url"])
            normalized = normalize_manual_link(selection_url, clean["start_ms"], clean["end_ms"])
            # Identity does not need to be re-derived for a separately selected
            # timestamp; only the public URL and strict bounds are validated.
            self._reserve_operation(link)
            segment_id, created = self._segment(link, normalized, now)
            if created:
                self.db.execute("UPDATE manual_links SET revision=revision+1 WHERE owner_id=? AND id=?", (self.owner, link_id))
                self.manager._audit("manual_links", link_id, link["revision"]+1, "select", ["segments"])
            result = self.get(link_id)
            self._record_operation(key, fingerprint, link_id, segment_id, result, now)
            return result

    def list(self, *, limit=50, cursor=None, source_id=None, creator_id=None, group_id=None):
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ManagementError(422, "page_limit", "Page size must be between 1 and 200.")
        filters = {name: _identifier(value) if value is not None else None for name, value in (("source_id", source_id), ("creator_id", creator_id), ("group_id", group_id))}
        where, values = ["l.owner_id=?"], [self.owner]
        if filters["source_id"]:
            where.append("l.source_id=?")
            values.append(filters["source_id"])
        for kind in ("creator", "group"):
            if filters[kind+"_id"]:
                where.append(f"EXISTS(SELECT 1 FROM manual_link_{kind}s a WHERE a.owner_id=l.owner_id AND a.link_id=l.id AND a.{kind}_id=?)")
                values.append(filters[kind+"_id"])
        scope = digest({"owner": self.owner, **filters})
        predicate = " AND ".join(where)
        total = self.db.execute("SELECT count(*) FROM manual_links l WHERE " + predicate, values).fetchone()[0]
        if cursor is not None:
            try:
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 512:
                    raise ValueError()
                decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True).decode("utf-8"))
                if set(decoded) != {"scope", "key"} or decoded["scope"] != scope or not isinstance(decoded["key"], list) or len(decoded["key"]) != 2:
                    raise ValueError()
                when, entity = decoded["key"]
                if not isinstance(when, str) or stamp(when) != when or str(UUID(entity)) != entity:
                    raise ValueError()
            except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, AttributeError):
                raise ManagementError(422, "cursor", "Invalid or mismatched manual-link cursor.") from None
            predicate += " AND (l.discovered_at,l.id)<(?,?)"
            values.extend((when, entity))
        rows = self.db.execute("SELECT l.id,l.discovered_at FROM manual_links l WHERE " + predicate + " ORDER BY l.discovered_at DESC,l.id DESC LIMIT ?", (*values, limit+1)).fetchall()
        items = [self.get(row["id"]) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit-1]
            next_cursor = base64.urlsafe_b64encode(json.dumps({"scope": scope, "key": [last["discovered_at"], last["id"]]}, separators=(",", ":")).encode()).decode()
        return {"items": items, "total": total, "next_cursor": next_cursor}
