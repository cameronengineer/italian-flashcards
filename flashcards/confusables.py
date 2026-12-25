"""Warning boxes on word cards for Italian that is easy to mix up.

Red, "same word, different meaning": another card shows the same Italian
(ignoring the article) with a different meaning, or another word has a form
spelt the same way: *piano* = slowly / *il piano* = plan, *solo* = only /
alone, *la porta* = door / *porta* (portare, to carry).

Orange, "don't confuse with": another word differs only by an accent
(*il papa* / *il papà*), a doubled consonant (*la pena* / *la penna*,
*il sonno* / *sono*) or, between two nouns, the final vowel (*la porta* /
*il porto*). Forms of other words count (*sono* is essere).

Words that mean the same thing (*il tavolo* / *la tavola* = table, *mio* the
determiner and *mio* the adjective) or are a male / female pair
(*il ragazzo* / *la ragazza*) get no box, and neither does a word that is
simply a verb's own noun or participle (*il ricordo* / *ricordo*, *ferito*).
Boxes go on the answer side only, so they never give the answer away.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

#: At most this many other words in one box (in alphabetical order).
MAX_SHOWN = 4

#: Parts of speech that never get or cause a box.
SKIPPED_POS = {"article", "letter", "name"}


@dataclass(frozen=True)
class Word:
    """A word card as shown: its Italian and English (plain text)."""

    id: str
    italian: str
    english: str
    pos: str
    etymology: str = ""


@dataclass(frozen=True)
class Form:
    """An inflected form of a word that has a card (*sono* of essere).

    ``kind`` is "plural" or "adjective" (a noun's plural, an adjective's
    forms), "present" or "participle" (a verb's)."""

    form: str
    owner: str  # Word.id
    kind: str = "present"

    @property
    def of_verb(self) -> bool:
        return self.kind in ("present", "participle")


_ARTICLES = r"(?:il|lo|la|i|gli|le|un|uno|una)"
_ARTICLE = re.compile(rf"^(?:{_ARTICLES}(?:/{_ARTICLES})?\s+|l['’]\s*|un['’]\s*)", re.I)
_SINGLE = re.compile(r"[a-zàáèéìíòóù]+")
_VOWELS = "aeio"
_STOP = {"a", "an", "the", "to", "of", "one", "ones", "s", "or", "and", "something", "someone"}
_GENDER_PAIRS = {
    frozenset(p)
    for p in (
        ("boy", "girl"),
        ("son", "daughter"),
        ("father", "mother"),
        ("dad", "mum"),
        ("dad", "mom"),
        ("brother", "sister"),
        ("uncle", "aunt"),
        ("grandfather", "grandmother"),
        ("grandpa", "grandma"),
        ("grandson", "granddaughter"),
        ("husband", "wife"),
        ("man", "woman"),
        ("king", "queen"),
        ("prince", "princess"),
        ("nephew", "niece"),
        ("gentleman", "lady"),
        ("sir", "madam"),
        ("mr", "mrs"),
        ("waiter", "waitress"),
        ("actor", "actress"),
        ("boyfriend", "girlfriend"),
        ("godfather", "godmother"),
        ("groom", "bride"),
        ("bridegroom", "bride"),
        ("monk", "nun"),
        ("male", "female"),
    )
}


def bare(italian: str) -> str:
    """The word itself: first variant, lower case, no article (*il piano* → piano)."""
    first = italian.split(" / ")[0].strip().lower()
    return _ARTICLE.sub("", first).strip(" !?¡¿.…")


def _unaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _undouble(s: str) -> str:
    return re.sub(r"([bcdfghlmnpqrstvz])\1", r"\1", s)


def lookalike_key(word: str) -> str:
    """Equal for words that differ only by accents or doubled consonants."""
    return _undouble(_unaccent(word))


def _tokens(english: str) -> set[str]:
    text = re.sub(r"\([^)]*\)", " ", english.lower())
    out = set()
    for t in re.findall(r"[a-z0-9]+", text):
        if t in _STOP:
            continue
        out.add(t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t)
    return out


_SAME_THING = {"1,000,000": "million", "1,000,000,000": "billion", "et cetera": "etcetera"}


def _spelled(english: str) -> str:
    """1,000,000 → million, so a numeral and its noun compare as one word."""
    return _SAME_THING.get(english.strip(), english).lower().replace("et cetera", "etcetera")


def same_meaning(a: str, b: str) -> bool:
    """Do two English glosses share a meaning (a content word in common)?"""
    a, b = _spelled(a), _spelled(b)
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return a.strip().lower() == b.strip().lower()
    return bool(ta & tb)


def gender_pair(a: str, b: str) -> bool:
    """Is one gloss the male / female counterpart of the other (boy / girl)?"""
    ta, tb = _tokens(a), _tokens(b)
    return any(frozenset((x, y)) in _GENDER_PAIRS for x in ta for y in tb)


def _mentions(text: str, word: str) -> bool:
    return len(word) >= 3 and bool(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text or "", re.I))


def _shared_stem(a: str, b: str) -> bool:
    """English glosses built on the same word (arrival / to arrive, robbery / to rob)."""
    for x in _tokens(a):
        for y in _tokens(b):
            short, long_ = sorted((x, y), key=len)
            n = 0
            while n < len(short) and short[n] == long_[n]:
                n += 1
            if n >= 4 or (n == len(short) >= 3):
                return True
    return False


def related(word: Word, verb: Word) -> bool:
    """Is a word made from a verb, or the verb from it (il ricordo ← ricordare,
    viaggiare ← il viaggio)? Their etymologies or English say so."""
    return (
        _mentions(word.etymology, bare(verb.italian))
        or _mentions(verb.etymology, bare(word.italian))
        or _shared_stem(word.english, verb.english)
    )


def _final_vowel_pair(a: str, b: str) -> bool:
    return (
        len(a) >= 4
        and len(b) >= 4
        and a[:-1] == b[:-1]
        and a[-1] != b[-1]
        and a[-1] in _VOWELS
        and b[-1] in _VOWELS
    )


def _first_meaning(english: str) -> str:
    return re.split(r"[,;](?![^()]*\))", english)[0].strip()  # not inside (over, round)


def find(words: list[Word], forms: list[Form] = ()) -> dict[str, dict[str, list[tuple[str, str]]]]:
    """word id → {"same": [...], "lookalike": [...]}: the other words to show in
    each box as plain (Italian, English) pairs, sorted, at most ``MAX_SHOWN``
    per box. Only words that get a box are included."""
    words = [w for w in words if w.pos not in SKIPPED_POS and w.english.strip()]
    by_id = {w.id: w for w in words}
    by_bare: dict[str, list[Word]] = defaultdict(list)
    by_key: dict[str, list[Word]] = defaultdict(list)
    by_stem: dict[str, list[Word]] = defaultdict(list)
    for w in words:
        b = bare(w.italian)
        if not b:
            continue
        by_bare[b].append(w)
        if _SINGLE.fullmatch(b):
            by_key[lookalike_key(b)].append(w)
            if w.pos == "noun" and len(b) >= 4:
                by_stem[b[:-1]].append(w)

    found: dict[str, dict[str, set[tuple[str, str]]]] = defaultdict(
        lambda: {"same": set(), "lookalike": set()}
    )

    def flag(w: Word, box: str, italian: str, english: str, other_meaning: str) -> None:
        if same_meaning(w.english, other_meaning):
            return
        found[w.id][box].add((italian, english))

    for w in words:
        b = bare(w.italian)
        if not b:
            continue
        for o in by_bare.get(b, []):
            # lo zero and zero (0) are one word
            if o.id != w.id and "num" not in (w.pos, o.pos):
                flag(w, "same", o.italian, o.english, o.english)
        if not _SINGLE.fullmatch(b):
            continue
        for o in by_key.get(lookalike_key(b), []):
            if o.id != w.id and bare(o.italian) != b:
                flag(w, "lookalike", o.italian, o.english, o.english)
        if w.pos == "noun" and len(b) >= 4:
            for o in by_stem.get(b[:-1], []):
                ob = bare(o.italian)
                if o.id != w.id and _final_vowel_pair(b, ob) and not gender_pair(w.english, o.english):
                    flag(w, "lookalike", o.italian, o.english, o.english)

    for f in forms:
        owner = by_id.get(f.owner)
        form = f.form.strip().lower()
        if not owner or not form or not _SINGLE.fullmatch(form) or form == bare(owner.italian):
            continue
        if form in by_bare:  # a word with its own card is compared as a word
            for w in by_bare[form]:
                # ferito (injured) is just ferire's participle used as an adjective;
                # il viaggio and viaggio (I travel) are one family, not a trap.
                if f.of_verb and ((f.kind == "participle" and w.pos == "adj") or related(w, owner)):
                    continue
                if w.id != owner.id:
                    flag(
                        w,
                        "same",
                        form,
                        f"form of {bare(owner.italian)} ({_first_meaning(owner.english)})",
                        owner.english,
                    )
            continue
        for w in by_key.get(lookalike_key(form), []):
            if w.id != owner.id and bare(w.italian) != form:
                flag(
                    w,
                    "lookalike",
                    form,
                    f"form of {bare(owner.italian)} ({_first_meaning(owner.english)})",
                    owner.english,
                )

    out = {}
    for wid, boxes in found.items():
        shown = {k: _distinct(sorted(v))[:MAX_SHOWN] for k, v in boxes.items() if v}
        if shown:
            out[wid] = shown
    return out


def _distinct(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """One line per word and meaning (sennò is in two lists, worded differently)."""
    out: list[tuple[str, str]] = []
    for italian, english in pairs:
        if not any(italian == it and _tokens(en) <= _tokens(english) for it, en in out):
            out.append((italian, english))
    return out


_TITLES = {"same": "⚠ Same word, different meaning", "lookalike": "⚠ Don't confuse with"}


def box_html(boxes: dict[str, list[tuple[str, str]]]) -> str:
    """The Caution field: a red box, then an orange one, each listing the other words."""
    parts = []
    for kind in ("same", "lookalike"):
        lines = boxes.get(kind)
        if not lines:
            continue
        body = "<br>".join(f"<b>{html.escape(it)}</b> = {html.escape(en)}" for it, en in lines)
        parts.append(
            f'<div class="caution {kind}"><span class="caution-title">{_TITLES[kind]}</span>{body}</div>'
        )
    return "".join(parts)
