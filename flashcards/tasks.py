"""Every AI task in the project, defined in one place.

Each task is a :class:`TaskSpec`: a name (also the cache namespace and the
key for per-task models in ``settings.toml``), an instruction, a list of
rules, and a JSON schema. All prompts share one shape —

    Task: <instruction>
    Context: <context>            (optional, e.g. a source's prompt_hint)
    Rules:
      - …
    Input:
    {"italian": …}

— and one system preamble, so every model sees the same framing whether it
is writing a word's prompt, conjugating a verb or auditing a card. Every
structured task has a strict JSON schema; answers are validated against it
before anything is stored (:mod:`flashcards.validation`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .ai import Task

SYSTEM = (
    "You are an expert Italian teacher and lexicographer building flashcards and "
    "study material for an English-speaking learner. Be accurate. When you are "
    "unsure, say so through the confidence field (or decline) rather than guessing. "
    "Follow the rules exactly and answer in the requested format."
)


@dataclass(frozen=True)
class TaskSpec:
    name: str
    instruction: str
    rules: tuple[str, ...] = ()
    schema: dict | None = None
    timeout: int | None = None
    cache: bool = True
    system: str = SYSTEM

    def task(self, item, *, context: str | None = None, rules: tuple[str, ...] = ()) -> Task:
        parts = [f"Task: {self.instruction}"]
        if context:
            parts.append(f"Context: {context}")
        all_rules = self.rules + tuple(rules)
        if all_rules:
            parts.append("Rules:\n" + "\n".join(f"  - {r}" for r in all_rules))
        if item is not None:
            body = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            parts.append(f"Input:\n{body}")
        return Task(
            name=self.name,
            system=self.system,
            prompt="\n\n".join(parts),
            schema=self.schema,
            timeout=self.timeout,
            cache=self.cache,
        )


def _obj(props: dict, optional: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": [k for k in props if k not in optional],
        "additionalProperties": False,
    }


#: Leaving these out means "keep the entry".
_OPTIONAL_IGNORE = ("ignore", "ignore_reason")


_STR = {"type": "string"}
_BOOL = {"type": "boolean"}
_CONF = {"type": "number", "minimum": 0.0, "maximum": 1.0}

FACT_KINDS = ("etymology", "english_link", "false_friend", "culture", "usage")


# ── Quality ────────────────────────────────────────────────────────────────

#: Bump when the audit rules below get stricter: every card is then reviewed again,
#: with new answers (the version is part of the question: card_audit.rules_mark).
#: (A rule that only stops false alarms needs no bump: cards that passed still pass.)
AUDIT_RULES_VERSION = "1"

#: The deck's deliberate choices, which no audit level may "fix".
AUDIT_HOUSE_RULES = (
    "These are deliberate choices, never problems: 'y'all' is the English for plural 'you' "
    "(voi, vi, vostro); a card teaches only the word's single most common everyday meaning, so "
    "other meanings are left out on purpose; nouns mostly used in the plural are shown in the "
    "plural (i soldi = money, gli occhiali = glasses); a Caution line warns about a lookalike "
    "word; months take no article; 'formal' as the hint of a Lei form; English loanwords used "
    "in Italian (lo show, il weekend) are real Italian words.",
    "A word's 'set_by_user' lists what the user chose themself: those are right as they are, so "
    "never report or change them.",
    "English must be everyday English a native speaker would use, and a fact must not rest on an "
    "English word a typical native speaker wouldn't know.",
    "The English is the most natural, most common translation, even when it looks like the Italian "
    "(la licenza = licence, reale = real): never report or avoid a lookalike there. The hint must "
    "not give the answer away: no Italian, no lookalike, no 'sounds like'.",
    "Accept any IPA that is standard Italian: open or closed e/o and s/z both vary by region. "
    "Report it only when it belongs to another form or is plainly wrong.",
    "Cards are short study aids: the English is a prompt, not a full definition, and has no "
    "full stop. Labels describe the card (part of speech, tense, subject) and are correct.",
    "A verb form's English may give two renderings ('they find / they are finding'), and adds "
    "'it' where English needs an object the Italian leaves out (trova! = 'Find it!'). An example "
    "is a line quoted from a film, with dialect and slang as spoken, and its 'word for word' line "
    "is deliberately literal: report an example only when it does not use this word (say, another "
    "part of speech spelled the same: 'vai piano' on il piano = plan), or when its Italian is "
    "broken: ungrammatical, misspelled or an unnatural word-for-word translation from English "
    "(some film lines are machine-translated; 'ti ho portato' said to several people). Its text "
    "can't be edited, only removed.",
)

AUDIT_FIELDS = ("italian", "english", "hint", "details", "forms", "ipa", "example", "note", "fact")

_AUDIT_VERDICTS = _obj(
    {
        "cards": {
            "type": "array",
            "items": _obj(
                {
                    "id": _STR,
                    "ok": _BOOL,
                    "problems": {
                        "type": "array",
                        "items": _obj(
                            {
                                "field": {"type": "string", "enum": list(AUDIT_FIELDS)},
                                "issue": _STR,
                                "severity": {"type": "integer", "minimum": 1, "maximum": 5},
                            }
                        ),
                    },
                }
            ),
        }
    }
)

_AUDIT_VERDICT_RULES = (
    "Return every card id exactly once. A good card is ok=true with no problems.",
    "Report only real errors that would mislead or confuse a learner, not matters of taste or "
    "alternative wordings that are also fine. issue: one sentence saying what is wrong and what "
    "is right. severity: 1 minor, 3 misleading, 5 plainly wrong.",
    "Each card belongs to a word (its 'word' id); the word's entry says how the word is shown, "
    "its gender, plural, main meaning and fact, which its cards are built from.",
)

AUDIT_MEANING = TaskSpec(
    name="audit_meaning",
    instruction="Review these Italian flashcards for meaning and English. Return one verdict per card id.",
    rules=(
        "The English (with its hint) must mean what the Italian on that card means, in that card's "
        "form (tense, subject, number, gender), and must lead to this Italian answer rather than "
        "another common word.",
        "The English, hint and note must read as natural everyday English; the note, example and "
        "details must agree with the card.",
        *_AUDIT_VERDICT_RULES,
        *AUDIT_HOUSE_RULES,
    ),
    schema=_AUDIT_VERDICTS,
)

AUDIT_ITALIAN = TaskSpec(
    name="audit_italian",
    instruction="Review these Italian flashcards for correct Italian. Return one verdict per card id.",
    rules=(
        "Check spelling and accents, articles and gender, plurals, agreement in phrases, the verb "
        "form for the tense and subject on the card's labels, and the IPA.",
        "The example sentence must be correct, natural Italian, and the fact must be accurate: an "
        "invented or doubtful etymology or claim is an error.",
        *_AUDIT_VERDICT_RULES,
        *AUDIT_HOUSE_RULES,
    ),
    schema=_AUDIT_VERDICTS,
)

#: What the fixer may change. Every change is made at its source, so it fixes the
#: word on every card built from it (all decks, its noun phrases, its verb forms).
AUDIT_CHANGES = {
    "shown": "how the word is shown on its card, with its article (la casa, gli occhiali)",
    "gender": "the noun's gender: masculine, feminine or both",
    "plural": "the noun's Italian plural",
    "english_plural": "the English plural of the noun's meaning",
    "ipa": "the word's IPA",
    "meaning": "the English prompt of the word's own card (its main meaning)",
    "hint": "the short hint under that prompt (empty removes it)",
    "note": "the usage note on the back of the word's card (empty removes it)",
    "fact": "the fact on the word's card (empty removes it)",
    "picture": "draw the word a new picture. Only together with a new meaning that is a different "
    "thing from the old one (averse → alien), never for a rewording (value: what changed)",
    "auxiliary": "the verb's auxiliary for the meaning taught: avere or essere (its compound "
    "tenses are built from it)",
    "drop_example": "remove an example sentence that does not use this word in this meaning, or "
    "whose Italian is broken (value: the reason)",
    "form_english": "the English prompt of one verb-form or noun-phrase card (give its tense and subject)",
    "drop_form": "remove one verb-form or noun-phrase card whose Italian is not natural (give its "
    "tense and subject; value: the reason). If the Italian is natural and only the English is "
    "awkward, keep the card and fix the English with form_english, using what the phrase "
    "usually means in Italian (le mie riprese = my footage)",
}

AUDIT_FIX = TaskSpec(
    name="audit_fix",
    instruction="Reviewers reported problems with these Italian flashcards. Decide each problem, "
    "and write the changes that fix the real ones.",
    rules=(
        "decisions: one per problem (by its index). verdict 'fix' when it is a real problem your "
        "changes fix; 'not_a_problem' when the reviewer is wrong or it is one of the deliberate "
        "choices; 'cannot_fix' when no allowed change can fix it (for example the picture).",
        "changes: the allowed changes only — "
        + "; ".join(f"{k}: {v}" for k, v in AUDIT_CHANGES.items())
        + ". tense and subject are copied exactly from the card for form_english and drop_form, "
        "and empty for the others.",
        "Change only what is wrong, minimally, in the card's own style (short prompts, no full "
        "stop). Never write Italian in an English field or English in an Italian one.",
        "feedback (if any) is a checker's verdict on your previous changes: follow it.",
        *AUDIT_HOUSE_RULES,
    ),
    schema=_obj(
        {
            "decisions": {
                "type": "array",
                "items": _obj(
                    {
                        "problem": {"type": "integer", "minimum": 0},
                        "verdict": {"type": "string", "enum": ["fix", "not_a_problem", "cannot_fix"]},
                        "reason": _STR,
                    }
                ),
            },
            "changes": {
                "type": "array",
                "items": _obj(
                    {
                        "word": _STR,
                        "change": {"type": "string", "enum": list(AUDIT_CHANGES)},
                        "tense": _STR,
                        "subject": _STR,
                        "value": _STR,
                    }
                ),
            },
        }
    ),
)

AUDIT_CHECK = TaskSpec(
    name="audit_check",
    instruction="An editor decided these reported flashcard problems and changed the cards. You "
    "did not write the changes: check every decision and every change.",
    rules=(
        "'after' shows the affected cards as they will read with the changes made.",
        "A change is ok when it fixes a real problem, is correct Italian and natural English, "
        "and breaks nothing else. A decision is ok when its verdict is right.",
        "reason: empty when ok, else one sentence the editor can act on.",
        "Return every change index and every problem index exactly once.",
        *AUDIT_HOUSE_RULES,
    ),
    schema=_obj(
        {
            "changes": {
                "type": "array",
                "items": _obj({"index": {"type": "integer", "minimum": 0}, "ok": _BOOL, "reason": _STR}),
            },
            "decisions": {
                "type": "array",
                "items": _obj({"problem": {"type": "integer", "minimum": 0}, "ok": _BOOL, "reason": _STR}),
            },
        }
    ),
)

AUDIT_WARNINGS = TaskSpec(
    name="audit_warnings",
    instruction="The answer side of an Italian flashcard (italian = english) can warn about another "
    "Italian word that is easy to mix up with it. A script wrote these warnings: decide for each "
    "whether it helps the learner. Return one entry per input id.",
    rules=(
        "keep: true when both are spelled the same and the English differs, also when they are two "
        "uses of one word (solo = only, and alone; su = on, and up; il tecnico = technician, and "
        "tecnico = technical): the learner meets one Italian spelling on two cards with two answers.",
        "keep: true when a learner could mix the two up because they look or sound nearly the same, "
        "and the warning is right. When in doubt, keep it.",
        "keep: false when the warning is wrong (no such Italian word or form, or not what it means), "
        "when both have the same English meaning (certo = certain, and sure), when one is only the "
        "male or female of the other (il tipo / la tipa), or when it is a form of the very same word "
        "with the same meaning (la vedova, and vedova as a form of vedovo).",
        "reason: when keep is false, one short sentence saying why; otherwise empty.",
    ),
    schema=_obj(
        {
            "warnings": {
                "type": "array",
                "items": _obj({"id": _STR, "keep": _BOOL, "reason": _STR}),
            }
        }
    ),
)

# ── Practice (interactive; never cached) ───────────────────────────────────

PRACTICE_SENTENCE = TaskSpec(
    name="practice_sentence",
    instruction="Write one natural English sentence for the learner to translate "
    "into Italian, using at least one item from the word bank.",
    rules=(
        "Refer to word-bank items by their English meaning; do NOT write Italian in the English sentence.",
        "Natural and conversational, at an intermediate level.",
        "italian: the correct, natural Italian translation.",
        "words_used: the English meanings from the word bank that appear in the sentence.",
    ),
    schema=_obj({"english": _STR, "italian": _STR, "words_used": {"type": "array", "items": _STR}}),
    timeout=90,
    cache=False,
)

PRACTICE_FEEDBACK = TaskSpec(
    name="practice_feedback",
    instruction="Give focused error feedback on the learner's Italian translation.",
    rules=(
        "List every error as a short bullet point: what is wrong and the correct form, "
        "plus a one-sentence explanation of the rule (name tense/person/number for verb errors).",
        "Do not skip any error, even minor spelling mistakes.",
        "Ignore missing or incorrect accents entirely — do not mention them.",
        "No summary section, and do not restate the correct Italian sentence — the "
        "learner can already see it.",
        "If the attempt is fully correct (ignoring accents), say so in one line.",
    ),
    schema=None,
    cache=False,
)


# ══════════════════════════ v4: verify, don't recall ══════════════════════════
# Every v4 task gets the looked-up data (Wiktionary via Kaikki, the lists'
# own glosses, film lines) and asks Claude to choose, phrase and check it.

_FACT_RULES = (
    "fact: only if genuinely interesting and memorable (most words: has_fact=false). Prefer the "
    "sourced etymology given (Wiktionary) and its source-language entry; you may add widely "
    "documented detail, but never invent. Good facts: origin story, a surprising link to an "
    "English word, a false-friend warning, a cultural note. Plain English, at most 220 "
    "characters, no markdown, do not start with the word itself.",
    "fact.kind: etymology | english_link | false_friend | culture | usage; fact.confidence 0–1.",
)

_IGNORE_RULE = (
    "ignore: true only when this entry should not be a flashcard at all: it is not Italian, it is a "
    "person or place name, a stray abbreviation or letter, a fragment of a bad parse, or a rare "
    "secondary use whose ordinary meaning is studied on another card (also_listed_as shows the "
    "other parts of speech this word has in the lists, e.g. the noun l'entrare when the verb "
    "entrare is listed). ignore_reason: one short sentence saying why (name the other card if "
    "that is the reason). Otherwise ignore=false and ignore_reason empty. When in doubt, keep it. "
    "Never ignore a word with taught_as_noun: a course teaches this noun beside its adjective, so give "
    "what the noun means (il cieco = blind person, not blind). "
    "Fill in every other field either way."
)

SENSE_FEATURES = _obj(
    {
        "persons": {
            "type": "array",
            "items": {"type": "string", "enum": ["io", "tu", "lui_lei", "noi", "voi", "loro", "Lei"]},
        },
        "auxiliary": {"type": "string", "enum": ["", "avere", "essere"]},
        "construction": _STR,
        "singular_gender": {"type": "string", "enum": ["", "masculine", "feminine", "both"]},
        "plural": _STR,
        "plural_gender": {"type": "string", "enum": ["", "masculine", "feminine"]},
        "english_plural": _STR,
    }
)

LEXEME_ENRICH = TaskSpec(
    name="lexeme_enrich",
    instruction="For each Italian word, write the English side of its flashcard from the "
    "dictionary data provided, verify that data, and add a fun fact where one is "
    "genuinely worth it. Return one entry per input id.",
    rules=(
        "senses: usually exactly one — the meaning the lists use (list_glosses and contexts "
        "show which). Add a second only when the lists clearly use two different meanings.",
        "prompt: the English a learner sees and must turn into the Italian. Natural, short "
        "(ideally under 40 characters), never containing the Italian word. Verbs start with "
        "'to'; nouns without an article; adjectives in their basic sense.",
        "hint: at most 3 words, only when the English prompt itself is ambiguous "
        "(e.g. 'right' → hint 'direction'). Empty otherwise.",
        "register: formal | colloquial | vulgar | literary | regional | archaic, or empty.",
        "note: a short usage note for the back of the card (≤ 120 characters), or empty.",
        "source_id: the source_id (m1, m2 …) of the meaning_evidence candidate this sense is; "
        "never merge distinct homonyms.",
        "features: for verbs, persons lists the subjects this meaning is used with — leave it [] "
        "(any subject) unless the meaning genuinely restricts them (event meanings use it/they, "
        "not I/we happen); give the auxiliary and construction. For nouns give singular gender and "
        "the plural, plural gender and English plural that fit THIS meaning. Leave inapplicable "
        "feature strings empty. Do not guess a plural for an ambiguous meaning.",
        "english_plural: for nouns, the English plural of the prompt (house → houses); else empty.",
        "verified: false and list issues when the dictionary data looks wrong (gender, part of "
        "speech, meaning) — say what you believe is right. Empty issues when it checks out.",
        _IGNORE_RULE,
        *_FACT_RULES,
    ),
    schema=_obj(
        {
            "words": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "senses": {
                            "type": "array",
                            "items": _obj(
                                {
                                    "prompt": _STR,
                                    "hint": _STR,
                                    "register": _STR,
                                    "note": _STR,
                                    "source_id": _STR,
                                    "features": SENSE_FEATURES,
                                }
                            ),
                        },
                        "english_plural": _STR,
                        "verified": _BOOL,
                        "issues": {"type": "array", "items": _STR},
                        "ignore": _BOOL,
                        "ignore_reason": _STR,
                        "fact": _obj(
                            {
                                "has_fact": _BOOL,
                                "kind": {"type": "string", "enum": list(FACT_KINDS)},
                                "text": _STR,
                                "confidence": _CONF,
                            }
                        ),
                    },
                    _OPTIONAL_IGNORE,
                ),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)

PHRASE_ENRICH = TaskSpec(
    name="phrase_enrich",
    instruction="Write the English side of a flashcard for each Italian phrase or sentence "
    "and check the Italian. Return one entry per input id.",
    rules=(
        "prompt: natural English the learner must turn into the Italian; keep a trailing "
        "'…' when the Italian is a sentence starter.",
        "hint: at most 4 words when the English could be said several ways in Italian; else empty.",
        "note: short usage note (≤ 120 characters) or empty.",
        "verified: false with issues if the Italian has a mistake (say the correction).",
        "ignore: true only if this is not Italian or is too garbled to fix; ignore_reason says why "
        "in one sentence. Otherwise ignore=false and ignore_reason empty. When in doubt, keep it.",
    ),
    schema=_obj(
        {
            "phrases": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "prompt": _STR,
                        "hint": _STR,
                        "note": _STR,
                        "verified": _BOOL,
                        "issues": {"type": "array", "items": _STR},
                        "ignore": _BOOL,
                        "ignore_reason": _STR,
                    },
                    _OPTIONAL_IGNORE,
                ),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)

VERB_PROMPTS = TaskSpec(
    name="verb_prompts",
    instruction="Write the English prompt for each Italian verb form given (forms come from "
    "Wiktionary). Return every (tense, person) pair that was given, per verb id.",
    rules=(
        "Present: 'we speak / we are speaking'; imperfetto: 'I used to speak / I was speaking'; "
        "passato prossimo: 'I spoke / I have spoken'; futuro: 'I will speak'; condizionale "
        "presente: 'I would speak'; condizionale passato: 'I would have spoken'; presente "
        "progressivo: 'I am speaking'; imperativo: 'Speak!' (noi: \"Let's speak!\"; "
        'voi: "Speak! (y\'all)"). Name the subject in both renderings.',
        "Where English needs an object, add it: 'Take it!', 'Invite them!', never a bare 'Take!'.",
        "Use the subject in the prompt (I, you, he/she, we, y'all, they): plural you is "
        "always y'all ('y'all speak'); for 'Lei' "
        "imperatives write the command and nothing else — the card adds 'formal'.",
        "Reflexive verbs: reflect it naturally ('I wash myself' / 'I get washed' as fits).",
        "Return EACH requested pair exactly once in prompts OR exclusions. Every exclusion needs a "
        "specific reason (not appropriate for this meaning/construction, invalid form, etc.). "
        "Never silently omit a pair. Respect usage.persons, auxiliary and construction. "
        "For event subjects use it/they; do not translate succedere (happen) as I happen. "
        "Exclude imperatives that are not ordinarily used.",
        "Never include Italian. Keep each prompt under 50 characters.",
    ),
    schema=_obj(
        {
            "verbs": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "exclusions": {
                            "type": "array",
                            "items": _obj({"tense": _STR, "person": _STR, "reason": _STR}),
                        },
                        "prompts": {
                            "type": "array",
                            "items": _obj(
                                {
                                    "tense": _STR,
                                    "person": _STR,
                                    "english": _STR,
                                }
                            ),
                        },
                    }
                ),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)

DISAMBIGUATE = TaskSpec(
    name="disambiguate",
    instruction="Each group is several Italian words whose flashcards would show the same "
    "English prompt. Give each word a short hint so the learner knows which one "
    "is wanted. Only list alternatives that remain correct for that word's specific cue and hint.",
    rules=(
        "hint: at most 4 words that teach the real difference (register, nuance, typical use), "
        "e.g. 'most common', 'formal', 'literary', 'of a person'.",
        "also: comma-separated words from the group that are genuinely interchangeable for this "
        "cue INCLUDING its hint. Sharing an English translation does not make words interchangeable. "
        "For example, agire is not an alternative to recitare when the hint specifies acting in theatre. "
        "Leave also empty when the distinction rules the other word out.",
        "Return one entry per word id in every group.",
    ),
    schema=_obj(
        {
            "words": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "hint": _STR,
                        "also": _STR,
                    }
                ),
            }
        }
    ),
)

LEECH_HELP = TaskSpec(
    name="leech_help",
    instruction="The learner keeps failing these flashcards. For each, write one short "
    "memory aid that would make it stick.",
    rules=(
        "mnemonic: at most 160 characters — a vivid association, a sound-alike, a contrast "
        "with the word it's being confused with, or a tiny example sentence. No markdown.",
        "Return one entry per card id.",
    ),
    schema=_obj({"cards": {"type": "array", "items": _obj({"id": _STR, "mnemonic": _STR})}}),
)

MISTAKE_CARDS = TaskSpec(
    name="mistake_cards",
    instruction="Turn the learner's translation mistakes into flashcards: for each mistake, "
    "the short English prompt and the correct Italian chunk (not the whole sentence).",
    rules=(
        "One card per distinct mistake; skip accent-only errors.",
        "italian: the corrected chunk (2–6 words); english: what it means; note: the rule (≤ 120 chars).",
    ),
    schema=_obj(
        {
            "cards": {
                "type": "array",
                "items": _obj(
                    {
                        "italian": _STR,
                        "english": _STR,
                        "note": _STR,
                    }
                ),
            }
        }
    ),
    cache=False,
)


CUE_CHECK = TaskSpec(
    name="cue_check",
    instruction="Each flashcard asks the learner to produce the Italian word from its English prompt "
    "and hint. Rewrite hints that give the answer away. Return one entry per input id.",
    rules=(
        "A hint gives the answer away when it offers an English word that looks like the Italian "
        "answer ('priority', hint 'precedence; right of way' → la precedenza): remove that word "
        "('right of way').",
        "The hint separates this word from others with the same English: keep that job.",
        "english: the prompt, unchanged. It is the most natural English and may look like the Italian.",
        "hint: the hint to show (at most 4 words, or empty). Never include Italian.",
    ),
    schema=_obj({"cues": {"type": "array", "items": _obj({"id": _STR, "english": _STR, "hint": _STR})}}),
)


NOUN_NUMBER = TaskSpec(
    name="noun_number",
    instruction="For each Italian noun, decide which form its flashcard should teach for the meaning "
    "it is learned with (english, note). Return one entry per input id.",
    rules=(
        "Teach the most common usage. number = plural when Italians mostly use this noun in the plural, "
        "so a learner should learn the plural (gli occhiali = glasses, le forbici = scissors, i "
        "pantaloni = trousers, gli spaghetti). This includes plurals that are much more common than the "
        "singular with a shifted meaning: choose plural and give that meaning (i soldi = money rather "
        "than il soldo = penny; i mobili = furniture rather than il mobile = piece of furniture).",
        "number = singular when this meaning is normally only used in the singular and a plural would "
        "sound odd to a learner (la gente = people, il latte = milk, la fame = hunger, il sangue = blood).",
        "number = both for an ordinary countable noun (la casa / le case): the card shows the singular "
        "and its plural. When unsure, both.",
        "english: only when number is plural, the natural English for the plural as the card's prompt "
        "(glasses, scissors, money, furniture, spaghetti); otherwise empty.",
    ),
    schema=_obj(
        {
            "nouns": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "number": {"type": "string", "enum": ["singular", "plural", "both"]},
                        "english": _STR,
                    }
                ),
            }
        }
    ),
)


FACT_CHECK = TaskSpec(
    name="fact_check",
    instruction="Check the 'did you know?' fact shown on each Italian flashcard (the word and its "
    "meaning are given). Return one entry per input id.",
    rules=(
        "keep: the fact is accurate and genuinely helps an English speaker remember this word.",
        "fix: mostly good, but one claim must go or be corrected. text: the corrected fact in the same "
        "plain style (at most 220 characters, no markdown, not starting with the word). Only remove or "
        "correct claims; never add new ones.",
        "drop: inaccurate or doubtful, dull, or mainly about something other than this word.",
        "English words in a fact must be everyday words a typical adult native English speaker knows. "
        "A claim that English borrowed or uses an Italian word is only fine for common English words "
        "(pizza, piano, balcony); remove it for words most people have never heard (passeggiata, "
        "estival, aestivation), and drop the fact if nothing useful is left.",
        "text: empty unless the verdict is fix. reason: a few words.",
    ),
    schema=_obj(
        {
            "facts": {
                "type": "array",
                "items": _obj(
                    {
                        "id": _STR,
                        "verdict": {"type": "string", "enum": ["keep", "fix", "drop"]},
                        "text": _STR,
                        "reason": _STR,
                    }
                ),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)


FILM_LINE = TaskSpec(
    name="film_line",
    instruction="These lines come from Italian film subtitles, some of them machine-translated from "
    "English. Decide for each whether it is good enough to teach a learner Italian. Return one "
    "entry per input id.",
    rules=(
        "ok: true when an Italian could really say the line: grammatical and idiomatic. Slang, "
        "dialect, dropped words and unfinished sentences of real speech are fine, and so are "
        "slips of capitals or punctuation that do not confuse.",
        "ok: false when it is broken: wrong agreement, a wrong person or mood (a bare infinitive for "
        "a command), a missing or garbled word, two unrelated sentences run together, or an "
        "expression copied word for word from English that Italians do not use.",
        "Judge the line alone: a strange subject or missing context is not a fault.",
        "reason: when ok is false, what is wrong in a few English words; otherwise empty.",
    ),
    schema=_obj(
        {
            "lines": {
                "type": "array",
                "items": _obj({"id": _STR, "ok": {"type": "boolean"}, "reason": _STR}),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)

FILM_GLOSS = TaskSpec(
    name="film_gloss",
    instruction="Give a literal, word-for-word English gloss of each Italian film line, so a learner "
    "can see what every Italian word means. Return one entry per input id.",
    rules=(
        "words: one entry per Italian word, in the original order. Never merge, skip or reorder words.",
        "it: the Italian word exactly as written, with any punctuation attached (e.g. 'minuti.'). "
        "Together the it values must reproduce the whole line.",
        "en: the most literal English for that word alone, in this context, with the same punctuation "
        "attached. Do not smooth it into natural English.",
        "Join several English words for one Italian word with hyphens: Sono (subject implied) → 'I-am', "
        "andarci → 'to-go-there', dell' → 'of-the', c'è → 'there-is'.",
        "Keep names and numbers as they are.",
    ),
    schema=_obj(
        {
            "lines": {
                "type": "array",
                "items": _obj(
                    {"id": _STR, "words": {"type": "array", "items": _obj({"it": _STR, "en": _STR})}}
                ),
            }
        }
    ),
    timeout=None,  # [ai] timeout
)
