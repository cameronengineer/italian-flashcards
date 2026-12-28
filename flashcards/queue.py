"""The durable AI job queue.

``plan(conn)`` works out what still needs AI — prompts/verification/facts
for new roots, English prompts for verb forms, disambiguation hints for
prompts several words share, and images — and records it in ``ai_jobs``
in **study order** (deadline lists first). ``drain(conn)`` works through
the queue in batches: Claude (``claude -p``) for text, Codex for images.
When one of them can't be reached, its jobs go back to the queue and are tried
again later while the other carries on; the queue survives interruptions, so
``flashcards work`` simply carries on next time.

Builds never wait for the queue: cards are made from whatever is ready.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
import threading
from uuid import uuid4
from pathlib import Path
import tempfile
import time
import traceback
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime

from . import codex, kaikki, overrides, report, semantics
from .db import transaction
from .runtime import writer_lock
from .validation import validate
from .assets import record
from .ai import AI, AIUnavailable, AIResponseError, Gate, LimitReached, gate, limit_reached
from .pool import STOP
from .settings import settings
from .facts import normalise as fact_key, row_key as fact_row_key
from .italian import definite_article, gives_away, with_article
from .planning import CARD_ROOTS, study_order, full_form_verbs, verb_forms
from .lexicon import film_examples, film_line_key, image_exists, tidy_line
from .tasks import (
    CUE_CHECK,
    DISAMBIGUATE,
    FACT_CHECK,
    FILM_GLOSS,
    FILM_LINE,
    LEXEME_ENRICH,
    NOUN_NUMBER,
    PHRASE_ENRICH,
    VERB_PROMPTS,
)
from .util import md5_hex, print_banner

#: Items per Claude call, per job kind (settings.toml [ai.batch_sizes] overrides).
#: Filled from ``KINDS`` below.
BATCH: dict[str, int] = {}
#: Parts of speech whose cards need no Claude answer.
DETERMINISTIC_POS = ("num", "letter")


# ── Planning ───────────────────────────────────────────────────────────────


#: 2: the model is no longer part of a job's identity.
#: 3: nor is the wording of the prompt or the answer schema (see ``_fingerprint``).
#: 4: nor are inputs the answer doesn't depend on (``JobKind.depends_on``).
FINGERPRINT_VERSION = "4"


def _fingerprint(kind: str, payload: dict) -> str:
    """Hash of what a job is asked about: the inputs its answer depends on, its
    kind's ``version`` and ``[ai] task_version``.

    Deliberately left out:

    * what a correction or another list changes (``JobKind.depends_on``): Claude
      is told a word's article, plural and film lines, but its finished answer
      stays right when you or the audit correct them, or a new film uses the word;
    * the model — switching models only affects work still to do;
    * the prompt wording and the answer schema — fixing a typo in a rule must
      not reopen thousands of finished jobs. To redo one kind after a change
      that matters, bump its ``JobKind.version``; to redo everything (say with
      a stronger model), bump ``task_version`` in settings.toml.
    """
    spec = KINDS[kind]
    if not spec.text:
        return md5_hex(json.dumps(payload, sort_keys=True))
    if callable(spec.depends_on):
        inputs = spec.depends_on(payload)
    else:
        inputs = {k: payload.get(k) for k in spec.depends_on or payload}
    return md5_hex(
        json.dumps(
            {
                "kind": kind,
                "kind_version": spec.version,
                "version": settings.ai.task_version,
                "input": inputs,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


def _word_question(payload: dict) -> dict:
    """What a word's answer depends on: the word and its dictionary meanings.

    Its article, gender, plural and forms follow from those (or were corrected),
    and its lists only add examples."""
    ids = payload.get("_meaning_ids", {})
    candidates = payload.get("meaning_evidence", {}).get("candidates", [])
    return {
        "id": payload["id"],
        "meanings": sorted(
            c["glosses"] for c in candidates if ids.get(c["source_id"], "").startswith("dictionary:")
        ),
    }


def _verb_question(payload: dict) -> dict:
    """What the English of a verb's forms depends on: its meaning and which forms
    there are, not how the Italian is spelled or which auxiliary it takes."""
    return {
        **{k: payload.get(k) for k in ("id", "meaning", "source_id")},
        "usage": {k: v for k, v in (payload.get("usage") or {}).items() if k != "auxiliary"},
        "forms": {tense: sorted(persons) for tense, persons in payload.get("forms", {}).items()},
    }


def _gloss_edited(before: dict, payload: dict) -> bool:
    """Did a list the word was already in change its own English for it? (A list
    added or taken out is no reason to ask again: the word has its answer.)"""
    old, new = (p.get("_glosses") or {} for p in (before, payload))
    return any(
        set(old[l]) - set(new[l]) and set(new[l]) - set(old[l])  # not just a row more or less
        for l in old.keys() & new.keys()
    )


def _fact_moved(before: dict, payload: dict) -> bool:
    """Does a checked fact now belong to another word with its spelling (saggio: the
    essay, then wise)? "Not about this word" was said of the other one. A corrected
    article or meaning changes one of the two, another word both."""
    return all(before.get(k) != payload[k] for k in ("italian", "meaning"))


def _upgrade_fingerprints(conn, version: str | None) -> None:
    """A new fingerprint formula: record every job's fingerprint again without reopening
    it. They are made from the inputs stored with each job, so an input that changes
    in the same run still counts. (Older versions' stored inputs can't be compared.)"""
    jobs = conn.execute("SELECT id, kind, payload FROM ai_jobs WHERE fingerprint IS NOT NULL").fetchall()
    conn.executemany(
        "UPDATE ai_jobs SET fingerprint=? WHERE id=?",
        [
            (
                _fingerprint(j["kind"], json.loads(j["payload"]))
                if version == "3" and j["payload"] and j["kind"] in KINDS
                else None,
                j["id"],
            )
            for j in jobs
        ],
    )
    conn.execute("INSERT OR REPLACE INTO metadata VALUES('fingerprint_version',?)", (FINGERPRINT_VERSION,))


def _enqueue(conn, kind, subject, priority, payload, *, reopen=False):
    previous = conn.execute("SELECT * FROM ai_jobs WHERE kind=? AND subject=?", (kind, subject)).fetchone()
    if previous and previous["status"] == "running":
        return False  # its worker's until it is finished; the next plan compares its input
    fingerprint = _fingerprint(kind, payload)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if previous is None:
        conn.execute(
            "INSERT INTO ai_jobs(kind,subject,priority,payload,fingerprint) VALUES(?,?,?,?,?)",
            (kind, subject, priority, encoded, fingerprint),
        )
        return True
    also = KINDS[kind].reopens
    changed = previous["fingerprint"] is not None and (
        previous["fingerprint"] != fingerprint
        or bool(
            also
            and previous["payload"]
            and encoded != previous["payload"]
            and also(json.loads(previous["payload"]), payload)
        )
    )
    # ``reopen`` revives finished work whose output went missing; it never
    # revives a failed job (that would retry it forever) — `retry` does that.
    revive = previous["status"] == "cancelled" or (reopen and previous["status"] == "done")
    status = "pending" if changed or revive else previous["status"]
    if (
        status == previous["status"]
        and priority == previous["priority"]
        and encoded == previous["payload"]
        and fingerprint == previous["fingerprint"]
    ):
        return False  # nothing to record: planning runs often, and most jobs don't change
    conn.execute(
        "UPDATE ai_jobs SET priority=?,payload=?,fingerprint=?,status=?,"
        "attempts=CASE WHEN ? THEN 0 ELSE attempts END,"
        "next_retry_at=CASE WHEN ? THEN NULL ELSE next_retry_at END WHERE id=?",
        (priority, encoded, fingerprint, status, changed or revive, changed or revive, previous["id"]),
    )
    # A word being rewritten keeps its current card (status stays 'ready'):
    # Anki is updated in place when the new answer arrives.
    if changed or revive:
        conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    return status == "pending" and previous["status"] != "pending"


@dataclass
class _Planning:
    """What the planners share during one ``plan`` call."""

    conn: sqlite3.Connection
    order: dict  # lexeme id → study-order priority
    generation_verbs: set  # verbs with full conjugation cards
    selected: set  # every root that has cards
    senses: set  # roots with a written meaning
    dictionary: str  # dictionary version, recorded on word jobs
    added: dict = field(default_factory=lambda: defaultdict(int))  # kind → jobs (re)opened
    #: (kind, subject) wanted now; anything else still pending is cancelled
    #: (e.g. a verb that left the full-forms set, an image that now exists).
    active: set = field(default_factory=set)
    #: Words still being (re)written: what depends on their meaning waits for it.
    unsettled: set = field(default_factory=set)

    def enqueue(self, kind, subject, priority, payload, **kw):
        self.active.add((kind, subject))
        return _enqueue(self.conn, kind, subject, priority, payload, **kw)


def plan(conn):
    """Work out what still needs Claude or Codex and record it in ``ai_jobs``,
    in study order. Each planner below covers one kind of job; a job no
    planner asks for any more is cancelled."""
    stored = conn.execute("SELECT value FROM metadata WHERE key='fingerprint_version'").fetchone()
    if not stored or stored[0] != FINGERPRINT_VERSION:
        _upgrade_fingerprints(conn, stored[0] if stored else None)
    generation_verbs = full_form_verbs(conn)
    p = _Planning(
        conn,
        order=study_order(conn),
        generation_verbs=generation_verbs,
        # Every root that has cards: each listed word Claude hasn't ignored, plus the
        # verbs with full conjugation cards (the model verbs needn't be in a list).
        selected=generation_verbs
        | {
            r[0]
            for r in conn.execute(f"SELECT id FROM lexemes WHERE ignored IS NULL AND id IN ({CARD_ROOTS})")
        },
        senses={r[0] for r in conn.execute("SELECT DISTINCT lexeme_id FROM senses WHERE active=1")},
        dictionary=kaikki.version(),
    )
    _plan_words_and_images(conn, p)
    # Only now: the word planner may have reopened words.
    p.unsettled = _unsettled(conn)
    for planner in (
        _plan_verb_prompts,
        _plan_mistake_images,
        _plan_cue_groups,
        _plan_film_lines,
        _plan_fact_checks,
        _plan_noun_numbers,
        _plan_cue_checks,
    ):
        planner(conn, p)
    for row in conn.execute("SELECT id,kind,subject FROM ai_jobs WHERE status='pending'").fetchall():
        if (row["kind"], row["subject"]) not in p.active:
            conn.execute(
                "UPDATE ai_jobs SET status='cancelled',error='no longer needed' WHERE id=?", (row["id"],)
            )
    conn.commit()
    return dict(p.added)


def _unsettled(conn) -> set:
    """Words still being (re)written: what depends on their meaning (verb prompts,
    cue groups, fact and cue checks) waits for the new answer instead of being
    written twice."""
    return {
        r[0]
        for r in conn.execute(
            "SELECT subject FROM ai_jobs WHERE kind IN ('lexeme_enrich','phrase_enrich') "
            "AND status IN ('pending','running')"
        )
    }


def _plan_words_and_images(conn, p: "_Planning") -> None:
    """Every listed word Claude should write (or re-ask), and each root's picture.

    Pictures wait until a word's meaning is written; numbers and letters need no
    text first."""
    order, selected, senses, dictionary, added, enqueue = (
        p.order,
        p.selected,
        p.senses,
        p.dictionary,
        p.added,
        p.enqueue,
    )
    # Words with cards only: a word that is just in a film (examples_only) gets no AI work.
    for lx in conn.execute(f"SELECT * FROM lexemes WHERE id IN ({CARD_ROOTS})").fetchall():
        # An ignored word has no cards, but is asked again when the task changes
        # (a stronger model may disagree with a weaker one).
        if lx["id"] not in selected and not lx["ignored"]:
            continue
        pri = order[lx["id"]]
        if lx["pos"] not in DETERMINISTIC_POS:
            kind = "phrase_enrich" if lx["pos"] == "phrase" else "lexeme_enrich"
            payload = (
                {
                    "id": lx["id"],
                    "italian": lx["display"],
                    "list_glosses": _list_glosses(conn, lx["id"]),
                    "_glosses": _glosses_by_list(conn, lx["id"]),
                }
                if kind == "phrase_enrich"
                else _lexeme_payload(conn, lx)
            )
            payload["dictionary_version"] = dictionary
            exists = conn.execute(
                "SELECT status FROM ai_jobs WHERE kind=? AND subject=?", (kind, lx["id"])
            ).fetchone()
            # A noun set aside as "only the adjective" gets its card once a course teaches it.
            need = lx["id"] not in senses or bool(lx["ignored"] and payload.get("taught_as_noun"))
            added[kind] += enqueue(
                kind, lx["id"], pri, payload, reopen=bool(need and exists and exists[0] == "done")
            )
            if not exists and not need:
                conn.execute("UPDATE ai_jobs SET status='done' WHERE kind=? AND subject=?", (kind, lx["id"]))
        policies = [
            json.loads(r[0] or "{}").get("image_policy", "optional")
            for r in conn.execute(
                "SELECT l.settings FROM lists l JOIN list_items li ON li.list_id=l.id WHERE li.lexeme_id=?",
                (lx["id"],),
            )
        ]
        if lx["ignored"]:
            continue
        if not image_exists(lx["image_key"]) and not (policies and all(p == "disabled" for p in policies)):
            # Images wait for usable semantics; deterministic subjects need no enrichment.
            if lx["pos"] in DETERMINISTIC_POS or lx["status"] == "ready":
                added["image"] += enqueue(
                    "image",
                    lx["id"],
                    pri,
                    {"image_key": lx["image_key"], "subject": lx["id"]},
                    reopen=True,
                )


def _plan_verb_prompts(conn, p: "_Planning") -> None:
    """English prompts for the forms of every verb with full conjugation cards."""
    order, generation_verbs, added, enqueue, unsettled = (
        p.order,
        p.generation_verbs,
        p.added,
        p.enqueue,
        p.unsettled,
    )
    for vid in generation_verbs:
        lx = conn.execute("SELECT * FROM lexemes WHERE id=?", (vid,)).fetchone()
        if lx["status"] == "ready" and vid not in unsettled and verb_forms(lx):
            payload = _verb_payload(conn, lx)
            added["verb_prompts"] += enqueue(
                "verb_prompts",
                vid,
                order.get(vid, 1 << 29),
                payload,
                reopen=not _verb_answer_stored(conn, vid, payload["source_id"]),
            )


def _verb_answer_stored(conn, vid: str, source_id: str | None) -> bool:
    """Whether the verb's prompts (or exclusions) are stored for the meaning the
    cards use now. Cards only take prompts written for the active meaning, so a
    finished job whose answer sits under an older meaning ID (a meaning
    re-imported under a new ID) is reopened, or its form cards would wait forever."""
    if source_id is None:
        return True  # no meaning yet: nothing to match, and the job waits for one
    return (
        conn.execute(
            "SELECT 1 FROM form_prompts WHERE lexeme_id=? AND source_id=? "
            "UNION ALL SELECT 1 FROM form_exclusions WHERE lexeme_id=? AND source_id=? LIMIT 1",
            (vid, source_id, vid, source_id),
        ).fetchone()
        is not None
    )


def _plan_mistake_images(conn, p: "_Planning") -> None:
    """A picture for every practice-mistake card."""
    added, enqueue = p.added, p.enqueue
    for m in conn.execute("SELECT id,italian FROM mistakes"):
        subject = "mistake:" + m["id"]
        if not image_exists(m["italian"]):
            added["image"] += enqueue("image", subject, 400, {"image_key": m["italian"]}, reopen=True)


def _plan_cue_groups(conn, p: "_Planning") -> None:
    """Hints that tell apart words sharing one English prompt."""
    order, selected, added, enqueue, unsettled = (
        p.order,
        p.selected,
        p.added,
        p.enqueue,
        p.unsettled,
    )
    groups = defaultdict(list)
    for r in conn.execute(
        # Every group of words sharing a prompt, hinted or not, so a task_version
        # bump redoes the hints too (the payload leaves out hint/also: stable).
        "SELECT s.*,l.pos,l.display FROM senses s JOIN lexemes l ON l.id=s.lexeme_id "
        "WHERE s.active=1 AND s.idx=0 AND l.status='ready' AND l.ignored IS NULL"
    ):
        if r["lexeme_id"] in selected and not overrides.is_human(conn, r["lexeme_id"], "senses"):
            groups[(r["prompt"].strip().lower(), r["pos"])].append(dict(r))
    # Rewriting a word replaces its senses (and their hints): its groups run again.
    finished = dict(
        conn.execute(
            "SELECT subject, updated_at FROM ai_jobs WHERE kind IN ('lexeme_enrich','phrase_enrich') "
            "AND status='done'"
        ).fetchall()
    )
    compared, comparisons = {}, defaultdict(list)
    for r in conn.execute(
        "SELECT subject, payload, updated_at FROM ai_jobs WHERE kind='disambiguate' AND status='done'"
    ):
        compared[r["subject"]] = r["updated_at"]
        job = json.loads(r["payload"] or "{}")
        comparisons[job.get("prompt")].append((set(job.get("ids", [])), r["updated_at"]))
    for (prompt, _pos), words in groups.items():
        ids = sorted(w["lexeme_id"] for w in words)
        if len(words) < 2 or unsettled.intersection(ids):
            continue
        subject = md5_hex(prompt + "|" + str(ids))
        payload = {
            "prompt": prompt,
            "ids": ids,
            "words": [
                {"id": w["lexeme_id"], "italian": w["display"], "pos": w["pos"], "note": w["note"] or ""}
                for w in words
            ],
        }
        rewritten = subject in compared and any(finished.get(i, "") > compared[subject] for i in ids)
        # A group that only lost a word (its meaning was corrected) keeps its hints.
        smaller = subject not in compared and any(
            group.issuperset(ids) and all(finished.get(i, "") <= at for i in ids)
            for group, at in comparisons[prompt]
        )
        opened = enqueue(
            "disambiguate", subject, min(order.get(i, 1 << 30) for i in ids), payload, reopen=rewritten
        )
        added["disambiguate"] += opened and not smaller
        if smaller:
            conn.execute(
                "UPDATE ai_jobs SET status='done',updated_at=CURRENT_TIMESTAMP "
                "WHERE kind='disambiguate' AND subject=?",
                (subject,),
            )


def _plan_film_lines(conn, p: "_Planning") -> None:
    """For the film line each card shows (one job per line): whether its Italian
    is sound, then its word-for-word English. A broken line is never shown again:
    the next plan checks the word's next line."""
    order, selected, added, enqueue = p.order, p.selected, p.added, p.enqueue
    # Word-for-word English for the film line each card shows (one job per distinct
    # line). Every line is planned, so a task_version bump redoes the glosses too.
    glossed = {r[0] for r in conn.execute("SELECT key FROM film_glosses")}
    checked = {r[0] for r in conn.execute("SELECT key FROM film_lines")}
    lines: dict[str, tuple[str, int]] = {}
    for lid, ctx in film_examples(conn).items():
        key = film_line_key(ctx["example"])
        if lid in selected:
            pri = order.get(lid, 1 << 30)
            if key not in lines or pri < lines[key][1]:
                lines[key] = (ctx["example"], pri)
    for key, (line, pri) in lines.items():
        added["film_line"] += enqueue(
            "film_line", key, pri, {"id": key, "italian": tidy_line(line)}, reopen=key not in checked
        )
        if key not in checked:
            continue
        # reopen: a finished job whose gloss has gone missing is redone.
        added["film_gloss"] += enqueue(
            "film_gloss", key, pri, {"id": key, "italian": line}, reopen=key not in glossed
        )


def _plan_fact_checks(conn, p: "_Planning") -> None:
    """A second look at every fun fact shown on a card (again whenever it changes)."""
    order, selected, added, enqueue, unsettled = p.order, p.selected, p.added, p.enqueue, p.unsettled
    # Every fact shown on a card is checked once (again whenever its text changes).
    min_confidence = settings.facts.min_confidence
    checks = {}
    own = {r[0] for r in conn.execute("SELECT word FROM word_facts WHERE word IN (SELECT id FROM lexemes)")}
    for lx in conn.execute(
        "SELECT id, lemma, display FROM lexemes WHERE ignored IS NULL AND id IN (SELECT lexeme_id FROM list_items)"
    ).fetchall():
        key = lx["id"] if lx["id"] in own else fact_key(lx["lemma"])
        if lx["id"] in selected and lx["id"] not in unsettled and key not in checks:
            checks[key] = lx
    for f in conn.execute(
        "SELECT word, fact FROM word_facts WHERE has_fact=1 AND confidence>=? AND coalesce(model,'')!='human'",
        (min_confidence,),
    ).fetchall():
        lx = checks.get(f["word"])
        if lx and f["fact"]:
            sense = semantics.primary(conn, lx["id"])
            added["fact_check"] += enqueue(
                "fact_check",
                f["word"],
                order.get(lx["id"], 1 << 30),
                {
                    "id": f["word"],
                    "italian": lx["display"],
                    "meaning": sense["prompt"] if sense else "",
                    "fact": f["fact"],
                },
            )


def _plan_noun_numbers(conn, p: "_Planning") -> None:
    """Which form each noun's card teaches (gli occhiali, la gente, la casa / le case)."""
    order, selected, added, enqueue, unsettled = p.order, p.selected, p.added, p.enqueue, p.unsettled
    # Which form each noun's card teaches (gli occhiali, la gente, la casa / le case).
    for lx in conn.execute(
        "SELECT * FROM lexemes WHERE pos='noun' AND status='ready' AND ignored IS NULL "
        "AND id IN (SELECT lexeme_id FROM list_items)"
    ).fetchall():
        sense = semantics.primary(conn, lx["id"])
        if not sense or lx["id"] not in selected or lx["id"] in unsettled:
            continue
        if overrides.is_human(conn, lx["id"], "display"):
            continue  # your own form wins
        plural = semantics.noun_variant(lx, sense, plural=True)
        added["noun_number"] += enqueue(
            "noun_number",
            lx["id"],
            order.get(lx["id"], 1 << 30),
            {
                "id": lx["id"],
                "italian": lx["display"],
                "plural": with_article(definite_article(plural[0], plural[1], True), plural[0])
                if plural
                else lx["plural"],
                "english": sense["prompt"],
                "note": sense["note"] or "",
            },
        )


def _plan_cue_checks(conn, p: "_Planning") -> None:
    """English prompts or hints that give the Italian away, rewritten."""
    order, selected, added, enqueue, unsettled = (
        p.order,
        p.selected,
        p.added,
        p.enqueue,
        p.unsettled,
    )
    # English prompts or hints that give the Italian away ("priority" + hint "precedence; right
    # of way" → la precedenza). Checked once the word's cue-group hint is written.
    comparing = {
        i
        for (payload,) in conn.execute(
            "SELECT payload FROM ai_jobs WHERE kind='disambiguate' AND status IN ('pending','running')"
        )
        for i in json.loads(payload or "{}").get("ids", [])
    }
    for r in conn.execute(
        "SELECT l.id, l.lemma, l.display, s.prompt, s.hint FROM lexemes l JOIN senses s ON s.lexeme_id=l.id "
        "AND s.active=1 AND s.idx=0 WHERE l.status='ready' AND l.ignored IS NULL "
        "AND l.pos NOT IN ('phrase','num','letter') AND l.id IN (SELECT lexeme_id FROM list_items)"
    ).fetchall():
        if r["id"] not in selected or r["id"] in unsettled | comparing:
            continue
        if overrides.is_human(conn, r["id"], "senses"):
            continue
        hint = r["hint"] or ""
        if gives_away(r["prompt"], r["lemma"], hint):
            added["cue_check"] += enqueue(
                "cue_check",
                r["id"],
                order.get(r["id"], 1 << 30),
                {"id": r["id"], "italian": r["display"], "english": r["prompt"], "hint": hint},
            )


# ── Payloads ───────────────────────────────────────────────────────────────


def _list_glosses(conn, lexeme_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT hint FROM list_items WHERE lexeme_id = ? AND hint IS NOT NULL ORDER BY list_id, rank",
        (lexeme_id,),
    )
    glosses = [r[0] for r in rows]
    # Membership deduplication must not discard the evidence from repeated
    # rows (e.g. masculine/feminine forms with different source glosses).
    for row in conn.execute(
        "SELECT payload FROM source_observations WHERE lexeme_id=? ORDER BY list_id,row_key",
        (lexeme_id,),
    ):
        gloss = json.loads(row[0]).get("english")
        if gloss and gloss.strip():
            glosses.append(gloss)
    return list(dict.fromkeys(glosses))


def _glosses_by_list(conn, lexeme_id: str) -> dict[str, list[str]]:
    """Each list's own English for a word, to notice when you edit it (``_gloss_edited``)."""
    out: dict[str, list[str]] = {}
    for list_id, payload in conn.execute(
        "SELECT list_id, payload FROM source_observations WHERE lexeme_id=? ORDER BY list_id, row_key",
        (lexeme_id,),
    ):
        gloss = (json.loads(payload).get("english") or "").strip()
        if gloss:
            out.setdefault(list_id, []).append(gloss)
    return out


def _taught_as_noun(conn, lexeme_id: str) -> bool:
    """Does a course row teach this noun beside its adjective (il dolce, aggettivo - sostantivo)?"""
    return any(
        json.loads(r[0]).get("context", {}).get("taught_as_noun")
        for r in conn.execute("SELECT payload FROM source_observations WHERE lexeme_id=?", (lexeme_id,))
    )


def _context_lines(conn, lexeme_id: str) -> list[str]:
    out = []
    for r in conn.execute(
        "SELECT context FROM list_items WHERE lexeme_id = ? AND context IS NOT NULL ORDER BY list_id, rank",
        (lexeme_id,),
    ):
        ex = json.loads(r[0]).get("example")
        if ex:
            out.append(ex)
    for row in conn.execute(
        "SELECT payload FROM source_observations WHERE lexeme_id=? ORDER BY list_id,row_key",
        (lexeme_id,),
    ):
        example = json.loads(row[0]).get("context", {}).get("example")
        if example:
            out.append(example)
    return list(dict.fromkeys(out))[:8]


def _kaikki_entry(lx: sqlite3.Row) -> dict | None:
    if not lx["in_kaikki"]:
        return None
    from .lexicon import KAIKKI_POS

    want = KAIKKI_POS.get(lx["pos"])
    found = (kaikki.entries(lx["lemma"], want) if want else []) or (
        kaikki.entries(lx["lemma"], "det") if want == "article" else []
    )
    return found[0] if found else None


def _meaning_candidates(conn, lx) -> tuple[list[dict], dict[str, str]]:
    """The meanings Claude chooses from, with short IDs (m1, m2 … in a stable
    order), and the map back to their stable source IDs.

    Empty fields, list row numbers and repeats of the same list gloss are left
    out: they cost tokens and tell Claude nothing.
    """
    candidates, ids, seen = [], {}, set()
    for c in semantics.evidence(conn, lx)["candidates"]:
        glosses = tuple(c["glosses"])
        if c["source_id"].startswith("source:"):
            if glosses in seen:
                continue
            seen.add(glosses)
        short = f"m{len(candidates) + 1}"
        ids[short] = c["source_id"]
        context = {k: v for k, v in (c.get("context") or {}).items() if k != "row"}
        candidates.append(
            {
                k: v
                for k, v in {**c, "context": context, "source_id": short}.items()
                if v not in (None, "", [], {})
            }
        )
    return candidates, ids


def _lexeme_payload(conn, lx: sqlite3.Row) -> dict:
    """What Claude is told about a word: source data only, never an earlier
    answer, so a ``task_version`` bump really regenerates from scratch."""
    entry = _kaikki_entry(lx)
    candidates, meaning_ids = _meaning_candidates(conn, lx)
    also = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT pos FROM lexemes WHERE lemma=? AND id!=? AND id IN (SELECT lexeme_id FROM list_items) ORDER BY pos",
            (lx["lemma"], lx["id"]),
        )
    ]
    return {
        k: v
        for k, v in {
            "id": lx["id"],
            "italian": lx["display"],
            "lemma": lx["lemma"],
            "pos": lx["pos"],
            "gender": lx["gender"],
            "meaning_evidence": {"candidates": candidates},
            "also_listed_as": also,
            "taught_as_noun": _taught_as_noun(conn, lx["id"]),
            "plural": lx["plural"],
            "forms": json.loads(lx["forms_json"] or "{}"),
            "source_entry": entry.get("word") if entry else None,
            "list_glosses": _list_glosses(conn, lx["id"]),
            "contexts": _context_lines(conn, lx["id"]),
            "etymology": lx["etymology"],
            "etymology_source": lx["etymology_chain"],
            "_meaning_ids": meaning_ids,
            "_glosses": _glosses_by_list(conn, lx["id"]),
        }.items()
        if v
    }


def _model_view(payload: dict) -> dict:
    """A payload as Claude sees it: keys starting with ``_`` stay local."""
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def _add_etymology_chains(conn, jobs: list[sqlite3.Row], lock=None) -> list[sqlite3.Row]:
    """One hop down each root's etymology (French *robinet* for *rubinetto*),
    fetched from kaikki.org only when the root is about to be enriched and
    kept on the lexeme. Returns the jobs with refreshed payloads."""
    lock = lock or threading.Lock()
    refreshed = []
    for job in jobs:
        if STOP.is_set():
            raise KeyboardInterrupt
        with lock:
            lx = conn.execute("SELECT * FROM lexemes WHERE id = ?", (job["subject"],)).fetchone()
        if lx and lx["in_kaikki"] and not lx["etymology_chain"]:
            # Network requests must not hold the shared SQLite lock or delay
            # the other batches' provider calls and completed checkpoints.
            entry = _kaikki_entry(lx)
            source = kaikki.etymology_source(entry) if entry else None
            chain = (kaikki.source_etymology(*source) or "")[:500] if source else None
            if chain:
                with lock, transaction(conn):
                    conn.execute("UPDATE lexemes SET etymology_chain = ? WHERE id = ?", (chain, lx["id"]))
                    lx = conn.execute("SELECT * FROM lexemes WHERE id = ?", (lx["id"],)).fetchone()
                    payload = {**_lexeme_payload(conn, lx), "dictionary_version": kaikki.version()}
                    conn.execute(
                        "UPDATE ai_jobs SET payload = ?, fingerprint = ? WHERE id = ?",
                        (
                            json.dumps(payload, ensure_ascii=False, sort_keys=True),
                            _fingerprint("lexeme_enrich", payload),
                            job["id"],
                        ),
                    )
        with lock:
            refreshed.append(conn.execute("SELECT * FROM ai_jobs WHERE id = ?", (job["id"],)).fetchone())
    return refreshed


def _verb_payload(conn, lx):
    """Every form of the verb family, including tenses kept Dormant in Anki.

    Forms the meaning rules out (``semantics.form_exclusion``: e.g. no
    imperative of potere) are not asked for.
    """
    sense = semantics.primary(conn, lx["id"])
    rules = semantics.usage(lx, sense)
    forms = {
        t: {p: d for p, (d, _a) in persons.items() if not semantics.form_exclusion(lx["lemma"], rules, t, p)}
        for t, persons in verb_forms(lx, sense).items()
    }
    return {
        "id": lx["id"],
        "infinitive": lx["lemma"],
        "meaning": sense["prompt"] if sense else (_list_glosses(conn, lx["id"]) or [""])[0],
        "source_id": sense["source_id"] if sense else None,
        "usage": rules,
        "forms": {t: persons for t, persons in forms.items() if persons},
    }


# ── Draining ───────────────────────────────────────────────────────────────


def _apply_lexeme(conn, word, model):
    lx = conn.execute("SELECT * FROM lexemes WHERE id=?", (word["id"],)).fetchone()
    if not lx or not (word.get("senses") or word.get("ignore")):
        raise ValueError("Missing lexeme or senses")
    prov = json.loads(lx["provenance"] or "{}")
    if word.get("senses") and not overrides.is_human(conn, lx["id"], "senses"):
        # One meaning per card: the first (most obvious) one.
        overrides.save_senses(conn, lx["id"], word["senses"][:1], f"claude:{model}")
        prov["senses"] = f"claude:{model}"
    # Claude's doubts about the dictionary data are kept (``./run.sh review``
    # lists them) but never hold a word back: there is no human review step.
    issues = [x for x in word.get("issues", []) if x.strip()]
    status = "ready"
    plural = (
        lx["english_plural"]
        if overrides.is_human(conn, lx["id"], "english_plural")
        else word.get("english_plural") or None
    )
    conn.execute(
        "UPDATE lexemes SET english_plural=?,status=?,issues=?,ignored=?,provenance=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (
            plural,
            status,
            json.dumps(issues),
            _ignored(conn, word),
            json.dumps(prov, sort_keys=True),
            lx["id"],
        ),
    )
    f = word.get("fact") or {}
    if not overrides.is_human(conn, lx["id"], "fact"):
        has = bool(f.get("has_fact") and (f.get("text") or "").strip())
        conn.execute(
            "INSERT OR REPLACE INTO word_facts(word,has_fact,kind,fact,confidence,model) VALUES(?,?,?,?,?,?)",
            (
                fact_row_key(conn, lx["id"], lx["lemma"]),
                has,
                f.get("kind") if has else None,
                f.get("text") if has else None,
                f.get("confidence", 0),
                f"claude:{model}",
            ),
        )
    overrides.apply(conn, lx["id"])
    return True


def _apply_phrase(conn, p, model):
    lx = conn.execute("SELECT * FROM lexemes WHERE id=?", (p["id"],)).fetchone()
    if not lx or not ((p.get("prompt") or "").strip() or p.get("ignore")):
        raise ValueError("Missing phrase or prompt")
    if (p.get("prompt") or "").strip() and not overrides.is_human(conn, p["id"], "senses"):
        overrides.save_senses(conn, p["id"], [p], f"claude:{model}")
    issues = [x for x in p.get("issues", []) if x.strip()]
    conn.execute(
        "UPDATE lexemes SET status='ready',issues=?,ignored=? WHERE id=?",
        (json.dumps(issues), _ignored(conn, p), p["id"]),
    )
    overrides.apply(conn, p["id"])
    return True


def _ignored(conn, answer) -> str | None:
    """Claude's reason this entry should not be a card at all, or None.

    Your own edit to a word's meaning (``lexemes.jsonl``) always keeps it.
    """
    if not answer.get("ignore") or overrides.is_human(conn, answer["id"], "senses"):
        return None
    return (answer.get("ignore_reason") or "").strip() or "Not a useful flashcard"


def _check_word(payload, item):
    if payload.get("taught_as_noun"):
        item["ignore"] = False  # a course teaches it: it always has a card
    if item.get("ignore"):  # an ignored entry needs no card text
        item["senses"] = [s for s in item["senses"] if s["prompt"].strip()]
    elif not item["senses"] or any(not s["prompt"].strip() for s in item["senses"]):
        raise ValueError("Empty sense response")
    allowed = {s["source_id"] for s in payload.get("meaning_evidence", {}).get("candidates", [])}
    for sense in item["senses"]:
        if allowed and sense["source_id"] not in allowed:
            raise ValueError("Sense must cite supplied dictionary/source evidence")


def _check_phrase(payload, item):
    if not item.get("ignore") and not item["prompt"].strip():
        raise ValueError("Empty phrase prompt")


def _check_verb_prompts(payload, item):
    requested = {(t, p) for t, ps in payload["forms"].items() for p in ps}
    # Forms that weren't asked for (e.g. an invented "imperativo io") are dropped.
    for part in ("prompts", "exclusions"):
        item[part] = [p for p in item[part] if (p["tense"], p["person"]) in requested]
    accepted = [(p["tense"], p["person"]) for p in item["prompts"]]
    excluded = [(p["tense"], p["person"]) for p in item["exclusions"]]
    if set(accepted + excluded) != requested or len(accepted + excluded) != len(requested):
        missing = sorted(requested - set(accepted + excluded))
        extra = sorted(set(accepted + excluded) - requested)
        duplicates = sorted({p for p in accepted + excluded if (accepted + excluded).count(p) > 1})
        raise ValueError(
            "Every requested verb form needs exactly one prompt or reasoned exclusion; "
            f"missing={missing}, extra={extra}, duplicates={duplicates}"
        )
    if any(not p["english"].strip() for p in item["prompts"]) or any(
        not p["reason"].strip() for p in item["exclusions"]
    ):
        raise ValueError("Empty verb prompt or exclusion reason")


def _check_film_gloss(payload, item):
    if not item["words"] or any(not w["en"].strip() for w in item["words"]):
        raise ValueError("Empty word-for-word gloss")
    if _letters("".join(w["it"] for w in item["words"])) != _letters(payload["italian"]):
        raise ValueError("Word-for-word gloss must cover every word of the line, in order")


def _check_film_line(payload, item):
    if not item["ok"] and not item["reason"].strip():
        raise ValueError("A broken film line needs its reason")


def _check_fact(payload, item):
    if item["verdict"] == "fix" and not 0 < len(item["text"].strip()) <= 300:
        raise ValueError("A fixed fact needs its corrected text (at most 300 characters)")


def _check_noun_number(payload, item):
    if len(item["english"]) > 80:
        raise ValueError("Noun English prompt too long")


def _check_cue(payload, item):
    if not 0 < len(item["english"].strip()) <= 80:
        raise ValueError("A card prompt must be 1–80 characters")


def _validate_text_result(kind, payloads, jobs, result):
    """The same semantic checks apply to fresh answers and cached answers."""
    spec = KINDS[kind]
    validate(result, spec.task.schema)
    returned = result[spec.answer]
    expected = (
        {i for p in payloads for i in p["ids"]} if kind == "disambiguate" else {j["subject"] for j in jobs}
    )
    ids = [item["id"] for item in returned]
    if set(ids) != expected or len(ids) != len(set(ids)):
        missing = sorted(expected - set(ids))
        extra = sorted(set(ids) - expected)
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        raise ValueError(
            "Provider must return exactly the requested IDs once each; "
            f"missing={missing}, extra={extra}, duplicates={duplicates}"
        )
    if spec.check:
        by_id = {p["id"]: p for p in payloads}
        for item in returned:
            spec.check(by_id[item["id"]], item)


def _letters(text: str) -> str:
    """Letters and digits only, for checking a gloss covers its line word for word."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


class PartialBatchError(ValueError):
    """Validated members were committed; only the listed jobs need another attempt."""

    def __init__(self, done, failures):
        super().__init__("; ".join(failures.values()))
        self.done = done
        self.failures = failures


def _valid_members(kind, payloads, jobs, response):
    root = KINDS[kind].answer
    if not isinstance(response, dict) or not isinstance(response.get(root), list):
        return [], {}, response
    good, failures, accepted = [], {}, []
    for job, payload in zip(jobs, payloads, strict=True):
        ids = set(payload["ids"]) if kind == "disambiguate" else {job["subject"]}
        items = [
            r
            for r in response[root]
            if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] in ids
        ]
        try:
            _validate_text_result(kind, [payload], [job], {root: items})
        except ValueError as exc:
            failures[job["id"]] = str(exc)
        else:
            good.append(job)
            accepted.extend(items)
    return good, failures, {root: accepted}


# How each kind's answer is stored. ``payload`` is the job's own input (None for
# cue groups, whose answer is per word, not per job).


def _store_word(conn, payload, item, model):
    # Claude saw short meaning IDs (m1, m2 …); store the stable ones.
    ids = payload.get("_meaning_ids", {})
    evidence = [
        {**c, "source_id": ids.get(c["source_id"], c["source_id"])}
        for c in payload.get("meaning_evidence", {}).get("candidates", [])
    ]
    context = json.dumps({"candidates": evidence}, ensure_ascii=False, sort_keys=True)
    senses = [
        {**sense, "source_id": ids.get(sense["source_id"], sense["source_id"]), "context": context}
        for sense in item["senses"]
    ]
    _apply_lexeme(conn, {**item, "senses": senses}, model)


def _store_phrase(conn, payload, item, model):
    _apply_phrase(conn, item, model)


def _store_verb_prompts(conn, payload, item, model):
    source_id = payload.get("source_id")
    pairs = [(item["id"], t, p) for t, persons in payload["forms"].items() for p in persons]
    conn.executemany("DELETE FROM form_prompts WHERE lexeme_id=? AND tense=? AND person=?", pairs)
    conn.executemany("DELETE FROM form_exclusions WHERE lexeme_id=? AND tense=? AND person=?", pairs)
    conn.executemany(
        "INSERT INTO form_exclusions(lexeme_id,tense,person,source_id,reason) VALUES(?,?,?,?,?)",
        [(item["id"], p["tense"], p["person"], source_id, p["reason"]) for p in item["exclusions"]],
    )
    conn.executemany(
        "INSERT INTO form_prompts(lexeme_id,tense,person,english,source_id) VALUES(?,?,?,?,?)",
        [(item["id"], pr["tense"], pr["person"], pr["english"].strip(), source_id) for pr in item["prompts"]],
    )
    overrides.apply_form_prompts(conn, item["id"])  # prompts the audit corrected stay corrected


def _store_cue_group(conn, payload, item, model):
    if not overrides.is_human(conn, item["id"], "senses"):
        conn.execute(
            "UPDATE senses SET hint=?,also=? WHERE lexeme_id=? AND idx=0 AND active=1",
            (item["hint"] or None, item["also"] or None, item["id"]),
        )


def _store_film_gloss(conn, payload, item, model):
    conn.execute(
        "INSERT OR REPLACE INTO film_glosses(key, italian, words, model) VALUES(?,?,?,?)",
        (item["id"], payload["italian"], json.dumps(item["words"], ensure_ascii=False), model),
    )


def _store_film_line(conn, payload, item, model):
    conn.execute(
        "INSERT OR REPLACE INTO film_lines(key, italian, ok, reason, model) VALUES(?,?,?,?,?)",
        (item["id"], payload["italian"], int(item["ok"]), item["reason"].strip() or None, model),
    )


def _store_fact_check(conn, payload, item, model):
    conn.execute(
        "UPDATE word_facts SET checked=?, checked_text=? WHERE word=? AND fact=?",
        (
            item["verdict"],
            item["text"].strip() if item["verdict"] == "fix" else None,
            item["id"],
            payload["fact"],
        ),
    )


def _store_noun_number(conn, payload, item, model):
    plural_english = item["number"] == "plural" and item["english"].strip()
    conn.execute(
        "UPDATE lexemes SET card_number=?, card_english=? WHERE id=?",
        (item["number"], item["english"].strip() if plural_english else None, item["id"]),
    )


def _store_cue_check(conn, payload, item, model):
    conn.execute(
        "INSERT OR REPLACE INTO cue_fixes(lexeme_id, prompt, source_hint, english, hint) VALUES(?,?,?,?,?)",
        (
            item["id"],
            payload["english"],
            payload.get("hint", ""),
            item["english"].strip(),
            item["hint"].strip() or None,
        ),
    )


def _run_text_batch(ai, kind, jobs, conn, lock):
    spec = KINDS[kind]
    payloads = []
    for job in jobs:
        if not job["payload"]:
            raise ValueError(f"{kind} job {job['id']} has no input; re-plan its dependencies")
        payload = json.loads(job["payload"])
        if not isinstance(payload, dict):
            raise ValueError(f"{kind} job {job['id']} has an invalid input object")
        payloads.append(payload)
    feedback = [
        f"{j['subject']}: {j['error'].removeprefix(INVALID)}" for j in jobs if j["attempts"] and j["error"]
    ]
    task = spec.task.task(
        {spec.root: [_model_view(p) for p in payloads]},
        rules=(
            "Answer only the CURRENT input IDs and forms. Correct these validation failures "
            "from the previous attempt (which may have requested a larger batch): " + "; ".join(feedback),
        )
        if feedback
        else (),
    )

    def check(result):
        _validate_text_result(kind, payloads, jobs, result)

    failures = {}
    try:
        result = ai.run(task, refresh=any(j["force_refresh"] for j in jobs), validate_result=check)
    except AIResponseError as exc:
        good, failures, result = _valid_members(kind, payloads, jobs, exc.response)
        if not good or not failures:
            raise  # foreign-only or globally invalid answers are never silently accepted
        good_ids = {j["id"] for j in good}
        payloads = [p for j, p in zip(jobs, payloads, strict=True) if j["id"] in good_ids]
        jobs = good
    check(result)
    returned = result[spec.answer]
    by_id = {r["id"]: r for r in returned}
    payload_of = {p.get("id"): p for p in payloads}
    with lock, transaction(conn):
        for item in returned:
            spec.store(conn, payload_of.get(item["id"]), item, task.model)
        for job in jobs:
            response = result if kind == "disambiguate" else by_id[job["subject"]]
            conn.execute(
                "UPDATE ai_jobs SET status='done',attempts=attempts+1,result=?,error=NULL,force_refresh=0,owner=NULL,next_retry_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (json.dumps(response, ensure_ascii=False), job["id"]),
            )
        conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    if failures:
        raise PartialBatchError(len(jobs), failures)
    return len(jobs)


# ── The job kinds ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class JobKind:
    """One kind of queue job: everything the queue needs to know about it.

    To add a kind: write its ``TaskSpec`` in ``tasks.py``, enqueue it in
    ``plan``, and add one entry to ``KINDS``.
    """

    name: str
    unit: str  # "word": how one job is counted ("3 words left")
    label: str  # "words": the progress-line heading
    batch: int  # jobs per provider call (settings.toml [ai.batch_sizes] overrides)
    task: object = None  # the Claude TaskSpec; None for work that isn't a Claude call (images)
    root: str = ""  # the key of the item list in Claude's input …
    answer: str = ""  # … and in its answer
    check: object = None  # (payload, item): raise ValueError for an unusable answer
    store: object = None  # (conn, payload, item, model): write one answered item
    version: int = 1  # bump to have every job of this kind asked again
    #: The inputs its answer depends on: a finished job is asked again only when one of
    #: these changes. Payload keys, or a function of the payload; empty = all of them.
    depends_on: object = ()
    #: (last payload, payload) -> bool: a change that only shows by comparing the two.
    reopens: object = None

    @property
    def text(self) -> bool:
        return self.task is not None


#: Every kind, in the order a run works through them.
KINDS: dict[str, JobKind] = {
    k.name: k
    for k in (
        JobKind(
            "lexeme_enrich",
            "word",
            "words",
            15,
            LEXEME_ENRICH,
            "words",
            "words",
            _check_word,
            _store_word,
            depends_on=_word_question,
            reopens=_gloss_edited,
        ),
        JobKind(
            "phrase_enrich",
            "phrase",
            "phrases",
            20,
            PHRASE_ENRICH,
            "phrases",
            "phrases",
            _check_phrase,
            _store_phrase,
            depends_on=("id",),
            reopens=_gloss_edited,
        ),
        JobKind(
            "verb_prompts",
            "verb",
            "verbs",
            3,
            VERB_PROMPTS,
            "verbs",
            "verbs",
            _check_verb_prompts,
            _store_verb_prompts,
            depends_on=_verb_question,
        ),
        # Input is groups of words sharing a prompt; the answer is one entry per word.
        JobKind(
            "disambiguate",
            "cue group",
            "cue groups",
            8,
            DISAMBIGUATE,
            "groups",
            "words",
            None,
            _store_cue_group,
            depends_on=("prompt", "ids"),
        ),
        JobKind(
            "film_line",
            "film line check",
            "line checks",
            40,
            FILM_LINE,
            "lines",
            "lines",
            _check_film_line,
            _store_film_line,
        ),
        JobKind(
            "film_gloss",
            "film line",
            "film lines",
            25,
            FILM_GLOSS,
            "lines",
            "lines",
            _check_film_gloss,
            _store_film_gloss,
        ),
        JobKind(
            "fact_check",
            "fact check",
            "facts",
            25,
            FACT_CHECK,
            "facts",
            "facts",
            _check_fact,
            _store_fact_check,
            depends_on=("id", "fact"),
            reopens=_fact_moved,
        ),
        JobKind(
            "noun_number",
            "noun",
            "nouns",
            40,
            NOUN_NUMBER,
            "nouns",
            "nouns",
            _check_noun_number,
            _store_noun_number,
            depends_on=("id", "english"),
        ),
        JobKind(
            "cue_check",
            "prompt check",
            "prompts",
            40,
            CUE_CHECK,
            "cues",
            "cues",
            _check_cue,
            _store_cue_check,
            depends_on=("id", "english", "hint"),
        ),
        JobKind("image", "image", "images", 1),
    )
}
ORDER = list(KINDS)
#: The kinds Claude writes (everything but images).
TEXT_KINDS = tuple(k.name for k in KINDS.values() if k.text)
BATCH.update({k.name: k.batch for k in KINDS.values()})
KIND_NAME = {k.name: k.label for k in KINDS.values()}


def count_label(kind, n):
    return report.plural(n, KINDS[kind].unit)


def _wave_text(wave) -> list[str]:
    """'Claude: 3 word batches (45) · Codex: 1 image'"""
    by_kind: dict[str, int] = defaultdict(int)
    batches: dict[str, int] = defaultdict(int)
    for kind, jobs, _n, _l in wave:
        by_kind[kind] += len(jobs)
        batches[kind] += 1
    parts = [f"{batches[k]}× {KIND_NAME[k]} ({by_kind[k]})" for k in by_kind if k != "image"]
    out = [f"Claude: {', '.join(parts)}"] if parts else []
    if "image" in by_kind:
        out.append(f"Codex: {report.plural(by_kind['image'], 'image')}")
    return out


def _label(conn, kind, jobs) -> str:
    if kind in ("film_gloss", "film_line"):
        return report.plural(len(jobs), "line")
    if kind == "fact_check":
        return ", ".join(j["subject"] for j in jobs[:3]) + (f" +{len(jobs) - 3}" if len(jobs) > 3 else "")
    if kind in ("noun_number", "cue_check"):
        return report.plural(len(jobs), "word")
    if kind != "disambiguate":
        return _describe(conn, jobs)
    words = [w["italian"] for j in jobs for w in json.loads(j["payload"] or "{}").get("words", [])]
    return ", ".join(words[:3]) + (f" +{len(words) - 3}" if len(words) > 3 else "")


def pending_counts(conn, *, include_failed=False) -> dict[str, int]:
    """kind → jobs waiting to run (pending or interrupted)."""
    return {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT kind, count(*) FROM ai_jobs WHERE status IN ('pending','running'"
            + (",'failed'" if include_failed else "")
            + ") GROUP BY kind"
        )
    }


def backlog(conn) -> dict:
    """Separate runnable work, retry cooldowns, and exhausted jobs (text only)."""
    counts = dict(
        conn.execute(
            "SELECT CASE WHEN status='failed' THEN 'failed' "
            "WHEN status='running' THEN 'running' "
            "WHEN next_retry_at>datetime('now') THEN 'cooling_down' ELSE 'runnable' END, count(*) "
            "FROM ai_jobs WHERE kind!='image' AND status IN ('pending','running','failed') GROUP BY 1"
        )
    )
    next_retry = conn.execute(
        "SELECT min(next_retry_at), max(0, (julianday(min(next_retry_at))-julianday('now'))*86400) "
        "FROM ai_jobs WHERE kind!='image' AND status='pending' AND next_retry_at>datetime('now')"
    ).fetchone()
    return {
        **{k: counts.get(k, 0) for k in ("runnable", "cooling_down", "running", "failed")},
        "next_retry_at": next_retry[0],
        "retry_in_seconds": next_retry[1],
    }


def _gate(kind: str) -> Gate:
    """The gate of the provider that does this kind of job."""
    return codex.gate if kind == "image" else gate


def out_of_reach(conn, *, images: bool) -> Gate | None:
    """The provider worth waiting for: it can't be reached and its jobs could run
    now. The one tried again first, or None. ``images``: this run may still make some."""
    waiting = {
        _gate(kind)
        for (kind,) in conn.execute(
            "SELECT DISTINCT kind FROM ai_jobs WHERE status='pending' "
            "AND (next_retry_at IS NULL OR next_retry_at<=datetime('now'))"
        )
        if (images and not (codex.stopped() or codex.logged_out) if kind == "image" else not limit_reached())
    }
    down = [g for g in waiting if g.retry_in() not in (None, math.inf)]
    return min(down, key=Gate.retry_in, default=None)


def _describe(conn, jobs) -> str:
    """'casa, cane, gatto +12' for a progress line."""
    names = []
    for j in jobs[:3]:
        row = conn.execute("SELECT lemma FROM lexemes WHERE id = ?", (j["subject"],)).fetchone()
        names.append(row[0] if row else j["subject"][:12])
    return ", ".join(names) + (f" +{len(jobs) - 3}" if len(jobs) > 3 else "")


def _run_image(job: sqlite3.Row, conn, lock) -> bool:
    if job["subject"].startswith("mistake:"):
        with lock:
            m = conn.execute("SELECT * FROM mistakes WHERE id = ?", (job["subject"][8:],)).fetchone()
        if not m:
            return False
        codex.generate(m["italian"], m["italian"], m["english"], "phrase")
        return True
    with lock:
        lx = conn.execute("SELECT * FROM lexemes WHERE id = ?", (job["subject"],)).fetchone()
        sense = conn.execute(
            "SELECT prompt, hint FROM senses WHERE lexeme_id = ? AND active=1 ORDER BY idx", (job["subject"],)
        ).fetchone()
        hint = conn.execute(
            "SELECT hint FROM list_items WHERE lexeme_id = ? AND hint IS NOT NULL", (job["subject"],)
        ).fetchone()
    if not lx:
        return False
    meaning = (sense[0] if sense else None) or (hint[0] if hint else None) or lx["lemma"]
    word = (lx["display"] or lx["lemma"], meaning, lx["pos"], sense["hint"] if sense else None)
    dest = codex.generate(lx["image_key"] or lx["lemma"], *word)
    with lock:
        record(
            conn,
            dest,
            subject=lx["id"],
            kind="image",
            spec={"prompt": codex.image_prompt(*word)},
        )
        conn.commit()
    return True


def images_wait(conn) -> str | None:
    """'wait until 17:10 (ChatGPT's usage limit)' while the time Codex gave in an
    earlier run is still to come: only one image is tried. None: ask as usual."""
    row = conn.execute("SELECT value FROM metadata WHERE key='images_wait'").fetchone()
    if not row:
        return None
    until = datetime.fromisoformat(json.loads(row[0])["until"]).astimezone()
    now = datetime.now().astimezone()
    if until <= now:
        return None
    clock = until.strftime("%H:%M" if until.date() == now.date() else "%a %d %b, %H:%M")
    return f"wait until {clock} (ChatGPT's usage limit)"


def drain(conn, *, kinds=None, max_batches=None, image_limit=None):
    """Run Claude's batches in waves, with images beside them; serialize every database write.

    Plan between waves so newly ready dependencies can run in study order.
    ``max_batches`` counts calls, not waves. Images keep their per-run cap.
    Never waits for a provider that can't be reached: returns when only its work is left.
    Returns kind → {"done", "failed"}.
    """
    if report.VERBOSE:
        print_banner("work — AI queue")
    if max_batches is not None and max_batches < 0:
        raise ValueError("batches must be nonnegative")
    return _Drain(conn, list(kinds or ORDER), max_batches, image_limit).run()


#: Jobs that can start now; an image waits while another job draws the same file.
_READY = (
    "status='pending' AND (next_retry_at IS NULL OR next_retry_at<=datetime('now')) "
    "AND (kind!='image' OR coalesce(json_extract(payload,'$.image_key'),'') NOT IN "
    "(SELECT coalesce(json_extract(payload,'$.image_key'),'') FROM ai_jobs "
    "WHERE kind='image' AND status='running'))"
)


class _Drain:
    """One ``drain``: claim jobs in study order, run them on worker threads, record
    each outcome, repeat. Claude works in waves, with a plan between them; an image
    slot takes the next image as soon as it is free. Workers share one SQLite
    connection: whoever uses it while they run holds ``lock``."""

    def __init__(self, conn, kinds, max_batches, image_limit):
        self.conn = conn
        self.kinds = kinds
        self.max_batches = max_batches
        self.image_limit = image_limit  # None = no limit
        self.summary: dict[str, dict[str, int]] = {}
        self.available: list[str] = []  # kinds still worth claiming in this drain
        self.finished: set[str] = set()  # kinds with an outcome since the last plan
        self.batch_no = 0
        self.images_started = 0
        self.images_failed_in_a_row = 0
        self.probing = False  # ChatGPT's limit should still apply: one image at a time finds out
        self.lock = threading.Lock()
        self.client = AI(conn, self.lock)
        self.owner = uuid4().hex
        self.workers = max(1, settings.ai.concurrency)
        self.image_slots = max(1, settings.images.concurrency)
        self.attempts_allowed = settings.ai.retry_attempts
        self.cooldown = f"+{round(settings.ai.retry_cooldown_minutes * 60)} seconds"

    # ── the loop ──────────────────────────────────────────────────────────

    def run(self) -> dict:
        conn = self.conn
        database = Path(
            conn.execute("PRAGMA database_list").fetchone()[2]
            or Path(tempfile.gettempdir()) / "flashcards-memory"
        )
        with writer_lock(database):
            # No previous worker can publish after this lock is acquired.
            conn.execute("UPDATE ai_jobs SET status='pending',owner=NULL WHERE status='running'")
            conn.commit()
            self.plan("Planning", f" · up to {self.workers} concurrent batches")
            self.available = self.startable_kinds()
            pool = ThreadPoolExecutor(max_workers=self.workers + self.image_slots)
            gate.waits = codex.gate.waits = False
            try:
                self.work_through(pool)
            except BaseException:
                STOP.set()
                raise
            finally:
                # Join before releasing ownership; interrupted subprocesses use
                # STOP to terminate their process groups. No late DB publisher.
                pool.shutdown(wait=True, cancel_futures=True)
                gate.waits = codex.gate.waits = True
                # Preserve completed transactions; only unfinished claims are released.
                conn.rollback()
                with transaction(conn):
                    conn.execute(
                        "UPDATE ai_jobs SET status='pending',owner=NULL WHERE status='running' AND owner=?",
                        (self.owner,),
                    )
            pending = conn.execute("SELECT count(*) FROM ai_jobs WHERE status='pending'").fetchone()[0]
            failed = conn.execute("SELECT count(*) FROM ai_jobs WHERE status='failed'").fetchone()[0]
            report.detail(
                f"  Queue remaining: {pending} pending (includes skipped images/deferred retries), {failed} failed"
            )
        return self.summary

    def work_through(self, pool) -> None:
        running = {}  # future → (kind, jobs, number, label)
        while True:
            writing = any(kind != "image" for kind, *_ in running.values())
            if self.finished - {"image"} and not writing and self.available and self.room():
                self.plan("Queue checkpoint · planning")
            for item in self.claim(list(running.values())):
                running[pool.submit(self.work, *item)] = item
            if not running:
                break
            # Wake up when a provider that can't be reached is due for its next try.
            retries = [r for r in (gate.retry_in(), codex.gate.retry_in()) if r and r < math.inf]
            for future in wait(running, min(retries, default=None), FIRST_COMPLETED).done:
                self.record(future, *running.pop(future))
        if self.finished:
            self.plan("Queue checkpoint · planning")

    def plan(self, label: str, note: str = "") -> None:
        """Repair inputs and cancel premature/obsolete jobs before claiming."""
        started = time.monotonic()
        with self.lock:  # images may be running
            try:
                plan(self.conn)
            except BaseException:
                self.conn.rollback()  # a worker must not commit half a plan
                raise
        self.finished.clear()
        report.detail(f"  {label}: {time.monotonic() - started:.1f}s{note}")

    def room(self) -> bool:
        return self.max_batches is None or self.batch_no < self.max_batches

    def startable_kinds(self) -> list[str]:
        kinds = list(self.kinds)
        if limit_reached():
            kinds = [k for k in kinds if k == "image"]  # already said when it happened
        if "image" in kinds and self.image_limit == 0:
            kinds.remove("image")
            report.detail("  Images skipped ([run] image_limit = 0; pass --images N to make some).")
        elif "image" in kinds and codex.stopped():
            kinds.remove("image")  # already said when it happened
        elif "image" in kinds:
            said, codex.logged_out = codex.logged_out, not codex.logged_in()
            if codex.logged_out:
                kinds.remove("image")
                if not said:
                    report.line(f"images skipped: {codex.LOGGED_OUT}")
        if "image" in kinds:
            self.probing = (until := images_wait(self.conn)) is not None
            if until:
                report.detail(f"  Images {until}; trying one.")
            else:
                self.forget_reset()
        return kinds

    def forget_reset(self) -> None:
        with self.lock, transaction(self.conn):
            self.conn.execute("DELETE FROM metadata WHERE key='images_wait'")

    def stop_images(self) -> None:
        self.available = [k for k in self.available if k != "image"]

    # ── claiming ──────────────────────────────────────────────────────────

    def claim(self, running) -> list[tuple]:
        """Jobs for the free slots, in study order, marked as running by this drain:
        [(kind, jobs, number, label)]. Claude's slots are free once its whole wave is
        finished, an image's as soon as it is made."""
        conn = self.conn
        drawing = sum(kind == "image" for kind, *_ in running)
        texts = gate.slots(self.workers) if drawing == len(running) else 0
        images = codex.gate.slots(self.image_slots) - drawing
        if self.probing:
            images = min(images, 1 - drawing)
        if self.image_limit is not None:
            images = min(images, self.image_limit - self.images_started)
        if self.images_failed_in_a_row:  # no more at once than may still fail before images stop
            images = min(images, settings.images.stop_after_failures - self.images_failed_in_a_row - drawing)
        claimed = []
        with self.lock:
            while self.room():
                kinds = [k for k in self.available if (images if k == "image" else texts) > 0]
                marks = ",".join("?" for _ in kinds)
                first = conn.execute(
                    f"SELECT * FROM ai_jobs WHERE {_READY} AND kind IN ({marks}) "
                    "ORDER BY CASE kind WHEN 'disambiguate' THEN 1 ELSE 0 END, priority, CASE kind WHEN 'lexeme_enrich' THEN 0 "
                    "WHEN 'phrase_enrich' THEN 0 WHEN 'image' THEN 2 ELSE 1 END,id LIMIT 1",
                    kinds,
                ).fetchone()
                if not first:
                    break
                kind = first["kind"]
                if kind == "image" and image_exists(json.loads(first["payload"] or "{}").get("image_key")):
                    # Made a moment ago for another word with the same picture.
                    with transaction(conn):
                        conn.execute(
                            "UPDATE ai_jobs SET status='cancelled',error='no longer needed' WHERE id=?",
                            (first["id"],),
                        )
                    continue
                band_end = (first["priority"] // 100_000 + 1) * 100_000
                if kind == "disambiguate":
                    band_end = 1 << 60  # compare ready words together after enrichment
                with transaction(conn):
                    # Isolate a previously failed text job on its next attempt;
                    # one bad member must not keep poisoning the same whole batch.
                    size = 1 if first["attempts"] else settings.ai.batch_sizes.get(kind, BATCH[kind])
                    jobs = conn.execute(
                        f"SELECT * FROM ai_jobs WHERE {_READY} AND kind=? AND priority<? "
                        "AND (attempts>0)=? ORDER BY priority,id LIMIT ?",
                        (kind, band_end, bool(first["attempts"]), size),
                    ).fetchall()
                    conn.executemany(
                        "UPDATE ai_jobs SET status='running',owner=?,started_at=CURRENT_TIMESTAMP WHERE id=?",
                        [(self.owner, j["id"]) for j in jobs],
                    )
                self.batch_no += 1
                claimed.append((kind, jobs, self.batch_no, _label(conn, kind, jobs)))
                if kind == "image":
                    self.images_started += 1
                    images -= 1
                else:
                    texts -= 1
        # Each Claude wave is announced, and the first images: not every refilled image
        # slot, nor a try to see if an outage is over.
        news = [item for item in claimed if _gate(item[0]).retry_in() is None]
        if news and (self.batch_no == len(claimed) or any(kind != "image" for kind, *_ in news)):
            report.line("asking " + " · ".join(_wave_text(news)) + " …")
        return claimed

    # ── running ───────────────────────────────────────────────────────────

    def work(self, kind, jobs, number, label):
        """One batch, on a worker thread: (items done, seconds)."""
        conn, lock = self.conn, self.lock
        started = time.monotonic()
        if STOP.is_set():
            raise KeyboardInterrupt
        if kind == "lexeme_enrich":
            report.detail(f"  [{number}] Preparing {len(jobs)} word inputs …")
            jobs = _add_etymology_chains(conn, jobs, lock)
        if kind == "image":
            if not _run_image(jobs[0], conn, lock):
                raise ValueError("Image subject no longer exists")
            with lock, transaction(conn):
                conn.execute(
                    "UPDATE ai_jobs SET status='done',attempts=attempts+1,owner=NULL,"
                    "error=NULL,next_retry_at=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (jobs[0]["id"],),
                )
            done = 1
        else:
            done = _run_text_batch(self.client, kind, jobs, conn, lock)
        return done, time.monotonic() - started

    # ── outcomes ──────────────────────────────────────────────────────────

    def record(self, future, kind, jobs, number, label) -> None:
        counts = self.summary.setdefault(kind, {"done": 0, "failed": 0})
        try:
            done, seconds = future.result()
        except codex.ImagesStopped as exc:
            # Not the job's fault: it goes back to the queue untouched.
            self.release(jobs)
            if "image" in self.available:
                self.stop_images()
                self.remember_reset(str(exc))
                report.line(f"images     ■ stopped: {exc} — the rest are made by a later run")
                report.event("images_stopped", reason=str(exc))
        except LimitReached as exc:
            self.release(jobs)  # not the jobs' fault: back to the queue untouched
            if any(k != "image" for k in self.available):
                self.available = [k for k in self.available if k == "image"]
                report.line(f"claude     ■ stopped: {exc} — the rest is written by a later run")
                report.event("claude_stopped", reason=str(exc))
        except AIUnavailable as exc:
            self.release(jobs)
            _gate(kind).pause(exc)
            if kind == "image":
                self.images_started -= 1
        except Exception as exc:
            self.failed(kind, jobs, label, exc, counts)
        else:
            self.succeeded(kind, jobs, label, done, seconds, counts)

    def remember_reset(self, reason) -> None:
        """Keep the time Codex gave: until then later runs try only one image (``images_wait``)."""
        until = codex.reset_time(reason)
        if until:
            with self.lock, transaction(self.conn):
                self.conn.execute(
                    "INSERT OR REPLACE INTO metadata VALUES('images_wait',?)",
                    (json.dumps({"until": until.isoformat(), "reason": reason}, ensure_ascii=False),),
                )

    def release(self, jobs) -> None:
        with self.lock, transaction(self.conn):
            self.conn.executemany(
                "UPDATE ai_jobs SET status='pending',owner=NULL WHERE id=? AND owner=?",
                [(j["id"], self.owner) for j in jobs],
            )

    def succeeded(self, kind, jobs, label, done, seconds, counts) -> None:
        _gate(kind).resume()
        counts["done"] += done
        self.finished.add(kind)
        if kind == "image":
            self.images_failed_in_a_row = 0
            if self.probing:  # an image asked for after the limit was noted: it is over
                self.probing = False
                self.forget_reset()
                report.line("images     ▶ ChatGPT makes images again — carrying on")
        with self.lock:  # workers share this connection
            left = self.conn.execute(
                "SELECT count(*) FROM ai_jobs WHERE kind=? AND status IN ('pending','running')",
                (kind,),
            ).fetchone()[0]
        report.line(
            f"{KIND_NAME[kind]:<11}✓ {done:<4}{label[:34]:<34} "
            f"{report.duration(seconds):>6} · {count_label(kind, left)} left"
        )
        report.event(
            "batch_done",
            kind=kind,
            jobs=[j["id"] for j in jobs],
            done=done,
            seconds=round(seconds, 3),
        )

    def failed(self, kind, jobs, label, exc, counts) -> None:
        """Count the attempt against each failed job (called while handling ``exc``)."""
        _gate(kind).resume()  # the provider was there: only this request went wrong
        errors = exc.failures if isinstance(exc, PartialBatchError) else {j["id"]: str(exc) for j in jobs}
        if isinstance(exc, (ValueError, AIResponseError)):
            # Claude answered, but not validly: a fresh run won't change that by itself
            # (``retry_failed(transient_only=True)`` skips these); a new prompt, input or
            # task_version reopens the job automatically.
            errors = {jid: INVALID + message for jid, message in errors.items()}
        with self.lock, transaction(self.conn):
            self.conn.executemany(
                "UPDATE ai_jobs SET status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END,"
                "attempts=attempts+1,error=?,owner=NULL,next_retry_at=datetime('now',?),"
                "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                [
                    (self.attempts_allowed, message[:2000], self.cooldown, jid)
                    for jid, message in errors.items()
                ],
            )
        report.event(
            "batch_failed",
            kind=kind,
            errors=errors,
            exception=type(exc).__name__,
            traceback=traceback.format_exc(),
            saved=getattr(exc, "done", 0),
        )
        self.finished.add(kind)
        nfailed = len(errors)
        counts["failed"] += nfailed
        counts["done"] += getattr(exc, "done", 0)
        saved = f" · {exc.done} valid items saved" if isinstance(exc, PartialBatchError) else ""
        exhausted = sum(j["attempts"] + 1 >= self.attempts_allowed for j in jobs if j["id"] in errors)
        retry_note = (
            f"{exhausted} exhausted; retried when the task or input changes"
            if exhausted == nfailed
            else f"retry after {settings.ai.retry_cooldown_minutes:g}m; bounded to {self.attempts_allowed} attempts"
        )
        report.line(
            f"{KIND_NAME[kind]:<11}✗ {nfailed:<4}{label[:34]:<34} failed: {str(exc)[:100]}{saved} ({retry_note})"
        )
        if kind == "image":
            self.images_failed_in_a_row += 1
            limit = settings.images.stop_after_failures
            if self.images_failed_in_a_row >= limit and "image" in self.available:
                # Codex said something we don't recognise, the same way,
                # several times: most likely it can't make images now.
                reason = f"{limit} images failed in a row (last: {str(exc)[:120]})"
                codex.stop(reason)
                self.stop_images()
                report.line(f"images     ■ stopped: {reason}")
                report.event("images_stopped", reason=reason)


def status(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT kind, status, COUNT(*) FROM ai_jobs GROUP BY kind, status ORDER BY kind, status"
        )
    ]


#: Prefix of the stored error when Claude's answer failed validation.
INVALID = "invalid answer: "


def retry_failed(
    conn: sqlite3.Connection, kind: str | None = None, *, include_deferred=False, transient_only=False
) -> int:
    """Put failed jobs back in the queue (and, with ``include_deferred``, end
    retry cooldowns). ``transient_only`` leaves invalid answers alone: asking
    the same question again would fail the same way."""
    failed = "status = 'failed'" + (
        f" AND coalesce(error,'') NOT LIKE '{INVALID}%'" if transient_only else ""
    )
    cur = conn.execute(
        "UPDATE ai_jobs SET attempts=CASE WHEN status='failed' THEN 0 ELSE attempts END, "
        f"status = 'pending', next_retry_at=NULL WHERE (({failed})"
        + (
            " OR (status='pending' AND error IS NOT NULL AND next_retry_at>datetime('now'))"
            if include_deferred
            else ""
        )
        + ")"
        + (" AND kind = ?" if kind else ""),
        (kind,) if kind else (),
    )
    conn.commit()
    return cur.rowcount


def refresh(conn: sqlite3.Connection, list_id: str) -> int:
    """Re-ask Claude for every root in a list (keeps human edits)."""
    ids = [r[0] for r in conn.execute("SELECT lexeme_id FROM list_items WHERE list_id = ?", (list_id,))]
    for lid in ids:
        conn.execute(
            "UPDATE ai_jobs SET status = 'pending', attempts = 0, force_refresh=1, next_retry_at=NULL WHERE subject = ? AND kind IN ('lexeme_enrich', 'phrase_enrich')",
            (lid,),
        )
        # The current card stays published until the new answer replaces it.
    if ids:
        conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    conn.commit()
    return len(ids)


__all__ = ["plan", "drain", "status", "retry_failed", "refresh"]
