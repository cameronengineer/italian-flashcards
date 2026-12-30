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

from . import codex, kaikki, overrides, report
from .db import transaction
from .runtime import writer_lock
from .validation import validate
from .assets import record
from .ai import AI, AIUnavailable, AIResponseError, Gate, LimitReached, gate, limit_reached
from .pool import STOP
from .settings import settings
from .facts import row_key as fact_row_key
from .planning import CARD_ROOTS, study_order, full_form_verbs
from .lexicon import image_exists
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
from .job_planning import DETERMINISTIC_POS as DETERMINISTIC_POS
from .job_planning import (
    _plan_words_and_images as _plan_words_and_images,
    _plan_verb_prompts as _plan_verb_prompts,
    _verb_answer_stored as _verb_answer_stored,
    _plan_mistake_images as _plan_mistake_images,
    _plan_cue_groups as _plan_cue_groups,
    _plan_film_lines as _plan_film_lines,
    _plan_fact_checks as _plan_fact_checks,
    _plan_noun_numbers as _plan_noun_numbers,
    _plan_cue_checks as _plan_cue_checks,
    _list_glosses as _list_glosses,
    _glosses_by_list as _glosses_by_list,
    _taught_as_noun as _taught_as_noun,
    _context_lines as _context_lines,
    _kaikki_entry as _kaikki_entry,
    _meaning_candidates as _meaning_candidates,
    _lexeme_payload as _lexeme_payload,
    _model_view as _model_view,
    _verb_payload as _verb_payload,
)
from .job_results import (
    _check_word as _check_word,
    _check_phrase as _check_phrase,
    _check_verb_prompts as _check_verb_prompts,
    _check_film_gloss as _check_film_gloss,
    _check_film_line as _check_film_line,
    _check_fact as _check_fact,
    _check_noun_number as _check_noun_number,
    _check_cue as _check_cue,
    _letters as _letters,
    _store_verb_prompts as _store_verb_prompts,
    _store_cue_group as _store_cue_group,
    _store_film_gloss as _store_film_gloss,
    _store_film_line as _store_film_line,
    _store_fact_check as _store_fact_check,
    _store_noun_number as _store_noun_number,
    _store_cue_check as _store_cue_check,
)


#: Items per Claude call, per job kind (settings.toml [ai.batch_sizes] overrides).
#: Filled from ``KINDS`` below.
BATCH: dict[str, int] = {}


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
