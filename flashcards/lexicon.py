"""The lexicon: one record per root word, built from lists + Kaikki + rules.

``sync()`` reads every list in ``lists.toml``, resolves each row to a
lexeme (lemma + part of speech), fills everything a dictionary or a rule
knows (gender, plural, adjective forms, conjugation table, auxiliary, IPA,
Commons audio, etymology, frequency, cognate rule) and records which lists
each lexeme belongs to. Claude never runs here — it is queued afterwards
(``flashcards.queue``) to write prompts, verify, and add facts.

Facts and images belong to the root: every card of a lexeme (its forms,
phrases …) shows the root's image. Existing images are reused by content
hash; nothing is ever deleted.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
import hashlib
import io
from dataclasses import asdict
from uuid import uuid4
import sqlite3
from functools import lru_cache
from pathlib import Path

from . import kaikki, lists as lists_mod, overrides, report
from .db import transaction
from .runtime import atomic_text, atomic_json
from .facts import normalise as fact_key
from .italian import (
    cognate,
    definite_article,
    normalise_spelling,
    noun_display,
    plain,
    plural_display,
    with_article,
)
from .paths import INPUTS_DIR, LEXICON_DIR
from .util import md5_hex, print_banner

#: Our POS names ← Kaikki's.
_POS_FROM_KAIKKI = {
    "noun": "noun",
    "verb": "verb",
    "adj": "adj",
    "adv": "adv",
    "pron": "pron",
    "conj": "conj",
    "prep": "prep",
    "intj": "intj",
    "num": "num",
    "det": "det",
    "article": "article",
    "phrase": "phrase",
    "prep_phrase": "phrase",
    "proverb": "phrase",
    "contraction": "prep",
    "particle": "adv",
    "name": "name",
    "character": "letter",
}
#: Our POS → the Kaikki POS to look up (explicit: inverting the map above
#: would silently pick e.g. "contraction" for "prep").
KAIKKI_POS = {
    "noun": "noun",
    "verb": "verb",
    "adj": "adj",
    "adv": "adv",
    "pron": "pron",
    "conj": "conj",
    "prep": "prep",
    "intj": "intj",
    "num": "num",
    "article": "article",
    "phrase": "phrase",
    "name": "name",
    "letter": "character",
    "det": "det",
}


def lexeme_id(lemma: str, pos: str) -> str:
    return md5_hex(own_image_key(lemma, pos))


def own_image_key(lemma: str, pos: str) -> str:
    """The ``image_key`` of a picture that is one word's alone (its file is named
    after the lexeme id). Pictures are otherwise found by spelling, and a word can
    share its spelling with another meaning (spesso: often / thick)."""
    return f"lex::{lemma}::{pos}"


# ── Reference data ─────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def frequency() -> dict[str, tuple[int, float | None]]:
    """lemma → (rank, zipf) from SUBTLEX (first = most frequent wordform)."""
    path = INPUTS_DIR / "freqdic" / "subtlex-it.cleaned.csv"
    out: dict[str, tuple[int, float | None]] = {}
    if not path.exists():
        return out
    for rank, r in enumerate(lists_mod.subtlex_rows(path), start=1):
        lemma = normalise_spelling((r.get("dom_lemma") or "").strip().lower())
        if lemma and lemma != "<unknown>" and lemma not in out:
            out[lemma] = (rank, lists_mod.parse_zipf(r.get("zipf")))
    return out


def existing_image(*texts: str | None) -> str | None:
    """The first text whose image already exists on disk (by content hash)."""
    from .assets import image_for

    for t in texts:
        if not t or not t.strip():
            continue
        if image_for(t.strip()):
            return t.strip()
    return None


def image_exists(key: str | None) -> bool:
    return bool(key) and existing_image(key) is not None


def shown_image(conn: sqlite3.Connection, key: str | None) -> str | None:
    """The picture a card shows: the word's own, or, while a replacement is still to
    be drawn, the one it replaces. A card you already study neither waits for its
    new picture nor drops out of the exported decks."""
    row = conn.execute(
        "SELECT j.value FROM metadata m, json_each(m.value) j WHERE m.key='replaced_images' AND j.key=?",
        (key,),
    ).fetchone()
    return row[0] if row and not image_exists(key) else key


# ── Resolution ─────────────────────────────────────────────────────────────


def _own_word(item: lists_mod.Item) -> bool:
    """Never taught as a form of another word: a pronoun or article (ti is not tu, nor gli
    la), and an adjective or noun with an entry of its own, if as another part of speech
    (tale, not talo). A verb form stays one, even if it is an adjective too (formato)."""
    return item.pos in ("pron", "article") or (
        item.pos in ("adj", "noun")
        and any(e.get("pos") not in ("name", "character") for e in kaikki.entries(item.lemma))
    )


def _pick_entry(item: lists_mod.Item) -> dict | None:
    if not kaikki.available() or not item.lemma:
        return None
    want = KAIKKI_POS.get(item.pos or "")
    if item.pos == "phrase":
        found = kaikki.entries(item.lemma.strip("!?.… "))
        return found[0] if found else None
    found = kaikki.entries(item.lemma, want) if want else []
    if not found and want == "article":
        found = kaikki.entries(item.lemma, "det")
    if not found and item.pos:
        # Never fall back to a different part of speech when the list says
        # what it is (the letter "di" is not the preposition "di").
        found = [e for e in kaikki.entries(item.lemma) if _POS_FROM_KAIKKI.get(e.get("pos")) == item.pos]
    if not found and not item.pos:
        found = [e for e in kaikki.entries(item.lemma) if e.get("pos") not in ("name", "character")]
    if not found and " " not in item.lemma and not _own_word(item):
        # An inflected form in the list (CILS "tante") → its lemma ("tanto").
        for lemma, pos, _tags in kaikki.lemmas_for(item.lemma):
            if want and pos != want:
                continue
            found = kaikki.entries(lemma, pos)
            if found:
                break
    if not found:
        return None
    evidence = set(re.findall(r"[a-z]+", (item.english or "").lower())) - {"a", "the", "to", "of", "and"}

    def score(entry):
        words = set(re.findall(r"[a-z]+", " ".join(kaikki.glosses(entry)).lower()))
        # The list's article decides between equals: il capitale, la capitale = capital.
        return len(evidence & words), bool(item.gender) and kaikki.gender(entry) in (item.gender, "both")

    return max(found, key=score)


def _resolve(item: lists_mod.Item, l: lists_mod.ListDef) -> dict:
    """Lexeme record (dict of columns) for one list row."""
    entry = _pick_entry(item)
    if not entry and not item.pos and " " in item.lemma.strip():
        item.pos = "phrase"
        item.display = item.display or item.raw
    pos = item.pos or (_POS_FROM_KAIKKI.get(entry["pos"]) if entry else None) or "word"
    if entry and pos not in ("phrase", "num", "letter"):
        pos = _POS_FROM_KAIKKI.get(entry["pos"], pos) if not item.pos else pos
    lemma = (
        normalise_spelling(item.lemma.strip())
        if pos in ("phrase", "letter", "num")
        else normalise_spelling((entry["word"] if entry else item.lemma).strip())
    )
    if pos not in ("phrase", "letter") and lemma[:1].isupper() and lemma[1:].islower():
        lemma = lemma.lower()
    rec: dict = {
        "id": lexeme_id(lemma, pos),
        "lemma": lemma,
        "pos": pos,
        "in_kaikki": 1 if entry else 0,
        "gender": None,
        "plural": None,
        "forms_json": None,
        "irregular": 0,
        "ipa": None,
        "commons_audio": None,
        "etymology": None,
        "display": item.display or lemma,
    }
    prov: dict = {}
    if entry:
        rec["ipa"] = kaikki.ipa(entry)
        rec["commons_audio"] = kaikki.audio_url(entry)
        rec["etymology"] = entry.get("etymology_text")
        prov.update({k: "kaikki" for k in ("ipa", "etymology") if rec[k]})
        if pos == "noun":
            rec["gender"] = kaikki.gender(entry)
            rec["plural"] = kaikki.plural(entry)
            rec["forms_json"] = json.dumps({"noun_forms": kaikki.noun_forms(entry)}, ensure_ascii=False)
        elif pos == "adj":
            rec["forms_json"] = json.dumps(kaikki.adjective_forms(entry), ensure_ascii=False)
        elif pos == "verb":
            info = kaikki.verb_info(entry)
            rec["forms_json"] = json.dumps(info, ensure_ascii=False)
            rec["irregular"] = 1 if info.get("irregular") else 0
    elif pos in ("pron", "article", "adj", "adv", "conj"):
        # Listed as another part of speech (questo, ogni: det): said the same, unless it
        # can be said in two ways (però; pero without its accent).
        said = {kaikki.ipa(e) for e in kaikki.entries(item.lemma) if e.get("pos") != "name"} - {None}
        if len(said) == 1:
            rec["ipa"], prov["ipa"] = said.pop(), "kaikki"
    if pos == "noun":
        rec["gender"] = rec["gender"] or item.gender
        display = noun_display(lemma, rec["gender"])
        if display and entry and kaikki.plural_only(entry):
            rec["display"] = plural_display(lemma, rec["gender"])  # le nozze
        elif display:
            rec["display"] = display
        elif item.gender:
            rec["display"] = with_article(definite_article(lemma, item.gender), lemma)
        prov["gender"] = "kaikki" if entry and kaikki.gender(entry) else ("list" if item.gender else None)
    rank, zipf = frequency().get(lemma.lower(), (item.context.get("freq_rank"), item.context.get("zipf")))
    rec["freq_rank"], rec["zipf"] = rank, zipf
    gloss = (kaikki.glosses(entry)[0] if entry and kaikki.glosses(entry) else item.english) or ""
    first_word = gloss.split(",")[0].split(";")[0].removeprefix("to ").strip().split(" ")[0]
    if first_word and pos not in ("phrase", "letter", "num"):
        score, rule = cognate(lemma, first_word)
        if score >= 0.88 and score < 1.0:
            rec["cognate_rule"], rec["cognate_score"] = rule or "similar spelling", round(score, 3)
    rec["provenance"] = json.dumps({k: v for k, v in prov.items() if v}, sort_keys=True)
    return rec


# ── Sync ───────────────────────────────────────────────────────────────────

_LEXEME_COLS = [
    "id",
    "lemma",
    "pos",
    "display",
    "gender",
    "plural",
    "forms_json",
    "irregular",
    "ipa",
    "commons_audio",
    "etymology",
    "in_kaikki",
    "zipf",
    "freq_rank",
    "cognate_rule",
    "cognate_score",
    "provenance",
]


def _source(l: lists_mod.ListDef) -> str:
    return str(l.path.relative_to(INPUTS_DIR)) if l.path else l.id


def renamed_lists(conn: sqlite3.Connection, defs: list[lists_mod.ListDef]) -> dict[str, str]:
    """old id → new id of each list that is plainly the same one under another id:
    the same kind and source file, and the same deck where several lists share those.

    Ids can also be swapped or passed on (a → b, b → c). Without one clear match the
    old list counts as removed and the new one as new.
    """

    def described(list_id, kind, source, deck):
        return kind, "" if source == list_id else source, deck  # a list without a file

    stored = {
        r["id"]: described(r["id"], r["kind"], json.loads(r["settings"] or "{}").get("path"), r["deck"])
        for r in conn.execute("SELECT * FROM lists")
    }
    given = {l.id: described(l.id, l.kind, _source(l), l.deck) for l in defs}
    kept = {i for i in stored.keys() & given.keys() if stored[i][:2] == given[i][:2]}
    renamed = {}
    for parts in (2, 3):  # kind and file; then the deck too
        olds, news = defaultdict(list), defaultdict(list)
        for found, ids in ((stored, olds), (given, news)):
            for list_id in found.keys() - kept:
                ids[found[list_id][:parts]].append(list_id)
        renamed |= {ids[0]: news[d][0] for d, ids in olds.items() if len(ids) == len(news[d]) == 1}
    # An id that is in use before and after is only passed on when both its lists are found.
    while unclear := [
        old
        for old, new in renamed.items()
        if (old in given and old not in renamed.values()) or (new in stored and new not in renamed)
    ]:
        for old in unclear:
            del renamed[old]
    return renamed


def _rename_lists(conn: sqlite3.Connection, renamed: dict[str, str]) -> None:
    """Move what is kept under a list's old id to its new one, so its notes stay the
    same notes. Anki's own copy of the key follows at the next sync (reconcile)."""
    # What an earlier list left under a new id moves out of the way, to an id now free.
    left, free = set(renamed.values()) - set(renamed), set(renamed) - set(renamed.values())
    renamed = {**renamed, **dict(zip(sorted(left), sorted(free), strict=True))}
    conn.executemany(
        "UPDATE lexemes SET key_list=? WHERE id=?",
        [
            (renamed[r["key_list"]], r["id"])
            for r in conn.execute("SELECT id, key_list FROM lexemes").fetchall()
            if r["key_list"] in renamed
        ],
    )
    for table in ("identity", "retirements", "mnemonics", "card_knowledge"):
        for old, new in renamed.items():  # by way of "@>": two lists may be swapping ids
            conn.execute(
                f"UPDATE {table} SET key = substr(key, 1, instr(key, '@')) || '>' || ? WHERE key LIKE '%@' || ?",
                (new, old),
            )
        conn.execute(f"UPDATE {table} SET key = replace(key, '@>', '@') WHERE key LIKE '%@>%'")
    # The lists' own English a word was last asked with: an edited row is still noticed.
    for r in conn.execute("SELECT id, payload FROM ai_jobs WHERE payload LIKE '%\"_glosses\"%'").fetchall():
        payload = json.loads(r["payload"])
        if renamed.keys() & payload["_glosses"].keys():
            payload["_glosses"] = {renamed.get(l, l): g for l, g in payload["_glosses"].items()}
            conn.execute(
                "UPDATE ai_jobs SET payload=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), r["id"]),
            )


def sync(conn: sqlite3.Connection) -> dict:
    """Stage every source before atomically publishing memberships and observations."""
    if report.VERBOSE:
        print_banner("lexicon — resolve lists to root words")
    defs = lists_mod.load()
    errors = lists_mod.validate(defs)
    if errors:
        raise ValueError("lists.toml / plan.toml errors: " + "; ".join(errors))
    if not kaikki.available():
        raise ValueError("Kaikki index missing — run `flashcards kaikki import` first.")
    staged = []
    generation = uuid4().hex
    renamed = renamed_lists(conn, defs)
    # One raw spelling can be several roots (movie "molto" adv + det), so compare sets.
    old: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in conn.execute("SELECT list_id,raw,lexeme_id FROM list_items"):
        old[(renamed.get(r["list_id"], r["list_id"]), r["raw"])].add(r["lexeme_id"])
    for l in defs:
        if l.extras.get("optional") and (not l.path or not l.path.exists()):
            continue
        items = lists_mod.read(l)
        previous = sum(len(ids) for (lid, _raw), ids in old.items() if lid == l.id)
        minimum = 1 - float(l.extras.get("max_drop_ratio", 0.5))
        if previous >= 20 and len(items) < previous * minimum and not l.extras.get("allow_empty"):
            raise ValueError(
                f"{l.id}: source shrank from {previous} to {len(items)}; inspect before setting allow_empty=true"
            )
        source_hash = (
            hashlib.sha256(l.path.read_bytes()).hexdigest()
            if l.path
            else md5_hex(json.dumps(asdict(l), default=str, sort_keys=True))
        )
        staged.append((l, [(it, _resolve(it, l)) for it in items if it.lemma], source_hash))
    stats, repairs = {}, []
    # Words whose dictionary entry was chosen by a list's English.
    by_english = set()
    with transaction(conn):
        human = {(r[0], r[1]) for r in conn.execute("SELECT lexeme_id, field FROM overrides")}
        # Lists taken out of lists.toml (an optional list whose file is missing is not "removed").
        removed = sorted(
            {r[0] for r in conn.execute("SELECT id FROM lists")} - {l.id for l in defs} - renamed.keys()
        )
        if renamed:
            _rename_lists(conn, renamed)
        conn.execute("DELETE FROM source_observations")
        conn.execute("DELETE FROM list_items")
        conn.execute("DELETE FROM lists")
        for l, items, source_hash in staged:
            conn.execute(
                "INSERT INTO lists(id,kind,title,deck,settings) VALUES(?,?,?,?,?)",
                (
                    l.id,
                    l.kind,
                    l.title,
                    l.deck,
                    json.dumps(
                        {
                            "facts": l.facts,
                            "recognition_only": l.recognition_only,
                            "path": _source(l),
                            **l.extras,
                        }
                    ),
                ),
            )
            seen, n_new = set(), 0
            for rank, (item, rec) in enumerate(items, 1):
                lid = rec["id"]
                previous = conn.execute("SELECT * FROM lexemes WHERE id=?", (lid,)).fetchone()
                if previous is None:
                    n_new += 1
                    conn.execute(
                        f"INSERT INTO lexemes ({', '.join(_LEXEME_COLS)}) VALUES ({', '.join('?' * len(_LEXEME_COLS))})",
                        tuple(rec.get(k) for k in _LEXEME_COLS),
                    )
                else:
                    prov = json.loads(previous["provenance"] or "{}")
                    # A list without English can't tell la radio from il radio (radius), so it
                    # changes nothing the right entry has; that one may lack only the IPA.
                    guess = lid in by_english and not item.english
                    cols = [
                        c
                        for c in _LEXEME_COLS[3:]
                        if c != "provenance"
                        and (not guess or c in ("freq_rank", "zipf") or c == "ipa" and not previous[c])
                        and prov.get(c) != "human"
                        and (lid, "forms" if c == "forms_json" else c) not in human
                    ]
                    if cols:
                        conn.execute(
                            f"UPDATE lexemes SET {', '.join(f'{c}=?' for c in cols)} WHERE id=?",
                            (*[rec.get(c) for c in cols], lid),
                        )
                    merged = {**json.loads(rec["provenance"] or "{}"), **prov}
                    conn.execute(
                        "UPDATE lexemes SET provenance=? WHERE id=?",
                        (json.dumps(merged, sort_keys=True), lid),
                    )
                if item.english:
                    by_english.add(lid)
                conn.execute(
                    "INSERT INTO source_observations VALUES(?,?,?,?,?,?,?)",
                    (
                        l.id,
                        str(item.context.get("row", rank)),
                        lid,
                        item.raw,
                        json.dumps(asdict(item), ensure_ascii=False),
                        source_hash,
                        generation,
                    ),
                )
                if lid not in seen:
                    conn.execute(
                        "INSERT INTO list_items(list_id,lexeme_id,rank,raw,hint,context) VALUES(?,?,?,?,?,?)",
                        (
                            l.id,
                            lid,
                            rank,
                            item.raw,
                            item.english or None,
                            json.dumps(item.context, ensure_ascii=False),
                        ),
                    )
                    seen.add(lid)
                elif l.kind == "movie":
                    # Several analyzed lemmas can resolve to the same root.
                    # Preserve their total token mass in the deduplicated list.
                    prior_context = json.loads(
                        conn.execute(
                            "SELECT context FROM list_items WHERE list_id=? AND lexeme_id=?", (l.id, lid)
                        ).fetchone()[0]
                        or "{}"
                    )
                    prior_context["count"] = prior_context.get("count", 0) + item.context.get("count", 0)
                    prior_context["forms"] = list(
                        dict.fromkeys(prior_context.get("forms", []) + item.context.get("forms", []))
                    )
                    times = [
                        t for t in (prior_context.get("first_seen"), item.context.get("first_seen")) if t
                    ]
                    if times:
                        prior_context["first_seen"] = min(times, key=lambda t: tuple(map(int, t.split(":"))))
                    conn.execute(
                        "UPDATE list_items SET context=? WHERE list_id=? AND lexeme_id=?",
                        (json.dumps(prior_context, ensure_ascii=False), l.id, lid),
                    )
                prior = old.get((l.id, item.raw), set())
                if prior and lid not in prior:
                    for was in sorted(prior):
                        repairs.append(
                            {
                                "list": l.id,
                                "raw": item.raw,
                                "old": was,
                                "new": lid,
                                "lemma": rec["lemma"],
                                "pos": rec["pos"],
                            }
                        )
            stats[l.id] = {"items": len(seen), "new_lexemes": n_new}
            report.detail(f"  {l.id:<18} {len(seen):>5} words (+{n_new} new)")
        # A root whose identity changed one-to-one takes its human edits with it.
        destinations = {}
        for repair in repairs:
            destinations.setdefault(repair["old"], set()).add(repair["new"])
        for old_id, targets in destinations.items():
            active = conn.execute("SELECT 1 FROM list_items WHERE lexeme_id=?", (old_id,)).fetchone()
            if len(targets) != 1 or active:
                continue  # split identities require review; never guess scheduling transfer
            target = next(iter(targets))
            # A corrected source reading can point to a different, already studied
            # part of speech. Never copy noun-specific edits onto that target.
            if (
                conn.execute(
                    "SELECT count(DISTINCT pos) FROM lexemes WHERE id IN (?,?)", (old_id, target)
                ).fetchone()[0]
                != 1
            ):
                continue
            for o in conn.execute("SELECT * FROM overrides WHERE lexeme_id=?", (old_id,)).fetchall():
                if not conn.execute(
                    "SELECT 1 FROM overrides WHERE lexeme_id=? AND field=?", (target, o["field"])
                ).fetchone():
                    overrides.set_override(
                        conn,
                        target,
                        o["field"],
                        json.loads(o["value_json"]),
                        reason="migrated input identity; review required",
                        author=o["author"],  # an audit fix stays the audit's
                    )
        if renamed:
            stats["_renamed"] = renamed
        if removed:
            stats["_removed"] = {
                "lists": removed,
                "cards": _retire_removed_lists(conn, removed),
            }
        _forget_returned_words(conn)
        # Repaired targets keep their status: new roots are verified by Claude
        # like any other, and correct existing roots must not be demoted.
        overrides.apply(conn)
        conn.execute("INSERT OR REPLACE INTO metadata VALUES('source_generation',?)", (generation,))
        conn.execute("INSERT OR REPLACE INTO metadata VALUES('dictionary_version',?)", (kaikki.version(),))
        conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    _assign_images(conn)
    from .paths import PROJECT_ROOT

    atomic_json(
        PROJECT_ROOT / "audit_reports" / "input_repairs_latest.json",
        {"generation": generation, "repairs": repairs},
    )
    report.detail(f"  {len(repairs)} source identity changes recorded; existing media retained")
    return stats


_RESOLVER_SOURCES = (
    "lexicon.py",
    "lists.py",
    "srt.py",
    "italian.py",
    "kaikki.py",
    "domain.py",
    "overrides.py",
)


def inputs_signature() -> str:
    """Everything the lexicon is computed from: lists.toml, each list's source
    file, the frequency list, the dictionary, and the resolver code itself."""
    h = hashlib.sha256(lists_mod.LISTS_PATH.read_bytes())
    for l in lists_mod.load():
        if l.path and l.path.exists():
            h.update(str(l.path.relative_to(INPUTS_DIR)).encode())
            h.update(hashlib.sha256(l.path.read_bytes()).digest())
    freq = INPUTS_DIR / "freqdic" / "subtlex-it.cleaned.csv"
    if freq.exists():
        h.update(hashlib.sha256(freq.read_bytes()).digest())
    h.update(kaikki.version().encode())
    for name in _RESOLVER_SOURCES:
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()


def sync_if_changed(conn: sqlite3.Connection) -> dict | None:
    """``sync`` unless nothing it depends on changed since the last one (returns None then)."""
    signature = inputs_signature()
    row = conn.execute("SELECT value FROM metadata WHERE key='lexicon_inputs'").fetchone()
    if row and row[0] == signature and conn.execute("SELECT 1 FROM list_items LIMIT 1").fetchone():
        return None
    stats = sync(conn)
    conn.execute("INSERT OR REPLACE INTO metadata VALUES('lexicon_inputs',?)", (signature,))
    conn.commit()
    return stats


#: How _retire_removed_lists words its reason, before the names of the lists.
LIST_REMOVED = "list removed from lists.toml: "


def _forget_returned_words(conn: sqlite3.Connection) -> None:
    """A word that is back in a list no longer leaves Anki because its old list
    went: the old reason would delete its note, with its study history, the next
    time the note is not wanted for a moment."""
    conn.execute(
        "DELETE FROM retirements WHERE substr(reason, 1, ?) = ? "
        "AND EXISTS (SELECT 1 FROM list_items WHERE instr(retirements.key, ':' || lexeme_id) > 0)",
        (len(LIST_REMOVED), LIST_REMOVED),
    )


def _retire_removed_lists(conn: sqlite3.Connection, removed: list[str]) -> int:
    """Mark the Anki notes of removed lists for retirement; returns how many.

    Covers notes whose root no longer belongs to any list. The Anki sync deletes
    obsolete notes after re-checking each, including studied notes. Generated
    content and media stay.
    """
    reason = LIST_REMOVED + ", ".join(removed)
    still = {r[0] for r in conn.execute("SELECT DISTINCT lexeme_id FROM list_items")}
    keys = [
        key
        for (key,) in conn.execute("SELECT key FROM identity WHERE kind='v4'")
        if key.split(":")[0] in ("vocab", "phrase", "form", "nphrase", "cognate")
        and key.split(":")[1] not in still
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO retirements(key, reason) VALUES(?, ?)", [(k, reason) for k in keys]
    )
    report.detail(
        f"  removed lists {removed}: {len(keys)} Anki notes marked for retirement (including studied)"
    )
    return len(keys)


def new_picture(conn: sqlite3.Connection, lexeme_id: str) -> str:
    """The ``image_key`` for a new picture of a word whose meaning has changed. Its
    cards show the old picture until the new one is drawn (``shown_image``)."""
    lemma, pos, old = conn.execute(
        "SELECT lemma, pos, image_key FROM lexemes WHERE id=?", (lexeme_id,)
    ).fetchone()
    meaning = conn.execute(
        "SELECT prompt FROM senses WHERE lexeme_id=? AND active=1 ORDER BY idx", (lexeme_id,)
    ).fetchone()[0]
    key = f"{own_image_key(lemma, pos)}::{meaning}"
    if key != old:
        row = conn.execute("SELECT value FROM metadata WHERE key='replaced_images'").fetchone()
        replaced = json.loads(row[0]) if row else {}
        replaced[key] = shown_image(conn, old)
        conn.execute(
            "INSERT OR REPLACE INTO metadata VALUES('replaced_images',?)",
            (json.dumps(replaced, ensure_ascii=False, sort_keys=True),),
        )
    return key


def _assign_images(conn: sqlite3.Connection) -> None:
    """Reuse an existing image per root where one exists; never delete.

    A picture belongs to one word. A word getting its first card (it has no
    ``key_list`` yet) that is spelled like another (spesso = thick, where spesso =
    often already has the picture) gets an image key of its own, so its own picture
    is drawn. Pictures of words that have, or had, a card never change here, except
    that one drawn for a word alone is always the one it shows, also after an older
    database is restored, and one drawn again for a new meaning (the override
    "picture") goes before that.
    """
    from .planning import CARD_ROOTS

    redrawn = {
        lid: json.loads(value)
        for lid, value in conn.execute("SELECT lexeme_id, value_json FROM overrides WHERE field='picture'")
    }
    for lid, lemma, pos in conn.execute("SELECT id, lemma, pos FROM lexemes").fetchall():
        own = redrawn.get(lid) or own_image_key(lemma, pos)
        if lid in redrawn or image_exists(own):
            conn.execute("UPDATE lexemes SET image_key = ? WHERE id = ?", (own, lid))
    rows = conn.execute(
        "SELECT id, lemma, pos, display, image_key, key_list, "
        f"ignored IS NULL AND id IN ({CARD_ROOTS}) AS has_card FROM lexemes "
        "ORDER BY key_list IS NULL, has_card DESC, rowid"
    ).fetchall()
    # image key → the word whose cards show it
    owner: dict[str, str] = {}
    for r in rows:
        if r["key_list"] and image_exists(r["image_key"]):
            owner.setdefault(r["image_key"], r["id"])
    have = 0
    for r in rows:
        if r["id"] in redrawn:
            have += image_exists(r["image_key"])
            continue
        key, own = r["image_key"], own_image_key(r["lemma"], r["pos"])
        first_card = r["has_card"] and not r["key_list"]
        exists = image_exists(key)
        if key != own and not (exists and (not first_card or owner.setdefault(key, r["id"]) == r["id"])):
            key = existing_image(r["display"], r["lemma"]) or r["lemma"]
            if r["has_card"] and owner.setdefault(key, r["id"]) != r["id"]:
                key = own
            conn.execute("UPDATE lexemes SET image_key = ? WHERE id = ?", (key, r["id"]))
            exists = image_exists(key)
        have += exists
    conn.commit()
    report.detail(f"  images: {have} roots reuse an existing image")


# ── Git export ─────────────────────────────────────────────────────────────


def film_line(text: str) -> str:
    """A film line as a card shows it: one line, without its own outer quotes."""
    return " ".join((text or "").split()).strip('"“”«»').strip()


#: Small words a subtitle capitalises only because it broke the line there.
_LINE_BREAK_CAPITAL = re.compile(
    r"(?<=[a-zàèéìòù,] )(?=(?:In|Il|Lo|La|Le|Gli|Un|Una|Per|Perché|Che|Quando|Quello|Come|Se|Ma|E|È|Né|Non|"
    r"Nel|Nella|Nei|All|Con|Dove|Mi|Ti|Si|Ci|Ho|Sono|Poi|Mentre|Altrimenti)\b)(\w)"
)


def tidy_line(text: str) -> str:
    """A film line without its subtitle's typing slips (un po 'di → un po' di, a
    capital where the line broke). For showing only: glosses are kept by ``film_line``."""
    text = re.sub(r"\bpo ?[’'] ?(?=\w)", "po' ", text)
    text = re.sub(r"\bpo [’'](?!\w)", "po'", text)
    text = re.sub(r"\bbit [’'] ?(?=\w)", "bit ", text)  # the same slip in the word-for-word line
    text = re.sub(r"\bbit [’'](?!\w)", "bit", text)
    text = _LINE_BREAK_CAPITAL.sub(lambda m: m[1].lower(), text)
    return text.removesuffix('",').rstrip() if text.count('"') % 2 else text


def film_line_key(text: str) -> str:
    return md5_hex(film_line(text))


#: Lines the audit may take off a word before it gets no example at all: by then
#: the films use another word spelled the same (è successo, on il successo).
MAX_DROPPED_EXAMPLES = 2


def film_examples(conn: sqlite3.Connection) -> dict[str, dict]:
    """lexeme id → the film line its card shows (and where it's from).

    Shared by the card builder and the queue, so the word-for-word gloss is
    always made for exactly the line on the card.
    """
    out: dict[str, dict] = {}
    # Lines the audit took off a word: they show another word spelled the same
    # (Vai piano = slowly, on il piano = plan). The word's next line is used instead.
    dropped = {
        r[0]: set(json.loads(r[1]))
        for r in conn.execute("SELECT lexeme_id, value_json FROM overrides WHERE field='dropped_examples'")
    }
    broken = {r[0] for r in conn.execute("SELECT key FROM film_lines WHERE ok=0")}
    for r in conn.execute(
        "SELECT list_id, lexeme_id, context FROM list_items WHERE context IS NOT NULL ORDER BY list_id, rank"
    ):
        if r["lexeme_id"] in out or len(dropped.get(r["lexeme_id"], ())) >= MAX_DROPPED_EXAMPLES:
            continue
        ctx = json.loads(r["context"])
        others = ctx.pop("more_examples", [])
        for text, at in [(ctx.get("example"), ctx.get("example_at")), *others]:
            line = film_line(text or "")
            if line and line not in dropped.get(r["lexeme_id"], ()) and md5_hex(line) not in broken:
                out[r["lexeme_id"]] = {**ctx, "list": r["list_id"], "example": line, "example_at": at}
                break
    return out


#: Beside lexemes.jsonl: the hash of the file as the pipeline last wrote it. Kept
#: outside the database, so it still tells our own file from an edited one after
#: an older database has been put back.
EXPORT_MARK = ".exported.sha256"


def _file_state(conn: sqlite3.Connection) -> str:
    """What lexicon/lexemes.jsonl is to this database: ``missing``; ``current``
    (this database wrote it, and nobody has edited it since); ``newer`` (the
    pipeline wrote it, but from another state of the database: a backup was
    restored); or ``edited``."""
    path = LEXICON_DIR / "lexemes.jsonl"
    if not path.exists():
        return "missing"
    found = hashlib.sha256(path.read_bytes()).hexdigest()
    written = conn.execute("SELECT value FROM metadata WHERE key='lexicon_export_sha'").fetchone()
    if written and found == written[0]:
        return "current"
    mark = LEXICON_DIR / EXPORT_MARK
    if mark.exists() and found == mark.read_text(encoding="utf-8").strip():
        return "newer"
    return "edited"


def export_jsonl(conn: sqlite3.Connection) -> Path:
    """lexicon/lexemes.jsonl + lexicon/lists.jsonl (sorted, diff-friendly).

    A field you corrected has provenance ``human``, one the audit corrected
    ``audit``: only ``human`` fields are read back (import_human_edits).

    Only the lists in lists.toml are exported: a list taken out (and words only
    it had) leaves the files at once, even before the next run re-reads the
    lists. Film lines aren't repeated here.
    """
    LEXICON_DIR.mkdir(exist_ok=True)
    out = LEXICON_DIR / "lexemes.jsonl"
    # Edited since it was last written (say while a long run was going)? Take the
    # edits in first rather than writing over them.
    if _file_state(conn) in ("edited", "newer"):
        changed = import_human_edits(conn)
        if changed:
            report.line(
                f"your edits: {report.plural(changed, 'field')} marked human in lexicon/lexemes.jsonl, taken in"
            )
    configured = sorted(l.id for l in lists_mod.load())
    marks = ",".join("?" for _ in configured)
    audited = {
        (r[0], r[1]) for r in conn.execute("SELECT lexeme_id, field FROM overrides WHERE author='audit'")
    }
    senses: dict[str, list] = {}
    for s in conn.execute("SELECT * FROM senses WHERE active=1 ORDER BY lexeme_id, idx"):
        senses.setdefault(s["lexeme_id"], []).append(
            {
                "idx": s["idx"],
                "features": json.loads(s["features"] or "{}"),
                **{
                    k: s[k]
                    for k in ("prompt", "hint", "register", "note", "also", "provenance", "source_id")
                    if s[k]
                },
                **({"provenance": "audit"} if (s["lexeme_id"], "senses") in audited else {}),
            }
        )
    facts = {r["word"]: r for r in conn.execute("SELECT * FROM word_facts WHERE has_fact = 1")}
    own_facts = overrides.own_facts(conn)
    with io.StringIO() as fh:
        for r in conn.execute(
            f"SELECT * FROM lexemes WHERE id IN (SELECT lexeme_id FROM list_items WHERE list_id IN ({marks})) "
            "ORDER BY lemma, pos",
            configured,
        ):
            f = own_facts.get(r["id"]) or facts.get(fact_key(r["lemma"]))
            rec = {
                "id": r["id"],
                "lemma": r["lemma"],
                "pos": r["pos"],
                "display": r["display"],
                "gender": r["gender"],
                "plural": r["plural"],
                "english_plural": r["english_plural"],
                "forms": json.loads(r["forms_json"]) if r["forms_json"] else None,
                "irregular": bool(r["irregular"]),
                "ipa": r["ipa"],
                "etymology": r["etymology"],
                "freq_rank": r["freq_rank"],
                "cognate_rule": r["cognate_rule"],
                # The text whose hash names this root's image file: the only record,
                # outside the database, of which existing image belongs to which word.
                "image_key": r["image_key"],
                "senses": senses.get(r["id"]),
                "fact": {
                    "kind": f["kind"],
                    "text": f["checked_text"] if f["checked"] == "fix" and f["checked_text"] else f["fact"],
                    "confidence": f["confidence"],
                    "checked": f["checked"],
                }
                if f and f["checked"] != "drop"
                else None,
                "status": r["status"],
                "ignored": r["ignored"],
                "provenance": {
                    k: "audit" if (r["id"], k) in audited else v
                    for k, v in json.loads(r["provenance"] or "{}").items()
                },
            }
            fh.write(
                json.dumps(
                    {k: v for k, v in rec.items() if v not in (None, [], {})},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
        text = fh.getvalue()
        atomic_text(out, text)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        atomic_text(LEXICON_DIR / EXPORT_MARK, sha + "\n")
        conn.execute("INSERT OR REPLACE INTO metadata VALUES('lexicon_export_sha',?)", (sha,))
        conn.commit()
    with io.StringIO() as fh:
        for r in conn.execute(
            f"""SELECT li.list_id, li.rank, li.raw, li.hint, l.lemma, l.pos, li.context
               FROM list_items li JOIN lexemes l ON l.id = li.lexeme_id WHERE li.list_id IN ({marks})
               ORDER BY li.list_id, li.rank""",
            configured,
        ):
            ctx = json.loads(r["context"]) if r["context"] else {}
            ctx.pop("more_examples", None)
            ctx.pop("example", None)  # already in inputs/movies/<film>/words.csv
            rec = {
                "list": r["list_id"],
                "rank": r["rank"],
                "raw": r["raw"],
                "hint": r["hint"],
                "lemma": r["lemma"],
                "pos": r["pos"],
                "context": ctx or None,
            }
            fh.write(
                json.dumps(
                    {k: v for k, v in rec.items() if v is not None}, ensure_ascii=False, sort_keys=True
                )
                + "\n"
            )
        atomic_text(LEXICON_DIR / "lists.jsonl", fh.getvalue())
    # Note identities (your Anki note IDs) stay in the database and its backups.
    return out


def import_human_edits(conn: sqlite3.Connection) -> int:
    """Take in every field marked ``human`` in lexicon/lexemes.jsonl; returns how
    many are new or changed (the notes are rebuilt only then).

    After a backup is restored the file is newer than the database. Your edits in
    it were accepted before, so they go back in even where the restored wording
    differs. Those to words the restored database doesn't have yet wait: once the
    lists are read again, the next export takes them in.
    """
    path = LEXICON_DIR / "lexemes.jsonl"
    state = _file_state(conn)
    if state == "missing":
        return 0
    records = []
    if state != "current":
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # Files written before December 2026 marked the audit's corrections human too.
    names_audit = any("audit" in (rec.get("provenance") or {}).values() for rec in records)
    n = 0
    with transaction(conn):
        for rec in records:
            human = [k for k, v in (rec.get("provenance") or {}).items() if v == "human"]
            for field in human:
                if not conn.execute("SELECT 1 FROM lexemes WHERE id=?", (rec["id"],)).fetchone():
                    if state == "newer":
                        break
                    raise ValueError(
                        f"Human override references missing lexeme {rec['id']}; restore the authoritative database first"
                    )
                value = rec.get(field)
                author = overrides.stored_by(conn, rec["id"], field, value)
                if author == "human" or (author and not names_audit):
                    continue
                if field == "senses" and state == "newer":
                    value = [{**s, "same_meaning": True} for s in value or []]
                if field == "fact" and value is None:
                    value = {"text": ""}  # a fact taken off the word leaves no "fact" in the file
                n += overrides.set_override(conn, rec["id"], field, value)
        overrides.apply(conn)
        if n:
            conn.execute("DELETE FROM metadata WHERE key='notes_generation'")
    return n


__all__ = ["sync", "export_jsonl", "import_human_edits", "lexeme_id", "frequency", "image_exists", "plain"]
