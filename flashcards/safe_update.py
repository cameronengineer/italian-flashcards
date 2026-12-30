"""An opt-in, progress-preserving migration for existing v4 notes.

Use a frozen, pre-migration generator snapshot and a fresh collection backup.
Nothing here imports a package, changes a template, moves, schedules, retires
or suspends a card. Tag changes and new keys each require separate opt-in.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass

from . import reconcile
from .anki import chunks, invoke
from .model import MODEL_NAME, FIELDS
from .ownership import managed_tag, OWNER_TAG
from .quality import require_current_notes

PRESENTATION_FIELDS = frozenset({"Labels", "Details", "Forms", "Hint"})


def digest(fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Edit:
    note_id: int
    key: str
    before: str
    after: dict
    changes: dict
    tags_before: frozenset
    tags_after: frozenset
    cards: frozenset


def review(plan, baseline, *, profile, allowed, additions=frozenset(), tag_changes=frozenset()):
    """Pure preflight against known before-values, accepting an idempotent retry."""
    if not profile or profile != plan.profile or not set(allowed) <= PRESENTATION_FIELDS:
        raise ValueError("Wrong profile or unsafe field selection")
    if any(
        (
            plan.model != "ok",
            plan.conflicts,
            plan.retire,
            plan.move,
            plan.suspend,
            plan.media,
            plan.away,
            plan.skipped,
            plan.waiting,
        )
    ):
        raise ValueError("Migration would affect other cards, decks, model or media")
    adding = {a["fields"]["Key"] for a in plan.add}
    if len(adding) != len(plan.add) or not adding <= additions or adding & baseline.keys():
        raise ValueError("Unexpected new keys")
    if set(plan.v4) & adding or set(plan.v4) | adding != baseline.keys() | additions:
        raise ValueError("Missing or unexpected Anki keys")
    edits = []
    for n, target in plan.update:
        if n.key not in baseline or OWNER_TAG not in n.tags or not n.cards:
            raise ValueError(f"Unowned or unexpected note {n.key}")
        nid, before, managed = baseline[n.key]
        if nid != n.note_id or digest(n.fields) not in (before, digest(target["fields"])):
            raise ValueError(f"Changed note {n.key}")
        changed = {k: v for k, v in target["fields"].items() if n.fields.get(k) != v}
        if not changed.keys() <= set(allowed) or target["fields"].keys() != n.fields.keys():
            raise ValueError(f"Unapproved fields for {n.key}")
        current, wanted = frozenset(n.tags), frozenset(target["tags"])
        if current != wanted and (
            n.key not in tag_changes
            or {t for t in current if managed_tag(t)} != managed
            or not all(managed_tag(t) for t in current ^ wanted)
        ):
            raise ValueError(f"Unexpected tag change {n.key}")
        edits.append(
            Edit(nid, n.key, digest(n.fields), target["fields"], changed, current, wanted, frozenset(n.cards))
        )
    return edits


def baseline_rows(conn):
    return {
        key: (nid, digest(json.loads(fields)), set(tags.split()))
        for key, nid, fields, tags in conn.execute(
            "SELECT n.key,i.note_id,n.fields_json,n.tags FROM v4_notes n LEFT JOIN identity i ON n.key=i.key WHERE n.ready=1"
        )
    }


def _read(edits, profile, *, after=False):
    if invoke("getActiveProfile") != profile:
        raise RuntimeError("Anki profile changed")
    rows = {n["noteId"]: n for n in invoke("notesInfo", notes=[e.note_id for e in edits]) if n}
    for e in edits:
        n = rows.get(e.note_id, {})
        fields = {k: v["value"] for k, v in n.get("fields", {}).items()}
        if (
            n.get("modelName") != MODEL_NAME
            or digest(fields) != (digest(e.after) if after else e.before)
            or set(n.get("tags", ())) != (e.tags_after if after else e.tags_before)
            or set(n.get("cards", ())) != e.cards
        ):
            raise RuntimeError(f"Collection drift at {e.key}")


def _backup_check(path, edits):
    if not path.is_file() or path.is_symlink():
        raise ValueError("Missing Anki snapshot")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.create_collation(
            "unicase", lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold())
        )
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Damaged snapshot")
        db.execute("SELECT count(*) FROM revlog").fetchone()
        model = db.execute("SELECT id FROM notetypes WHERE name=?", (MODEL_NAME,)).fetchone()
        if (
            not model
            or [r[0] for r in db.execute("SELECT name FROM fields WHERE ntid=? ORDER BY ord", model)]
            != FIELDS
        ):
            raise ValueError("Wrong backup model")
        for edit in edits:
            record = db.execute(
                "SELECT flds FROM notes WHERE id=? AND mid=?", (edit.note_id, model[0])
            ).fetchone()
            cards = frozenset(r[0] for r in db.execute("SELECT id FROM cards WHERE nid=?", (edit.note_id,)))
            if (
                cards != edit.cards
                or not record
                or digest(dict(zip(FIELDS, record[0].split(chr(31)), strict=True))) != edit.before
            ):
                raise ValueError(f"Snapshot mismatch for {edit.key}")


def apply(
    conn,
    plan,
    baseline,
    *,
    profile,
    backup,
    allowed,
    additions=frozenset(),
    tag_changes=frozenset(),
    dry_run=True,
):
    require_current_notes(conn)
    if not reconcile._model_current():
        raise ValueError("Different v4 model")
    edits = review(
        plan, baseline, profile=profile, allowed=allowed, additions=additions, tag_changes=tag_changes
    )
    _backup_check(backup, edits)
    if invoke("getActiveProfile") != profile:
        raise RuntimeError("Anki profile changed")
    for group in chunks(edits, 200):
        _read(group, profile)
    if dry_run:
        return len(edits), len(plan.add)
    for group in chunks(edits, 100):
        _read(group, profile)
        actions = []
        for edit in group:
            if edit.changes:
                actions.append(
                    {
                        "action": "updateNoteFields",
                        "params": {"note": {"id": edit.note_id, "fields": edit.changes}},
                    }
                )
            for action, tags in (
                ("removeTags", edit.tags_before - edit.tags_after),
                ("addTags", edit.tags_after - edit.tags_before),
            ):
                if tags:
                    actions.append(
                        {
                            "action": action,
                            "params": {"notes": [edit.note_id], "tags": " ".join(sorted(tags))},
                        }
                    )
        reconcile._multi(actions)
        _read(group, profile, after=True)
    if plan.add:
        if invoke("getActiveProfile") != profile:
            raise RuntimeError("Anki profile changed")
        rows = [
            {k: v for k, v in n.items() if not k.startswith("_")}
            for n in sorted(plan.add, key=lambda n: n["_sort"])
        ]
        for row in rows:
            if invoke("findNotes", query=reconcile.quote("Key:" + row["fields"]["Key"])):
                raise RuntimeError("New key already exists")
        ids = invoke("addNotes", notes=rows, timeout=300)
        if not all(ids) or len(set(ids)) != len(rows) or len(ids) != len(rows):
            raise RuntimeError("Incomplete additions. Replan before retrying.")
        fields = {nid: n["fields"] for nid, n in zip(ids, rows, strict=True)}
        reconcile._verify_notes(fields)
        with conn:
            for nid, f in fields.items():
                reconcile._record(conn, profile, f["Key"], nid)
    return len(edits), len(plan.add)
