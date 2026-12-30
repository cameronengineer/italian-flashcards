"""Plan provider jobs and their inputs. No provider calls or worker management."""

from __future__ import annotations

from collections import defaultdict
import json
import sqlite3
from typing import TYPE_CHECKING
from . import kaikki, overrides, semantics
from .facts import normalise as fact_key
from .italian import definite_article, gives_away, with_article
from .lexicon import film_examples, film_line_key, image_exists, tidy_line
from .planning import CARD_ROOTS, verb_forms
from .settings import settings
from .util import md5_hex

if TYPE_CHECKING:
    from .queue import _Planning

DETERMINISTIC_POS = ("num", "letter")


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
        f"WHERE {semantics.PRIMARY} AND l.status='ready' AND l.ignored IS NULL"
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
        f"AND {semantics.PRIMARY} WHERE l.status='ready' AND l.ignored IS NULL "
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
