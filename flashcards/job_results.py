"""Per-task checks and storage. The queue owns the transaction and retries."""

import json
from . import overrides, semantics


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


def _letters(text: str) -> str:
    """Letters and digits only, for checking a gloss covers its line word for word."""
    return "".join(ch for ch in text.casefold() if ch.isalnum())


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
            f"UPDATE senses AS s SET hint=?,also=? WHERE lexeme_id=? AND {semantics.PRIMARY}",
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
