"""Study order and deterministic verb derivation, without provider calls."""

import json
import sqlite3
from .lists import load_plan
from .italian import (
    PERSONS,
    compound,
    contracted,
    pair_compound,
    pair_progressive,
    progressive,
    strip_clitic,
)

#: Words that get cards: those in a list that isn't ``examples_only``. The films
#: are examples-only: their lines appear on other decks' cards, but they have no
#: cards or deck of their own.
CARD_ROOTS = (
    "SELECT li.lexeme_id FROM list_items li JOIN lists l ON l.id = li.list_id "
    "WHERE coalesce(json_extract(l.settings, '$.examples_only'), 0) = 0"
)

#: Verbs with no subject, so their participle never agrees.
IMPERSONAL = {"bisognare", "piovere", "nevicare", "grandinare"}
MODEL_VERBS = {"-are": "parlare", "-ere": "credere", "-ire": "dormire", "-ire (isc)": "finire"}


def study_order(conn: sqlite3.Connection, *, with_knowledge: bool = True) -> dict[str, int]:
    """lexeme id → priority (lower = sooner), from plan.toml + list rank; roots
    you already know go last unless ``with_knowledge`` is False."""
    order = load_plan().list_order()
    pos_of = {lid: i for i, lid in enumerate(order)}
    out: dict[str, int] = {}
    for r in conn.execute(
        "SELECT li.list_id, li.lexeme_id, li.rank FROM list_items li JOIN lists l ON l.id = li.list_id "
        "WHERE coalesce(json_extract(l.settings, '$.examples_only'), 0) = 0"
    ):
        p = pos_of.get(r["list_id"], len(order)) * 100_000 + r["rank"]
        if p < out.get(r["lexeme_id"], 1 << 60):
            out[r["lexeme_id"]] = p
    if not with_knowledge:
        return out
    known = known_roots(conn)
    return {lid: value + (100_000_000 if lid in known else 0) for lid, value in out.items()}


def known_roots(conn):
    # Recognition of a vocabulary/phrase sense is evidence of movie comprehension.
    # Form/noun-drill mastery and production are intentionally distinct skills.
    active = {
        f"{'phrase' if r['pos'] == 'phrase' else 'vocab'}:{r['lexeme_id']}:{r['idx']}": r["lexeme_id"]
        for r in conn.execute(
            "SELECT s.lexeme_id,s.idx,l.pos FROM senses s JOIN lexemes l ON l.id=s.lexeme_id "
            "WHERE s.active=1 AND s.idx=(SELECT min(s2.idx) FROM senses s2 "
            "WHERE s2.lexeme_id=s.lexeme_id AND s2.active=1)"
        )
    }
    # notes.vocab_and_phrases gives only the first active sense a Recognition
    # card, combining the answers there. Secondary senses are Production-only.
    # Numbers and letters have no senses table row but do have recognition notes.
    for row in conn.execute(
        "SELECT n.key,n.lexeme_id FROM v4_notes n JOIN lexemes l ON l.id=n.lexeme_id "
        "WHERE l.pos IN ('num','letter') AND json_extract(n.fields_json,'$.Recognition')='1'"
    ):
        active[row["key"]] = row["lexeme_id"]
    states = {
        r["key"]
        for r in conn.execute(
            "SELECT key FROM card_knowledge WHERE direction='Recognition' AND state='known' AND suspended=0"
        )
    }
    by_root = {}
    for key, lid in active.items():
        by_root.setdefault(lid, []).append(key in states)
    return {lid for lid, values in by_root.items() if all(values)}


def published_directions(conn):
    result = {(r["key"], r["direction"]) for r in conn.execute("SELECT key,direction FROM card_knowledge")}
    # Old identity rows may predate card_knowledge; recover their stored directions.
    for row in conn.execute(
        "SELECT n.key,n.fields_json FROM identity i JOIN v4_notes n ON n.key=i.key WHERE i.kind='v4' AND i.note_id IS NOT NULL"
    ):
        fields = json.loads(row["fields_json"])
        result |= {(row["key"], d) for d in ("Recognition", "Production") if fields.get(d)}
    return result


def new_directions(conn, notes) -> dict[str, int]:
    """note key → how many of its card directions are not in Anki yet.

    Dormant verb forms cost nothing: they are published suspended.
    """
    published = published_directions(conn)
    costs = {}
    for note in notes:
        directions = {(note["key"], d) for d in ("Recognition", "Production") if note["fields"].get(d)}
        costs[note["key"]] = 0 if "fc::dormant" in note.get("tags", []) else len(directions - published)
    return costs


# ── Verb budget (also used by notes.py) ───────────────────────────────────


def full_form_verbs(conn: sqlite3.Connection) -> set[str]:
    """Verbs that get full conjugation cards: model verbs, irregular verbs,
    and the most frequent N (plan.toml [conjugation] full_forms_top)."""
    plan = load_plan()
    top = plan.conjugation.full_forms_top
    rows = conn.execute(
        """SELECT id, lemma, irregular, freq_rank FROM lexemes
           WHERE pos = 'verb' AND forms_json IS NOT NULL AND ignored IS NULL
             AND (id IN ("""
        + CARD_ROOTS
        + """) OR lemma IN (?, ?, ?, ?))""",
        tuple(MODEL_VERBS.values()),
    ).fetchall()
    ranked = sorted((r for r in rows if r["freq_rank"]), key=lambda r: r["freq_rank"])[:top]
    keep = {r["id"] for r in ranked}
    keep |= {r["id"] for r in rows if r["irregular"]}
    models = {r["id"] for r in rows if r["lemma"] in MODEL_VERBS.values()} if plan.cards.patterns else set()
    order = study_order(conn)
    cap = plan.conjugation.max_full_verbs
    published = {
        key.split(":")[1] for key, _direction in published_directions(conn) if key.startswith("form:")
    }
    published |= {
        r[0].split(":")[1]
        for r in conn.execute(
            "SELECT key FROM identity WHERE kind='v4' AND note_id IS NOT NULL AND key LIKE 'form:%'"
        )
    }
    maintained = published & {r["id"] for r in rows}
    fixed = models | maintained
    return fixed | set(
        sorted(keep - fixed, key=lambda lid: (order.get(lid, 1 << 30), lid))[: max(0, cap - len(fixed))]
    )


def plan_tenses() -> list[str]:
    return list(load_plan().conjugation.tenses)


def form_publication() -> dict:
    """Every configured tense is stored and published; only Learning is active."""
    config = load_plan().conjugation
    return {
        "deck": config.deck,
        "tenses": list(config.tenses),
        "learning_tenses": list(config.learning_tenses),
        "imperative_persons": list(config.learning_imperative_persons),
    }


def form_output_reason(key: str, policy: dict | None = None) -> str | None:
    """Why a stored form must not be an Anki note; unrelated keys are unaffected."""
    parts = key.split(":")
    if len(parts) < 4 or parts[0] != "form":
        return None
    policy = form_publication() if policy is None else policy
    if parts[2] not in policy["tenses"]:
        return "Tense retained in the database but disabled for Anki"
    return None


def form_is_learning(tense: str, person: str, policy: dict) -> bool:
    return tense in policy["learning_tenses"] and (
        tense != "imperativo" or person in policy["imperative_persons"]
    )


def form_deck(tense: str, person: str, policy: dict) -> str:
    from .grammar import TENSE_DISPLAY

    # Learning or dormant is not part of the name: dormant cards are tagged
    # fc::dormant and suspended (see form_is_learning).
    name = f"Imperativo con {person}" if tense == "imperativo" else TENSE_DISPLAY[tense]
    return f"{policy['deck']} {name}"


def verb_forms(lexeme: sqlite3.Row, sense=None) -> dict[str, dict[str, tuple[str, str]]]:
    """{tense: {person: (display, audio)}} for the plan's tenses — simple
    tenses from Wiktionary, compound tenses built by rule."""
    from .semantics import usage

    info = json.loads(lexeme["forms_json"] or "{}")
    forms = info.get("forms", {})
    reflexive = bool(info.get("reflexive"))
    # A verb with both auxiliaries whose meaning doesn't settle it gets no compound tense.
    aux = usage(lexeme, sense).get("auxiliary") or info.get("auxiliary")
    pp = strip_clitic(info.get("past_participle") or "", reflexive)
    lemma = lexeme["lemma"]
    ger = strip_clitic(info.get("gerund") or "", reflexive)
    # "-" is Wiktionary's mark for a person the verb doesn't have (volerci: ci vuole, ci
    # vogliono). A single missing form (parere's imperative) is Claude's to exclude.
    persons = [p for p in PERSONS if forms.get("presente", {}).get(p, p).strip("-—")]
    defective = len(persons) < len(PERSONS)
    out: dict[str, dict[str, tuple[str, str]]] = {}
    for tense in plan_tenses():
        if tense in forms:
            written = {p: f for p, f in forms[tense].items() if not defective or f.strip("-—")}
            out[tense] = {p: (contracted(lemma, f),) * 2 for p, f in written.items()}
        elif tense == "passato_prossimo" and pp and aux in ("avere", "essere"):
            out[tense] = {
                p: pair_compound(lemma, aux, "presente", pp, p) or compound(aux, "presente", pp, p, reflexive)
                for p in persons
            }
        elif tense == "condizionale_passato" and pp and aux in ("avere", "essere"):
            out[tense] = {
                p: pair_compound(lemma, aux, "condizionale", pp, p)
                or compound(aux, "condizionale", pp, p, reflexive)
                for p in persons
            }
        elif tense == "presente_progressivo" and ger:
            out[tense] = {
                p: (pair_progressive(lemma, ger, p) or progressive(ger, p, reflexive),) * 2 for p in persons
            }
    if lemma in IMPERSONAL:  # è bisognato: nothing to agree with
        out = {t: {p: (d.replace("/a", ""), a) for p, (d, a) in ps.items()} for t, ps in out.items()}
    return out
