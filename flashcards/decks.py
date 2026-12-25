"""Deck names: flat "Cam's Decks - Italiano <name>", with no "::" nesting.

These are the names the decks have in Anki and on AnkiWeb, so they must match
exactly. A deck is the pipeline's when its name starts with ``PREFIX``; a
personal deck such as "ZCam's Decks - Old::…" never does.

Verb forms go into one deck per tense ("Cam's Decks - Italiano Verbi Presente");
whether a tense is being learnt or kept dormant is not part of the name — dormant
cards are tagged ``fc::dormant`` and suspended.
"""

from __future__ import annotations

from .util import slugify

PREFIX = "Cam's Decks - Italiano "
NOUN_PHRASES = PREFIX + "Noun Phrases"
COGNATES = PREFIX + "Cognates"
MISTAKES = PREFIX + "Mistakes"
#: plan.toml [conjugation] deck: each tense's deck is this plus " <tense>".
VERBS = PREFIX + "Verbi"


def owned(deck: str) -> bool:
    """Is this one of the pipeline's decks?"""
    return deck.startswith(PREFIX) and len(deck) > len(PREFIX)


def valid(deck: str) -> bool:
    """A name in the standard: the prefix, a name after it, and no nesting."""
    return owned(deck) and "::" not in deck and deck == deck.strip()


def matches(deck: str, wanted: str) -> bool:
    """``deck`` is the one asked for or in its group: "… Italiano Verbi" covers
    "… Italiano Verbi Presente" (and an old-style "wanted::sub" subdeck)."""
    return deck == wanted or deck.startswith(wanted + " ") or deck.startswith(wanted + "::")


def export_stem(deck: str, dormant: bool = False) -> str:
    """The decks/ file name (without .apkg) of a deck, unchanged from the old
    "Italian::…" names because the website and the GitHub release link to them:
    "… Italiano CILS A1" → italian_cils_a1, "… Italiano Verbi Presente" →
    italian_verbs_learning_presente (``dormant``: italian_verbs_dormant_…).
    A deck outside the standard is named after itself."""
    if not owned(deck):
        return slugify(deck)
    rest = deck[len(PREFIX) :]
    if rest == "Fluent Forever 625 Words":
        old = "Italian::Core::Fluent Forever 625"
    elif rest == "Numeri":
        old = "Italian::Basics::Numbers"
    elif rest.startswith("Verbi ") and rest != "Verbi Infinito":
        old = f"Italian::Verbs::{'Dormant' if dormant else 'Learning'}::{rest[len('Verbi ') :]}"
    elif rest.startswith(("CILS ", "Movies ")):
        group, name = rest.split(" ", 1)
        old = f"Italian::{group}::{name}"
    else:
        old = f"Italian::{rest}"
    return slugify(old)
