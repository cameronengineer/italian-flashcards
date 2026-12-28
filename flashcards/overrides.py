"""Human overrides and stable sense identities, independent of generated values."""

from __future__ import annotations

import json
import unicodedata

SIMPLE = {"display", "gender", "plural", "english_plural", "ipa", "etymology"}
#: Fields that are not columns of the word: kept out of lexicon/lexemes.jsonl.
#: All are set by the audit: form_prompts {"tense|subject": English} for verb-form
#: cards, form_drops {"tense|subject": reason} for forms that are not natural Italian
#: (a noun phrase's "tense" is its kind and its subject the number: "prep-su|plural"),
#: dropped_examples [film line, …] that show another word (lexicon.film_examples),
#: dropped_warnings ["il porto = port", …] that don't help (kept_warnings),
#: picture: the image_key of a word whose meaning changed after its picture was drawn.
FORM_FIELDS = {"form_prompts", "form_drops"}
DROPPED_LINES = {"dropped_examples", "dropped_warnings"}
OUTSIDE_LEXEME = FORM_FIELDS | DROPPED_LINES | {"picture"}
SUPPORTED = SIMPLE | {"forms", "senses", "fact"} | OUTSIDE_LEXEME


def is_human(conn, lexeme_id: str, field: str) -> bool:
    if conn.execute("SELECT 1 FROM overrides WHERE lexeme_id=? AND field=?", (lexeme_id, field)).fetchone():
        return True
    row = conn.execute("SELECT provenance FROM lexemes WHERE id=?", (lexeme_id,)).fetchone()
    return bool(row and json.loads(row[0] or "{}").get(field) == "human")


def set_override(conn, lexeme_id, field, value, *, reason="JSONL edit", author="human") -> bool:
    """Record a human value for a field; True if it is new or different."""
    if field not in SUPPORTED:
        raise ValueError(f"Unsupported human field {field!r}; supported: {sorted(SUPPORTED)}")
    if field in SIMPLE | {"picture"} and value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be text or null")
    if field in {"forms", "fact"} and not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    if field in DROPPED_LINES and not (
        isinstance(value, list) and value and all(isinstance(v, str) and v for v in value)
    ):
        raise ValueError(f"{field} must be a list of lines")
    if field in FORM_FIELDS and (
        not isinstance(value, dict)
        or any(k.count("|") != 1 or not isinstance(v, str) or not v.strip() for k, v in value.items())
    ):
        raise ValueError(f'{field} must map "tense|subject" to nonempty text')
    if field == "senses":
        if (
            not isinstance(value, list)
            or not value
            or any(not isinstance(s, dict) or not (s.get("prompt") or "").strip() for s in value)
        ):
            raise ValueError("Human senses require nonempty prompts")
    cursor = conn.execute(
        """INSERT INTO overrides(lexeme_id,field,value_json,author,reason) VALUES(?,?,?,?,?)
        ON CONFLICT(lexeme_id,field) DO UPDATE SET value_json=excluded.value_json,
        author=excluded.author,reason=excluded.reason,version=overrides.version+1,updated_at=CURRENT_TIMESTAMP
        WHERE overrides.value_json != excluded.value_json
        OR (excluded.author='human' AND overrides.author!='human')""",
        (lexeme_id, field, json.dumps(value, ensure_ascii=False), author, reason),
    )
    return cursor.rowcount > 0


def stored_by(conn, lexeme_id, field, value) -> str | None:
    """Who stored this very value for the field, or None if it is a new value.

    The value is as read back from lexicon/lexemes.jsonl, which leaves out what
    only matters while an edit is taken in (same_meaning, empty keys).
    """
    row = conn.execute(
        "SELECT value_json, author FROM overrides WHERE lexeme_id=? AND field=?", (lexeme_id, field)
    ).fetchone()
    if not row:
        return None
    old = json.loads(row[0])
    if field == "fact":
        old, value = ([(f or {}).get(k) or None for k in ("text", "kind")] for f in (old, value))
    elif field == "senses":
        keys = ("idx", "prompt", "hint", "register", "note", "also", "source_id", "features")
        old, value = ([[s.get(k) or None for k in keys] for s in v or []] for v in (old, value))
    return row[1] if (old or None) == (value or None) else None


def _normal(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def save_senses(conn, lexeme_id, values, provenance):
    """Store a word's meanings. The first is the main meaning and always idx 0;
    further meanings keep the idx of the old meaning they match (by dictionary
    source or wording), else get a new one.

    Human edits may explicitly retain idx with same_meaning=true.
    """
    from .util import md5_hex

    old = [dict(r) for r in conn.execute("SELECT * FROM senses WHERE lexeme_id=? ORDER BY idx", (lexeme_id,))]
    by_idx = {s["idx"]: s for s in old}
    by_prompt = {_normal(s["prompt"]): s for s in old}
    by_source = {
        s["source_id"]: s
        for s in old
        if s["source_id"] and not s["source_id"].startswith(("legacy:", "unverified:", "input:"))
    }
    next_idx = max(by_idx, default=-1) + 1
    wanted, claimed, prompts = [], set(), set()
    for value in values:
        s = dict(value)
        prompt = s["prompt"].strip()
        source = s.get("source_id")
        signature = (_normal(prompt), source)
        if signature in prompts:
            continue
        prompts.add(signature)
        match = by_source.get(source) or by_prompt.get(_normal(prompt))
        if provenance == "human" and "idx" in s:
            previous = by_idx.get(int(s["idx"]))
            if previous and _normal(previous["prompt"]) != _normal(prompt) and not s.get("same_meaning"):
                raise ValueError(
                    "Rewording an explicit sense idx requires same_meaning=true after review; omit idx for a new meaning"
                )
            match = previous
        # The same words can still refer to different dictionary senses.
        if (
            match
            and source
            and match["source_id"]
            and source != match["source_id"]
            and not match["source_id"].startswith(("legacy:", "unverified:", "input:"))
        ):
            match = None
        idx = match["idx"] if match else next_idx
        if not match:
            next_idx += 1
        if idx in claimed:
            raise ValueError("Repeated sense identity in response")
        claimed.add(idx)
        source = (
            source
            or (match["source_id"] if match else None)
            or "unverified:" + md5_hex(lexeme_id + ":" + _normal(prompt))
        )
        # Legacy IDs cannot be used to smuggle a new meaning onto an old idx.
        if not match and source.startswith("legacy:"):
            source = "unverified:" + md5_hex(lexeme_id + ":" + _normal(prompt))
        context = s.get("context") or (match["context"] if match else None)
        if isinstance(context, (dict, list)):
            context = json.dumps(context, ensure_ascii=False, sort_keys=True)
        feats = s.get("features", json.loads(match["features"] or "{}") if match else {})
        from .tasks import SENSE_FEATURES
        from .validation import validate

        validate(feats, {**SENSE_FEATURES, "required": []}, "sense.features")
        wanted.append(
            [idx, prompt, s, source, context, json.dumps(feats, ensure_ascii=False, sort_keys=True)]
        )
    # The first meaning is the card's main meaning and always idx 0, so its note
    # keys (vocab:<id>:0, verb forms, noun phrases) never change when a new answer
    # picks another dictionary sense: the existing Anki notes are updated in place.
    if wanted and wanted[0][0] != 0:
        # Swap places with whatever held idx 0, keeping the old meaning (archived
        # or not) under the new main meaning's former idx.
        moved = wanted[0][0]
        conn.execute("UPDATE senses SET idx=-1 WHERE lexeme_id=? AND idx=0", (lexeme_id,))
        conn.execute("UPDATE senses SET idx=0 WHERE lexeme_id=? AND idx=?", (lexeme_id, moved))
        conn.execute("UPDATE senses SET idx=? WHERE lexeme_id=? AND idx=-1", (moved, lexeme_id))
        for other in wanted[1:]:
            if other[0] == 0:
                other[0] = moved
        wanted[0][0] = 0
    conn.execute("UPDATE senses SET active=0 WHERE lexeme_id=?", (lexeme_id,))
    for idx, prompt, s, source, context, feats in wanted:
        conn.execute(
            """INSERT INTO senses(lexeme_id,idx,prompt,hint,register,note,also,provenance,active,source_id,context,features)
            VALUES(?,?,?,?,?,?,?,?,1,?,?,?) ON CONFLICT(lexeme_id,idx) DO UPDATE SET
            prompt=excluded.prompt,hint=excluded.hint,register=excluded.register,note=excluded.note,
            also=excluded.also,provenance=excluded.provenance,active=1,source_id=excluded.source_id,
            context=excluded.context,features=excluded.features""",
            (
                lexeme_id,
                idx,
                prompt,
                s.get("hint"),
                s.get("register"),
                s.get("note"),
                s.get("also"),
                provenance,
                source,
                context,
                feats,
            ),
        )


def apply(conn, lexeme_id: str | None = None):
    sql = "SELECT * FROM overrides" + (" WHERE lexeme_id=?" if lexeme_id else "")
    for row in conn.execute(sql, (lexeme_id,) if lexeme_id else ()).fetchall():
        lid, field, value = row["lexeme_id"], row["field"], json.loads(row["value_json"])
        if field in SIMPLE:
            conn.execute(f"UPDATE lexemes SET {field}=? WHERE id=?", (value, lid))
        elif field == "forms":
            conn.execute(
                "UPDATE lexemes SET forms_json=? WHERE id=?", (json.dumps(value, ensure_ascii=False), lid)
            )
        elif field == "senses":
            save_senses(conn, lid, value, "human")
        elif field == "picture":
            conn.execute("UPDATE lexemes SET image_key=? WHERE id=?", (value, lid))
            continue
        elif field in OUTSIDE_LEXEME:
            apply_form_prompts(conn, lid)
            continue
        elif field == "fact":
            from .facts import row_key

            lemma = conn.execute("SELECT lemma FROM lexemes WHERE id=?", (lid,)).fetchone()[0]
            conn.execute(
                # 'keep': a corrected fact needs no further fact check.
                "INSERT OR REPLACE INTO word_facts(word,has_fact,kind,fact,confidence,model,checked) VALUES(?,?,?,?,?,?,'keep')",
                (
                    row_key(conn, lid, lemma),
                    bool(value.get("text")),
                    value.get("kind"),
                    value.get("text"),
                    value.get("confidence", 1),
                    "human",
                ),
            )
        prov = json.loads(
            conn.execute("SELECT provenance FROM lexemes WHERE id=?", (lid,)).fetchone()[0] or "{}"
        )
        prov[field] = "human"
        conn.execute("UPDATE lexemes SET provenance=? WHERE id=?", (json.dumps(prov, sort_keys=True), lid))


def phrase_changes(conn, field: str) -> dict[tuple[str, str, str], str]:
    """The audit's changes to noun-phrase cards: (word id, kind, number) → the
    English ("form_prompts") or why the phrase was dropped ("form_drops")."""
    out = {}
    for lid, value in conn.execute("SELECT lexeme_id, value_json FROM overrides WHERE field=?", (field,)):
        for key, text in json.loads(value).items():
            kind, number = key.split("|")
            if "-" in kind:
                out[lid, kind, number] = text
    return out


def kept_warnings(conn, found: dict[str, dict[str, list[tuple[str, str]]]]) -> dict:
    """``confusables.find``'s boxes without the lines the audit took off a word."""
    dropped = {
        r[0]: set(json.loads(r[1]))
        for r in conn.execute("SELECT lexeme_id, value_json FROM overrides WHERE field='dropped_warnings'")
    }
    return {
        lid: {
            box: [(it, en) for it, en in lines if f"{it} = {en}" not in dropped.get(lid, ())]
            for box, lines in boxes.items()
        }
        for lid, boxes in found.items()
    }


def own_facts(conn) -> dict[str, dict]:
    """word id → the fact that is its alone, shaped like a ``word_facts`` row: its
    correction, else the row under its own id.

    Other rows are per spelling, so ci (us) and ci (there) would share one; a
    word's own fact always goes before the shared row. A fact that was taken off,
    or that the word doesn't have, reads as dropped.
    """
    from .settings import settings

    out = {}
    for r in conn.execute("SELECT f.* FROM word_facts f JOIN lexemes l ON l.id=f.word"):
        shown = r["has_fact"] and (r["confidence"] or 0) >= settings.facts.min_confidence
        out[r["word"]] = {
            **{k: r[k] for k in ("kind", "fact", "confidence", "checked_text")},
            "checked": r["checked"] if shown else "drop",
        }
    for lid, value in conn.execute("SELECT lexeme_id, value_json FROM overrides WHERE field='fact'"):
        v = json.loads(value)
        out[lid] = {
            "kind": v.get("kind"),
            "fact": v.get("text"),
            "confidence": v.get("confidence", 1),
            "checked": "keep" if v.get("text") else "drop",
            "checked_text": None,
        }
    return out


def apply_form_prompts(conn, lexeme_id: str) -> None:
    """Put the audit's corrections to a verb's forms back over whatever Claude last
    wrote: corrected English prompts, and forms dropped as not natural Italian."""
    stored = {
        r[0]: json.loads(r[1])
        for r in conn.execute(
            "SELECT field, value_json FROM overrides WHERE lexeme_id=? AND field IN ('form_prompts','form_drops')",
            (lexeme_id,),
        )
    }
    for key, english in stored.get("form_prompts", {}).items():
        tense, person = key.split("|")
        conn.execute(
            "UPDATE form_prompts SET english=? WHERE lexeme_id=? AND tense=? AND person=?",
            (english, lexeme_id, tense, person),
        )
    if stored.get("form_drops"):
        sense = conn.execute(
            "SELECT source_id FROM senses WHERE lexeme_id=? AND active=1 ORDER BY idx LIMIT 1", (lexeme_id,)
        ).fetchone()
        for key, reason in stored["form_drops"].items():
            tense, person = key.split("|")
            if "-" in tense:  # a noun phrase: read by notes.nphrase_notes
                continue
            conn.execute(
                "INSERT OR REPLACE INTO form_exclusions(lexeme_id,tense,person,source_id,reason) VALUES(?,?,?,?,?)",
                (lexeme_id, tense, person, sense[0] if sense else None, reason),
            )
