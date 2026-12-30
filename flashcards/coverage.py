"""Independent checks on serialized cards and the source rows behind them."""

import html
import json
import re
import unicodedata
from collections import Counter, defaultdict

from .cards import TYPE_LABEL
from .planning import knowledge_policies
from .semantics import PRIMARY
from .quality import text


def labels(fields):
    return [
        (k, html.unescape(v))
        for k, v in re.findall(r'<span class="pill ([a-z-]+)">([^<]*)</span>', fields.get("Labels", ""))
    ]


def elided(italian):
    word = unicodedata.normalize("NFC", text(italian)).casefold().strip()
    return bool(re.match(r"^l['’]\s*[^\W\d_]", word))


def grammar_errors(fields, expected=None):
    pairs = labels(fields)
    tag = dict(pairs)
    kind = tag.get("type")
    key = fields.get("Key", "").split(":")[0]
    if not kind or not pairs or pairs[0][0] != "type" or len(tag) != len(pairs):
        yield "missing_or_duplicate_label"
    if key in {"vocab", "phrase", "cognate"}:
        if kind in {"core word", "word", "cognate"}:
            yield "generic_label"
        elif kind not in TYPE_LABEL.values() or (expected and expected != kind):
            yield "wrong_type"
        if key == "cognate" and (tag.get("practice") != "cognate" or "=" not in fields.get("Details", "")):
            yield "missing_cognate_rule"
    if key == "form" and (kind != "verb" or not tag.get("tense") or not tag.get("subject")):
        yield "missing_conjugation"
    if key == "nphrase" and (kind != "noun phrase" or not tag.get("number") or not tag.get("phrase")):
        yield "missing_phrase"
    if kind in ("noun", "noun phrase") or expected == "noun" or tag.get("phrase") == "noun phrase":
        if not re.search(r"\b(?:masculine|feminine)\b", text(fields.get("Details"))):
            yield "missing_gender"
            if elided(fields.get("Italian")):
                yield "elided_without_gender"
    if (
        kind in ("verb", "adjective")
        and key == "vocab"
        and not (fields.get("Forms") or fields.get("Details"))
    ):
        yield "unsupported_form"


def census(conn):
    decks = defaultdict(Counter)
    issues = defaultdict(list)
    roots = {r["id"]: r for r in conn.execute("SELECT id,lemma,pos,gender,ignored,key_list FROM lexemes")}
    senses = {r["lexeme_id"]: r for r in conn.execute(f"SELECT * FROM senses s WHERE {PRIMARY}")}
    memberships = defaultdict(set)
    copies = defaultdict(set)
    published = Counter()
    for key, lid, kind, deck, ready, raw in conn.execute(
        "SELECT key,lexeme_id,card_type,deck,ready,fields_json FROM v4_notes ORDER BY key"
    ):
        if kind == "mistake":
            continue
        d = decks[deck]
        d["notes"] += 1
        if not ready:
            d["waiting"] += 1
            continue
        try:
            f = json.loads(raw)
            if not isinstance(f, dict) or not all(isinstance(v, str) for v in f.values()):
                continue
        except (ValueError, TypeError):
            continue
        d["cards"] += sum(bool(f.get(k)) for k in ("Recognition", "Production"))
        root = roots.get(lid)
        if not root:
            continue
        published[lid] += 1
        pos = TYPE_LABEL.get(root["pos"])
        if root["lemma"] == "fanculo" and not root["gender"]:
            pos = "interjection"
        if kind in ("vocab", "phrase"):
            memberships[key.partition("@")[2] or root["key_list"]].add(lid)
            copies[lid].add(tuple(f.get(k) for k in ("Italian", "Labels", "Details", "Forms", "Audio")))
        if kind in ("vocab", "cognate") and pos == "noun":
            d["nouns"] += 1
            d["elided"] += int(elided(f.get("Italian")))
            gender = (
                json.loads(senses[lid]["features"] or "{}").get("singular_gender") if lid in senses else None
            )
            if (
                gender
                and root["gender"]
                and gender != root["gender"]
                and not (gender == "both" and "masculine / feminine" in f.get("Details", ""))
            ):
                issues["gender_conflict"].append(key)
        for error in grammar_errors(f, pos):
            d[error] += 1
            issues[error].append(key)
    issues["different_copies"] = [lid for lid, values in copies.items() if len(values) > 1]
    cils = {}
    lower = set()
    for level in ("a1", "a2", "b1", "b2"):
        current = memberships["cils-" + level]
        cils[level] = {
            "added": len(current - lower),
            "missing_lower": [[roots[l]["lemma"], roots[l]["pos"]] for l in sorted(lower - current)],
        }
        lower |= current
    sources = defaultdict(Counter)
    exceptions = []
    seen = set()
    for name, row, lid, payload, example in conn.execute(
        "SELECT o.list_id,o.row_key,o.lexeme_id,o.payload,json_extract(l.settings,'$.examples_only') FROM source_observations o JOIN lists l ON l.id=o.list_id ORDER BY o.list_id,o.row_key"
    ):
        root = roots.get(lid)
        if example:
            state = "example"
        elif not root:
            state = "unresolved"
        elif root["ignored"]:
            state = "ignored"
        elif lid not in memberships[name]:
            state = "waiting"
        elif (name, lid) in seen:
            state = (
                "alternate_gloss" if (name, lid, json.loads(payload).get("english")) not in seen else "merged"
            )
        else:
            state = "published"
        sources[name][state] += 1
        seen.update(((name, lid), (name, lid, json.loads(payload).get("english"))))
        if state not in ("published", "example"):
            exceptions.append(
                {
                    "list": name,
                    "row": row,
                    "root": lid,
                    "state": state,
                    "reason": root["ignored"] if root else None,
                }
            )
    freq = memberships["frequency"]
    return {
        "decks": dict(decks),
        "issues": {k: v for k, v in issues.items() if v},
        "sources": dict(sources),
        "exceptions": exceptions,
        "cils": cils,
        "frequency_difference": sorted(freq ^ memberships["frequency-all"]),
        "frequency_pos": Counter(roots[l]["pos"] for l in freq),
        "recognition": {k: len(v) for k, v in knowledge_policies(conn).items()},
        "unverified_roots": {
            lid: n
            for lid, n in published.items()
            if lid in senses and (senses[lid]["source_id"] or "").startswith(("legacy:", "unverified:"))
        },
    }
