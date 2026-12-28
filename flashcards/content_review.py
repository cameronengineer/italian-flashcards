"""Audit selection, ambiguity detection and grammar-hold reporting (no human review step)."""

import json
import re
from collections import Counter, defaultdict

from . import quality


def collisions(rows):
    groups = defaultdict(list)
    for row in rows:
        fields = row.get("fields") or json.loads(row["fields_json"])
        if not fields.get("Production") or not fields.get("English"):
            continue
        cue = tuple(
            " ".join(quality.text(fields.get(k, "")).casefold().split())
            for k in ("English", "Hint", "Labels")
        )
        groups[cue].append((row["key"], fields))
    return [g for g in groups.values() if len({quality.text(f["Italian"]) for _k, f in g}) > 1]


def language_direction_warning(italian, english):
    """A review hint only: mixed language and loanwords are allowed."""
    en = {
        "the",
        "this",
        "that",
        "would",
        "could",
        "have",
        "please",
        "where",
        "what",
        "with",
        "some",
        "how",
        "your",
        "you",
    }
    it = {
        "il",
        "lo",
        "gli",
        "una",
        "della",
        "degli",
        "delle",
        "sono",
        "posso",
        "vorrei",
        "avere",
        "per",
        "con",
        "cosa",
        "dove",
        "questo",
    }
    left, right = (set(re.findall(r"[a-zàèéìòù]+", s.casefold())) for s in (italian, english))
    return len(left & en) >= 2 and len(right & it) >= 2 and len(left & it) < len(right & it)


def audit_coverage(conn):
    """How many published cards the audit has reviewed as they read now, under the
    current rules, and how those reviews ended. A card in several decks is reviewed
    once and counts in each. Practice-mistake cards have no word and no audit."""
    result = Counter(publishable=0, audited=0, unaudited=0)
    for row in conn.execute("SELECT fields_json FROM v4_notes WHERE ready=1 AND lexeme_id IS NOT NULL"):
        outcome = quality.audit_outcome(conn, json.loads(row["fields_json"]))
        result["publishable"] += 1
        result["audited" if outcome else "unaudited"] += 1
        if outcome:
            result[outcome] += 1
    return dict(result)


def grammar_holds(conn):
    from .semantics import note_hold, form_suffix

    keys = {r[0] for r in conn.execute("SELECT key FROM identity UNION SELECT key FROM v4_notes")}
    # An AI decision to ignore a form is a finished outcome even if that form
    # was never published. Make its reason inspectable alongside curated holds.
    for row in conn.execute(
        "SELECT x.lexeme_id,x.tense,x.person,s.idx FROM form_exclusions x JOIN senses s "
        "ON s.lexeme_id=x.lexeme_id AND s.source_id=x.source_id WHERE s.active=1 "
        "AND s.idx=(SELECT min(s2.idx) FROM senses s2 WHERE s2.lexeme_id=s.lexeme_id AND s2.active=1)"
    ):
        keys.add(f"form:{row['lexeme_id']}:{row['tense']}:{row['person']}{form_suffix(row)}")
    return [
        {"key": key, "action": "ignore", "reason": reason}
        for key in sorted(keys)
        if (reason := note_hold(conn, key))
    ]
