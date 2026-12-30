"""Card presentation shared by every note type: label pills and fact titles.

Labels are generated here from structured data (never by the AI), always in
the same order: type, tense, subject, phrase, preposition, number, then the
source's own pill. The v4 notetype itself (fields, templates, CSS) lives in
:mod:`flashcards.model`.
"""

from __future__ import annotations

import html
from dataclasses import dataclass

from .grammar import TENSE_DISPLAY

# ── Labels ─────────────────────────────────────────────────────────────────

TYPE_LABEL = {
    "noun": "noun",
    "verb": "verb",
    "adj": "adjective",
    "adv": "adverb",
    "pron": "pronoun",
    "conj": "conjunction",
    "prep": "preposition",
    "intj": "interjection",
    "article": "article",
    "num": "number",
    "letter": "letter",
    "phrase": "expression",
    "det": "determiner",
    "name": "name",
    "word": "word",
}

PERSON_LABEL = {
    "io": "io",
    "tu": "tu",
    "lui_lei": "lui / lei",
    "noi": "noi",
    "voi": "voi",
    "loro": "loro",
    "Lei": "Lei",
}

PHRASE_LABEL = {
    "definite": "definite",
    "indefinite": "indefinite",
    "articulated_preposition": "preposition",
    "demonstrative": "demonstrative",
    "possessive": "possessive",
}


def labels(
    *,
    type: str,
    tense: str | None = None,
    subject: str | None = None,
    phrase: str | None = None,
    preposition: str | None = None,
    number: str | None = None,
    extra: str | None = None,
) -> str:
    """Pipe-separated pills in the canonical order.

    ``type`` may be a bare value ('verb') or a full pill ('type: verb').
    ``extra`` is the source's ``label_pill`` (e.g. 'source: italki').
    """
    type_pill = type if ":" in type else f"type: {type}"
    parts = [type_pill]
    for name, value in (
        ("tense", TENSE_DISPLAY.get(tense, tense) if tense else None),
        ("subject", PERSON_LABEL.get(subject, subject) if subject else None),
        ("phrase", PHRASE_LABEL.get(phrase, phrase) if phrase else None),
        ("preposition", preposition),
        ("number", number),
    ):
        if value:
            parts.append(f"{name}: {value}")
    if extra:
        parts.append(extra)
    return " | ".join(parts)


def labels_html(front_labels: str | None) -> str:
    if not front_labels or not front_labels.strip():
        return ""
    pairs = []
    for part in front_labels.split("|"):
        name, _, value = part.strip().partition(": ")
        pairs.append((name, value or name))
    return render_labels(pairs)


KINDS = frozenset(
    ("type", "tense", "subject", "phrase", "preposition", "number", "practice", "register", "source")
)
GENDERS = {"masculine": "masculine", "feminine": "feminine", "both": "masculine / feminine"}


def render_labels(pairs):
    chips = []
    for kind, value in pairs:
        if kind not in KINDS or not value.strip():
            raise ValueError(f"Invalid card label {kind!r}: {value!r}")
        chips.append(f'<span class="pill {kind}">{html.escape(value.strip())}</span>')
    return '<div class="meta-row">' + "".join(chips) + "</div>"


# Reviewed expressions keep their original identity and spoken form.
EXPRESSIONS = {
    "il gruppo musicale": ("noun phrase", "masculine"),
    "il dito del piede": ("noun phrase", "masculine"),
    "la camera da letto": ("noun phrase", "feminine"),
    "la macchina fotografica": ("noun phrase", "feminine"),
    "stare in piedi": ("verb phrase", ""),
    "poco profondo": ("adjective phrase", ""),
}


@dataclass(frozen=True)
class SelectedForm:
    pos: str
    italian: str
    register: str | None = None
    gender: str | None = None
    plural: bool = False
    details: str = ""
    forms: str = ""
    rule: str = ""


def present(form: SelectedForm) -> dict[str, str]:
    """Render a lexical task. Only grammar and exercise names go on the front."""
    kind = TYPE_LABEL.get(form.pos, form.pos)
    pairs = [("type", kind)]
    details = []
    if form.pos == "phrase" and form.italian in EXPRESSIONS:
        subtype, head = EXPRESSIONS[form.italian]
        pairs.append(("phrase", subtype))
        details.append(head)
    if form.rule:
        pairs.append(("practice", "cognate"))
    if form.register:
        pairs.append(("register", form.register))
    if form.pos == "noun":
        gender = GENDERS.get(form.gender, "")
        if gender:
            details.append(gender + (" plural" if form.plural else ""))
    details.extend([form.details, form.rule])
    return {
        "Labels": render_labels(pairs),
        "Details": html.escape(" · ".join(x for x in details if x)),
        "Forms": html.escape(form.forms),
    }


FACT_TITLES = {
    "etymology": "Origin",
    "english_link": "English link",
    "false_friend": "False friend",
    "culture": "Did you know?",
    "usage": "Usage",
}
