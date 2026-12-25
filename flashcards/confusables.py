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

``tell_apart`` is the other direction: one English prompt that several cards
answer with different Italian (*I know* = so / conosco).
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from .italian import jaro, plain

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
    forms), "present" or "participle" (a verb's). ``english`` is what this form
    means where the word's own English would be wrong: *signore* is ladies, not
    madam."""

    form: str
    owner: str  # Word.id
    kind: str = "present"
    english: str = ""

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
        named = f"form of {bare(owner.italian)} ({_first_meaning(f.english or owner.english)})"
        if form in by_bare:  # a word with its own card is compared as a word
            for w in by_bare[form]:
                # ferito (injured) is just ferire's participle used as an adjective;
                # il viaggio and viaggio (I travel) are one family, not a trap.
                if f.of_verb and ((f.kind == "participle" and w.pos == "adj") or related(w, owner)):
                    continue
                if w.id != owner.id:
                    flag(w, "same", form, named, owner.english)
            continue
        for w in by_key.get(lookalike_key(form), []):
            if w.id != owner.id and bare(w.italian) != form:
                flag(w, "lookalike", form, named, owner.english)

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


# ── One English prompt, several Italian answers ────────────────────────────

_PARTICLES = "to|for|of|at|in|on|with|about|from|by"
_OPTIONAL_PARTICLE = re.compile(rf"\(({_PARTICLES})\)")
_FINAL_FOR = re.compile(r" for$")


def front(english: str, hint: str, labels: str) -> tuple:
    """What a learner reads on an English → Italian front, equal for fronts that
    ask the same thing: "I knew / I used to know" and "I used to know / I knew",
    "I will wait (for)", "I will wait for" and "I will wait"."""
    english = _OPTIONAL_PARTICLE.sub(r"\1", " ".join(english.lower().split()))
    renderings = (_FINAL_FOR.sub("", e.strip(" !?.")) for e in english.split(" / "))
    return frozenset(renderings), hint.lower(), labels


def same_question(fronts: dict[tuple, list[tuple[str, str]]]) -> dict[tuple, set[tuple]]:
    """Front → the other fronts that ask the same thing for some of its words.

    ``fronts`` holds the (word id, Italian) of the cards with each ``front``. Fronts
    that share one rendering ("I notice / I am noticing" and "I notice / I realize")
    count only for two words that also share a whole front somewhere (accorgersi and
    notare in another tense): then both words fit the meaning, not just this English."""
    rivals = {
        frozenset((a, b))
        for cards in fronts.values()
        for a, a_italian in cards
        for b, b_italian in cards
        if a != b and a_italian != b_italian
    }
    sharing = defaultdict(set)
    for front_, _cards in fronts.items():
        for rendering in front_[0]:
            sharing[rendering, *front_[1:]].add(front_)
    out = defaultdict(set)
    for front_, cards in fronts.items():
        for rendering in front_[0]:
            for other in sharing[rendering, *front_[1:]] - {front_}:
                if any(frozenset((a, b)) in rivals for a, _ in cards for b, _ in fronts[other]):
                    out[front_].add(other)
    return out


@dataclass(frozen=True)
class Answer:
    """One of the cards with the same front, and what is stored about its word."""

    id: str  # the word's id
    italian: str  # this card's answer (conosco)
    lemma: str  # the word (conoscere)
    prompt: str  # the word card's English
    hints: tuple[str, ...] = ()  # short cues for the word, best first
    also: str = ""  # other words its card accepts ("la macchina, la vettura")

    def accepts(self, other: Answer) -> bool:
        return bare(other.lemma) in {bare(word) for word in re.split(r"[,;/]", self.also) if word.strip()}


def bracketed(prompt: str) -> str:
    """The part of a prompt that says which meaning: "a fact" in "to know (a fact)",
    but nothing in "to wait (for)"."""
    inside = re.search(r"\(([^)]+)\)", _OPTIONAL_PARTICLE.sub("", prompt))
    return inside[1].strip() if inside else ""


def _resembles(english: str, lemma: str) -> bool:
    """Does an English text hold a word that looks like the Italian (sign /
    significare, zone / zona)? Stricter than ``italian.gives_away``: a missing
    hint can be written, an answer shown on the front can't be unseen."""
    for word in re.findall(r"[a-z]{4,}", plain(english)):
        for it in re.findall(r"[a-z]{4,}", plain(lemma)):
            same = 0
            while same < min(len(word), len(it)) and word[same] == it[same]:
                same += 1
            if (same >= 3 and same * 2 > min(len(word), len(it))) or jaro(word, it) >= 0.85:
                return True
    return False


def _without_answer(hint: str, lemma: str) -> str:
    """The hint without the parts that look like the answer ("of words, signs" →
    "of words" for significare)."""
    if not _resembles(hint, lemma):
        return hint
    return ", ".join(p.strip() for p in re.split(r"[,;]", hint) if not _resembles(p, lemma))


def tell_apart(answers: list[Answer]) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """For cards with the same front: word id → the hint its card needs, word id →
    the other cards' Italian it also accepts, and the ids left without a hint.

    Two words that accept each other (*l'auto* / *la macchina*) need no hint:
    both are right. Any other word needs one that says something the other
    cards don't: *restare* "remain" says nothing next to *stare* "remain"."""
    hints, also, left = {}, {}, []
    for a in answers:
        others = [o for o in answers if o.id != a.id and o.italian != a.italian]
        accepted = [o for o in others if a.accepts(o)]
        if accepted:
            also[a.id] = sorted({o.italian for o in accepted})
        rivals = [o for o in others if not (a.accepts(o) and o.accepts(a))]
        if not rivals:
            continue
        said = set().union(*(_tokens(" ".join((o.prompt, *o.hints))) for o in rivals))
        usable = (_without_answer(h, a.lemma) for h in a.hints)
        hint = next((h for h in usable if _tokens(h) - said), None)
        if hint:
            hints[a.id] = hint
        else:
            left.append(a.id)
    return hints, also, left
