"""Multi-level card audit on your Claude subscription (``./run.sh audit``).

Every published card goes through levels of review until it is right:

0. script checks (free): an empty side, stray markup, a repeated word, a
   missing picture or recording;
1. two reviewers read every card: one for meaning and English, one for the
   Italian (spelling, gender, agreement, conjugation, IPA, example, fact);
2. a fixer decides each reported problem (a real problem, not a problem, or
   not fixable with text) and writes changes at their source;
3. a checker who did not write them checks every decision and change;
   rejected ones go back to the fixer, up to ``[audit] max_rounds`` rounds;
4. approved changes are stored as overrides (like your own edits in
   lexicon/lexemes.jsonl), the cards are rebuilt, and the cards that changed
   go back to level 1 (``[audit] passes``).

A change is made where the card's content comes from (the word's display,
gender, plural, meaning, hint, note, fact, or a verb form's English prompt),
so it fixes the word on every card built from it, in every deck. Nothing
waits for you: problems that stay unresolved are kept as information
(``./run.sh review``), and the next ``./run.sh`` puts the fixes into Anki.

A card is reviewed once per content: the same card in four decks is one
review, and a card is reviewed again only when it changes or the audit rules
do (``tasks.AUDIT_RULES_VERSION``). Every Claude answer is cached, so a run
that stops at the usage limit carries on where it stopped next time.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import overrides, quality, report
from .ai import AI, LimitReached
from .assets import locate
from .facts import normalise as fact_key
from .italian import noun_display
from .lexicon import film_examples
from .pool import run_pool
from .settings import settings
from .tasks import (
    AUDIT_CHANGES,
    AUDIT_CHECK,
    AUDIT_FIELDS,
    AUDIT_FIX,
    AUDIT_ITALIAN,
    AUDIT_MEANING,
    AUDIT_RULES_VERSION,
)

#: Card fields the reviewers read (Labels as plain text; Caution as context).
SHOWN = (
    "Italian",
    "English",
    "Hint",
    "Labels",
    "Details",
    "Forms",
    "IPA",
    "Example",
    "Note",
    "Fact",
    "Caution",
)
CARD_TYPES = {
    "vocab": "word card",
    "phrase": "expression",
    "form": "verb form",
    "nphrase": "noun phrase",
    "cognate": "cognate",
}
#: Card types with a "tense" and "subject", which form_english and drop_form go by.
NAMED_CARDS = {"form", "nphrase"}
REVIEWERS = {AUDIT_MEANING.name: "meaning reviewer", AUDIT_ITALIAN.name: "Italian reviewer"}
GENDERS = {"masculine", "feminine", "both"}
#: Who the overrides made here belong to; anyone else's are never overwritten.
AUTHOR = "audit"
SENSE_CHANGES = {"meaning": "prompt", "hint": "hint", "note": "note"}


# ── What gets reviewed ─────────────────────────────────────────────────────


@dataclass
class Card:
    hash: str
    keys: list[str]
    lexeme_id: str
    card_type: str
    tense: str
    person: str
    text: dict
    media: list[str]
    sort: int
    deck: str


@dataclass
class Group:
    """One word and those of its cards that need a review."""

    lexeme_id: str
    word: dict
    cards: list[Card] = field(default_factory=list)

    @property
    def sort(self) -> int:
        return min(c.sort for c in self.cards)


@dataclass
class Problem:
    card: str  # card id within the unit
    field: str
    issue: str
    severity: int
    by: str


@dataclass
class UnitResult:
    problems: list[Problem] = field(default_factory=list)
    decisions: dict[int, dict] = field(default_factory=dict)  # problem index → decision (+ checker ok)
    changes: list[dict] = field(default_factory=list)  # approved changes
    rounds: int = 0
    approved: bool = True  # every decision and change was approved in the last round


def _plain(value: str) -> str:
    # Label pills read "verb · Condizionale Presente · io".
    return quality.text(re.sub(r"</span>\s*<span", "</span> · <span", value or ""))


def card_text(fields: dict) -> dict:
    out = {}
    for name in SHOWN:
        value = _plain(fields.get(name, ""))
        if value:
            out[name.lower()] = value
    return out


def media_files(fields: dict) -> list[str]:
    return re.findall(r'src="([^"]+)"', fields.get("Image", "")) + re.findall(
        r"\[sound:([^\]]+)\]", fields.get("Audio", "")
    )


#: What the user can correct (an override's field) → the changes it rules out.
USER_FIELDS = {
    "display": ("shown", "gender"),
    "gender": ("gender", "shown"),
    "plural": ("plural",),
    "english_plural": ("english_plural",),
    "ipa": ("ipa",),
    "senses": ("meaning", "hint", "note", "auxiliary"),
    "fact": ("fact",),
}


def user_fields(conn, lexeme_id: str) -> list[str]:
    """The changes the audit may not make to this word: you corrected them yourself."""
    own = {
        r[0]
        for r in conn.execute(
            "SELECT field FROM overrides WHERE lexeme_id=? AND author != ?", (lexeme_id, AUTHOR)
        )
    }
    return sorted({change for f in own for change in USER_FIELDS.get(f, ())})


def word_context(conn, lexeme_id: str) -> dict:
    lx = conn.execute("SELECT * FROM lexemes WHERE id=?", (lexeme_id,)).fetchone()
    if not lx:
        return {}
    sense = conn.execute(
        "SELECT * FROM senses WHERE lexeme_id=? AND active=1 ORDER BY idx LIMIT 1", (lexeme_id,)
    ).fetchone()
    # As its card shows it: the plural for le posate, whose IPA is the plural's too.
    card = conn.execute(
        "SELECT fields_json FROM v4_notes WHERE lexeme_id=? AND card_type IN ('vocab','phrase') LIMIT 1",
        (lexeme_id,),
    ).fetchone()
    fact = (
        overrides.own_facts(conn).get(lexeme_id)
        or conn.execute(
            "SELECT fact, checked, checked_text FROM word_facts WHERE word=? AND has_fact=1",
            (fact_key(lx["lemma"]),),
        ).fetchone()
    )
    fact_text = None
    if fact and fact["checked"] != "drop":
        fact_text = (
            fact["checked_text"] if fact["checked"] == "fix" and fact["checked_text"] else fact["fact"]
        )
    word = {
        "lemma": lx["lemma"],
        "pos": lx["pos"],
        "shown": quality.text(json.loads(card[0])["Italian"]) if card else lx["display"],
        "gender": lx["gender"],
        "plural": lx["plural"],
        "english_plural": lx["english_plural"],
        "ipa": lx["ipa"],
        "meaning": sense["prompt"] if sense else None,
        "hint": sense["hint"] if sense else None,
        "note": sense["note"] if sense else None,
        "auxiliary": json.loads(sense["features"] or "{}").get("auxiliary") if sense else None,
        "fact": fact_text,
        "set_by_user": user_fields(conn, lexeme_id),
    }
    return {k: v for k, v in word.items() if v}


def load_groups(conn, *, decks: list[str] | None = None) -> list[Group]:
    """The cards no review covers yet (by content), grouped by word, in study order."""
    done = {
        r[0]
        for r in conn.execute("SELECT card_hash FROM audit_reviews WHERE rules=?", (AUDIT_RULES_VERSION,))
    }
    sql = "SELECT key, lexeme_id, card_type, deck, fields_json, sort_order FROM v4_notes WHERE ready=1 AND lexeme_id IS NOT NULL"
    params: list = []
    if decks:
        sql += f" AND deck IN ({','.join('?' * len(decks))})"
        params = list(decks)
    cards: dict[str, Card] = {}
    for r in conn.execute(sql, params):
        fields = json.loads(r["fields_json"])
        h = quality.note_hash(fields)
        if h in done:
            continue
        if h in cards:
            cards[h].keys.append(r["key"])
            cards[h].sort = min(cards[h].sort, r["sort_order"] or 0)
            continue
        parts = r["key"].split(":")
        # A noun phrase is named the same way: its kind (prep-su) and number.
        named = r["card_type"] in NAMED_CARDS and len(parts) > 3
        tense, person = (parts[2].lower(), parts[3]) if named else ("", "")
        cards[h] = Card(
            hash=h,
            keys=[r["key"]],
            lexeme_id=r["lexeme_id"],
            card_type=r["card_type"],
            tense=tense,
            person=person,
            text=card_text(fields),
            media=media_files(fields),
            sort=r["sort_order"] or 0,
            deck=r["deck"],
        )
    groups: dict[str, Group] = {}
    for card in cards.values():
        if card.lexeme_id not in groups:
            groups[card.lexeme_id] = Group(card.lexeme_id, word_context(conn, card.lexeme_id))
        groups[card.lexeme_id].cards.append(card)
    for g in groups.values():
        g.cards.sort(key=lambda c: (c.sort, c.card_type, c.tense, c.person))
    return sorted(groups.values(), key=lambda g: (g.sort, g.lexeme_id))


def units(groups: list[Group], per_call: int) -> list[list[Group]]:
    """Reviewer calls: a verb's conjugation alone, other words packed to ``per_call`` cards."""
    out: list[list[Group]] = []
    batch: list[Group] = []
    size = 0
    for g in groups:
        if any(c.card_type == "form" for c in g.cards) or len(g.cards) >= per_call:
            out.append([g])
            continue
        if batch and size + len(g.cards) > per_call:
            out.append(batch)
            batch, size = [], 0
        batch.append(g)
        size += len(g.cards)
    if batch:
        out.append(batch)
    return out


# ── Levels ─────────────────────────────────────────────────────────────────


class Unit:
    """One reviewer call's cards, with the short ids Claude sees (w1, c1 …)."""

    def __init__(self, groups: list[Group]):
        self.groups = groups
        self.words = {f"w{i}": g for i, g in enumerate(groups, 1)}
        self.word_of = {g.lexeme_id: wid for wid, g in self.words.items()}
        self.cards: dict[str, Card] = {}
        for g in groups:
            for c in g.cards:
                self.cards[f"c{len(self.cards) + 1}"] = c

    def payload(self) -> dict:
        return {
            "words": [{"id": wid, **g.word} for wid, g in self.words.items()],
            "cards": [
                {
                    "id": cid,
                    "word": self.word_of[c.lexeme_id],
                    "type": CARD_TYPES.get(c.card_type, c.card_type),
                    **({"tense": c.tense, "subject": c.person} if c.card_type in NAMED_CARDS else {}),
                    **c.text,
                }
                for cid, c in self.cards.items()
            ],
        }

    def describe(self) -> str:
        return ", ".join(g.word.get("shown") or g.word.get("lemma") or g.lexeme_id for g in self.groups)


def script_problems(unit: Unit) -> list[Problem]:
    """Level 0: what a script can see. Missing media is reported, not sent to the fixer."""
    found = []
    for cid, c in unit.cards.items():
        for name in ("italian", "english"):
            if not c.text.get(name):
                found.append(Problem(cid, name, f"The {name} side is empty.", 5, "script"))
        for name in ("italian", "english", "hint", "note"):
            value = c.text.get(name, "")
            if re.search(r"[<>{}]|&[a-z]+;|\\[nt]", value):
                found.append(Problem(cid, name, f"Stray markup in the {name}: {value!r}.", 2, "script"))
            if re.search(r"\b(\w+) \1\b", value, re.I):
                found.append(Problem(cid, name, f"A word is repeated in the {name}: {value!r}.", 2, "script"))
    return found


def missing_media(unit: Unit) -> dict[str, list[str]]:
    out = {}
    for cid, c in unit.cards.items():
        gone = [name for name in c.media if not locate(name)]
        if gone:
            out[cid] = gone
    return out


def _exactly_once(given: list, expected: set, what: str) -> None:
    if len(given) != len(set(given)) or set(given) != expected:
        raise ValueError(f"The answer must cover every {what} exactly once")


def _check_verdicts(unit: Unit):
    def check(result):
        _exactly_once([c["id"] for c in result["cards"]], set(unit.cards), "card id")

    return check


def _refusal(unit: Unit, change: dict) -> str | None:
    """Why a change can't be made (told to the fixer), or None."""
    group = unit.words.get(change["word"])
    if group is None:
        return f"there is no word {change['word']!r}"
    kind, value = change["change"], change["value"]
    if kind in group.word.get("set_by_user", ()):
        return "the user chose this themself, so it stays"
    if kind in ("form_english", "drop_form"):
        forms = [(c.tense, c.person) for c in group.cards if c.card_type in NAMED_CARDS]
        if (change["tense"], change["subject"]) not in forms:
            return "no verb-form or noun-phrase card here has that tense and subject; copy both from the card"
    if kind == "auxiliary" and value not in ("avere", "essere"):
        return "auxiliary must be avere or essere"
    if kind == "drop_example" and not any(c.text.get("example") for c in group.cards):
        return "no card of this word shows an example"
    if kind == "gender" and value not in GENDERS:
        return f"gender must be one of {', '.join(sorted(GENDERS))}"
    if kind in ("shown", "meaning", "form_english", "drop_form") and not value:
        return "the value is empty"
    return None


def usable_changes(unit: Unit, given: list[dict]) -> tuple[list[dict], list[str]]:
    """The changes that can be made, and why the others can't."""
    usable, refused = [], []
    for ch in given:
        ch = {
            **ch,
            "value": ch["value"].strip(),
            # 'Condizionale Presente' (as the card's label reads) → condizionale_presente
            "tense": "_".join(ch["tense"].lower().split()),
            "subject": ch["subject"].strip(),
        }
        why = _refusal(unit, ch)
        if why:
            place = " ".join(x for x in (ch["change"], ch["tense"], ch["subject"]) if x)
            refused.append(f"{ch['word']} {place} = {ch['value']!r} was not made: {why}")
        else:
            usable.append(ch)
    return with_articles(unit, usable), refused


def after_changes(unit: Unit, changes: list[dict]) -> dict:
    """The affected words and cards as they will read once the changes are made."""
    words = {wid: dict(g.word) for wid, g in unit.words.items()}
    cards = {cid: dict(c.text) for cid, c in unit.cards.items()}
    touched_words, touched_cards = set(), set()
    for ch in changes:
        wid, kind, value = ch["word"], ch["change"], ch["value"].strip()
        touched_words.add(wid)
        if kind not in ("form_english", "drop_form", "drop_example"):
            words[wid][kind] = value
        for cid, c in unit.cards.items():
            if unit.word_of[c.lexeme_id] != wid:
                continue
            own = c.card_type in ("vocab", "phrase")
            target = {
                "shown": "italian",
                "meaning": "english",
                "hint": "hint",
                "note": "note",
                "fact": "fact",
                "ipa": "ipa",
            }
            if own and kind == "drop_example":
                cards[cid].pop("example", None)
                touched_cards.add(cid)
            elif own and kind in target:
                cards[cid][target[kind]] = value
                touched_cards.add(cid)
            elif c.card_type in NAMED_CARDS and (c.tense, c.person) == (ch["tense"], ch["subject"]):
                if kind == "form_english":
                    cards[cid]["english"] = value
                elif kind == "drop_form":
                    cards[cid] = {"removed": value}
                touched_cards.add(cid)
    return {
        "words": [{"id": w, **{k: v for k, v in words[w].items() if v}} for w in sorted(touched_words)],
        "cards": [{"id": c, **cards[c]} for c in sorted(touched_cards, key=lambda x: int(x[1:]))],
    }


def _check_answer(changes: int, problems: set[int]):
    """The checker must judge every change and every decision exactly once."""

    def check(answer):
        _exactly_once([c["index"] for c in answer["changes"]], set(range(changes)), "change index")
        _exactly_once([d["problem"] for d in answer["decisions"]], problems, "problem index")

    return check


def review_unit(ai: AI, unit: Unit) -> UnitResult:
    """Levels 1–3 for one unit; runs in a worker thread and writes nothing."""
    result = UnitResult(problems=script_problems(unit))
    payload = unit.payload()
    for spec in (AUDIT_MEANING, AUDIT_ITALIAN):
        answer = ai.run(spec.task(payload), validate_result=_check_verdicts(unit))
        for c in answer["cards"]:
            for p in c["problems"]:
                result.problems.append(
                    Problem(c["id"], p["field"], p["issue"].strip(), p["severity"], REVIEWERS[spec.name])
                )
    if not result.problems:
        return result
    problems = [
        {"index": i, "card": p.card, "field": p.field, "issue": p.issue, "severity": p.severity, "by": p.by}
        for i, p in enumerate(result.problems)
    ]
    indices = set(range(len(problems)))
    previous: dict = {}
    feedback: list[str] = []
    for round_no in range(1, settings.audit.max_rounds + 1):
        result.rounds = round_no

        def check_fix(answer):
            _exactly_once([d["problem"] for d in answer["decisions"]], indices, "problem index")

        fix = ai.run(
            AUDIT_FIX.task({**payload, "problems": problems, "previous": previous, "feedback": feedback}),
            validate_result=check_fix,
        )
        changes, refused = usable_changes(unit, fix["changes"])
        if refused and round_no < settings.audit.max_rounds:
            # Nothing for the checker to judge yet: the fixer tries again first.
            previous, feedback = {"decisions": fix["decisions"], "changes": fix["changes"]}, refused
            continue
        decisions = {d["problem"]: d for d in fix["decisions"]}

        check_check = _check_answer(len(changes), indices)

        verdict = ai.run(
            AUDIT_CHECK.task(
                {
                    **payload,
                    "problems": problems,
                    "decisions": fix["decisions"],
                    "changes": [{"index": i, **ch} for i, ch in enumerate(changes)],
                    "after": after_changes(unit, changes),
                }
            ),
            validate_result=check_check,
        )
        ok_changes = {v["index"] for v in verdict["changes"] if v["ok"]}
        for d in verdict["decisions"]:
            decisions[d["problem"]] = {**decisions[d["problem"]], "ok": d["ok"], "check": d["reason"]}
        result.decisions = decisions
        result.changes = [ch for i, ch in enumerate(changes) if i in ok_changes]
        result.approved = len(ok_changes) == len(changes) and all(d["ok"] for d in verdict["decisions"])
        if result.approved:
            break
        previous = {"decisions": fix["decisions"], "changes": changes}
        feedback = [f"change {v['index']}: {v['reason']}" for v in verdict["changes"] if not v["ok"]] + [
            f"problem {d['problem']}: {d['reason']}" for d in verdict["decisions"] if not d["ok"]
        ]
    return result


# ── Level 4: apply ─────────────────────────────────────────────────────────


def with_articles(unit: Unit, changes: list[dict]) -> list[dict]:
    """A noun's new gender changes its article too: add the matching "shown"
    change unless the fixer wrote one."""
    shown = {ch["word"] for ch in changes if ch["change"] == "shown"}
    extra = []
    for ch in changes:
        word = unit.words[ch["word"]].word
        if ch["change"] == "gender" and ch["word"] not in shown and word.get("pos") == "noun":
            display = noun_display(word.get("lemma", ""), ch["value"])
            if display and display != word.get("shown"):
                extra.append(
                    {"word": ch["word"], "change": "shown", "tense": "", "subject": "", "value": display}
                )
    return changes + extra


def apply_changes(conn, unit: Unit, changes: list[dict], reason: str) -> set[str]:
    """Store approved changes as overrides; returns the words changed."""
    author = AUTHOR
    senses: dict[str, list[dict]] = {}
    forms: dict[str, dict] = {}
    drops: dict[str, dict] = {}
    changed: set[str] = set()
    for ch in changes:
        lid = unit.words[ch["word"]].lexeme_id
        kind, value = ch["change"], ch["value"]
        why = f"{reason}: {kind}"
        if kind == "shown":
            overrides.set_override(conn, lid, "display", value, author=author, reason=why)
        elif kind in ("gender", "plural", "english_plural", "ipa"):
            overrides.set_override(conn, lid, kind, value or None, author=author, reason=why)
        elif kind in SENSE_CHANGES or kind == "auxiliary":
            if lid not in senses:
                rows = conn.execute(
                    "SELECT * FROM senses WHERE lexeme_id=? AND active=1 ORDER BY idx", (lid,)
                ).fetchall()
                if not rows:
                    continue
                senses[lid] = [
                    {
                        "idx": r["idx"],
                        "prompt": r["prompt"],
                        "hint": r["hint"],
                        "register": r["register"],
                        "note": r["note"],
                        "also": r["also"],
                        "source_id": r["source_id"],
                        "features": json.loads(r["features"] or "{}"),
                        "same_meaning": True,
                    }
                    for r in rows
                ]
            if kind == "auxiliary":
                senses[lid][0]["features"]["auxiliary"] = value
            else:
                senses[lid][0][SENSE_CHANGES[kind]] = value or None
        elif kind == "drop_example":
            line = film_examples(conn).get(lid, {}).get("example")
            if not line:
                continue
            row = conn.execute(
                "SELECT value_json FROM overrides WHERE lexeme_id=? AND field='dropped_examples'", (lid,)
            ).fetchone()
            lines = [*(json.loads(row[0]) if row else []), line]
            overrides.set_override(conn, lid, "dropped_examples", lines, author=author, reason=why)
        elif kind == "fact":
            lemma = conn.execute("SELECT lemma FROM lexemes WHERE id=?", (lid,)).fetchone()[0]
            old = conn.execute("SELECT kind FROM word_facts WHERE word=?", (fact_key(lemma),)).fetchone()
            overrides.set_override(
                conn,
                lid,
                "fact",
                {"kind": (old[0] if old else None) or "usage", "text": value},
                author=author,
                reason=why,
            )
        elif kind == "form_english":
            if lid not in forms:
                row = conn.execute(
                    "SELECT value_json FROM overrides WHERE lexeme_id=? AND field='form_prompts'", (lid,)
                ).fetchone()
                forms[lid] = json.loads(row[0]) if row else {}
            forms[lid][f"{ch['tense']}|{ch['subject']}"] = value
        elif kind == "drop_form":
            if lid not in drops:
                row = conn.execute(
                    "SELECT value_json FROM overrides WHERE lexeme_id=? AND field='form_drops'", (lid,)
                ).fetchone()
                drops[lid] = json.loads(row[0]) if row else {}
            drops[lid][f"{ch['tense']}|{ch['subject']}"] = f"audit: {value}"
        changed.add(lid)
    for lid, value in senses.items():
        overrides.set_override(conn, lid, "senses", value, author=author, reason=f"{reason}: meaning")
    for lid, value in forms.items():
        overrides.set_override(
            conn, lid, "form_prompts", value, author=author, reason=f"{reason}: verb forms"
        )
    for lid, value in drops.items():
        overrides.set_override(conn, lid, "form_drops", value, author=author, reason=f"{reason}: verb forms")
    for lid in changed:
        overrides.apply(conn, lid)
    return changed


def card_outcomes(unit: Unit, result: UnitResult) -> dict[str, tuple[str, list[dict]]]:
    """card id → (outcome, its problems with their decisions)."""
    by_card: dict[str, list[dict]] = defaultdict(list)
    for i, p in enumerate(result.problems):
        d = result.decisions.get(i, {})
        by_card[p.card].append(
            {
                "field": p.field,
                "issue": p.issue,
                "severity": p.severity,
                "by": p.by,
                "decision": d.get("verdict", "undecided"),
                "reason": d.get("reason", ""),
                "checker": "ok" if d.get("ok") else d.get("check", ""),
            }
        )
    out = {}
    for cid in unit.cards:
        found = by_card.get(cid, [])
        if not found:
            out[cid] = ("passed", [])
        elif any(f["decision"] in ("cannot_fix", "undecided") or f["checker"] != "ok" for f in found):
            out[cid] = ("unresolved", found)
        elif any(f["decision"] == "fix" for f in found):
            out[cid] = ("fixed", found)
        else:
            out[cid] = ("dismissed", found)
    return out


_VERDICT = {"passed": "pass", "dismissed": "pass", "fixed": "warn", "unresolved": "fail"}


def record(conn, unit: Unit, result: UnitResult, outcomes: dict, model: str) -> None:
    """Remember each card's review (by content) and feed the audit coverage report."""
    applied = json.dumps(result.changes, ensure_ascii=False) if result.changes else None
    for cid, (outcome, found) in outcomes.items():
        c = unit.cards[cid]
        conn.execute(
            "INSERT OR REPLACE INTO audit_reviews(card_hash,rules,lexeme_id,outcome,problems,changes,rounds) VALUES(?,?,?,?,?,?,?)",
            (
                c.hash,
                AUDIT_RULES_VERSION,
                c.lexeme_id,
                outcome,
                json.dumps(found, ensure_ascii=False) if found else None,
                applied if outcome == "fixed" else None,
                result.rounds,
            ),
        )
        issues = "; ".join(f"{f['field']}: {f['issue']}" for f in found if outcome != "dismissed")
        suggestion = "; ".join(f["checker"] for f in found if f["checker"] not in ("ok", ""))
        for key in c.keys:
            conn.execute(
                "INSERT OR REPLACE INTO audits (natural_key, direction, card_hash, verdict, severity, categories, issues, suggestion, model) VALUES (?, 'note', ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    c.hash,
                    _VERDICT[outcome],
                    max((f["severity"] for f in found), default=0) if outcome != "dismissed" else 0,
                    ", ".join(sorted({f["field"] for f in found})),
                    issues,
                    suggestion,
                    model,
                ),
            )


def fixes_so_far(conn, lexeme_id: str) -> int:
    """How many times the audit has changed this word (each time is one set of changes)."""
    return conn.execute(
        "SELECT count(DISTINCT changes) FROM audit_reviews WHERE lexeme_id=? AND rules=? AND outcome='fixed'",
        (lexeme_id, AUDIT_RULES_VERSION),
    ).fetchone()[0]


# ── A pass over the cards ──────────────────────────────────────────────────


@dataclass
class PassReport:
    units: int = 0
    cards: int = 0
    outcomes: dict = field(default_factory=lambda: defaultdict(int))
    changed: set = field(default_factory=set)
    errors: int = 0
    stopped: str | None = None
    rows: list = field(default_factory=list)
    media: dict = field(default_factory=dict)


def run_pass(conn, ai: AI, todo: list[list[Group]], *, workers: int, label: str) -> PassReport:
    rep = PassReport(units=len(todo))
    model = AUDIT_MEANING.task({}).model
    work = [Unit(groups) for groups in todo]
    for unit, res in run_pool(
        work,
        lambda u: review_unit(ai, u),
        workers=workers,
        label=label,
        describe=Unit.describe,
        progress_every=10,
    ):
        if isinstance(res, LimitReached):
            rep.stopped = str(res)
            continue
        if isinstance(res, Exception):
            rep.errors += 1
            continue
        with ai.lock:
            outcomes = card_outcomes(unit, res)
            stuck = {
                lid
                for lid in {unit.words[ch["word"]].lexeme_id for ch in res.changes}
                if fixes_so_far(conn, lid) >= settings.audit.max_rounds
            }
            changes = [ch for ch in res.changes if unit.words[ch["word"]].lexeme_id not in stuck]
            if stuck:  # fixed and re-flagged too often: leave it as a doubt
                for cid, (outcome, found) in outcomes.items():
                    if outcome == "fixed" and unit.cards[cid].lexeme_id in stuck:
                        outcomes[cid] = ("unresolved", found)
            res.changes = changes
            rep.changed |= apply_changes(conn, unit, changes, "audit")
            record(conn, unit, res, outcomes, model)
            conn.commit()
        for cid, (outcome, found) in outcomes.items():
            c = unit.cards[cid]
            rep.cards += 1
            rep.outcomes[outcome] += 1
            if found:
                rep.rows.append(
                    (
                        c,
                        outcome,
                        found,
                        [ch for ch in res.changes if unit.words[ch["word"]].lexeme_id == c.lexeme_id],
                    )
                )
        rep.media.update({unit.cards[cid].keys[0]: names for cid, names in missing_media(unit).items()})
        report.detail(
            f"  {unit.describe()}: "
            + ", ".join(
                f"{sum(1 for o, _ in outcomes.values() if o == k)} {k}"
                for k in ("passed", "dismissed", "fixed", "unresolved")
                if any(o == k for o, _ in outcomes.values())
            )
        )
    return rep


__all__ = [
    "AUDIT_CHANGES",
    "AUDIT_FIELDS",
    "Card",
    "Group",
    "Unit",
    "UnitResult",
    "after_changes",
    "apply_changes",
    "card_outcomes",
    "load_groups",
    "record",
    "review_unit",
    "run_pass",
    "script_problems",
    "units",
]
