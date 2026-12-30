"""Meaning evidence and conservative, sense-specific grammar constraints.

Legacy identities remain usable but are explicitly unverified. New dictionary
identities include the entry and gloss: a different homonym cannot inherit them.
"""

import json
import re

from .util import md5_hex


def normal(value):
    return " ".join(value.casefold().split())


def candidate_entries(lemma, pos):
    from . import kaikki
    from .lexicon import KAIKKI_POS

    want = KAIKKI_POS.get(pos)
    return (kaikki.entries(lemma, want) if want else []) or (
        kaikki.entries(lemma, "det") if want == "article" else []
    )


def dictionary_candidates(entries):
    from . import kaikki

    result = {}
    for entry in entries:
        anchor = [entry.get("word"), entry.get("pos"), entry.get("etymology_text", "")]
        for sense in entry.get("senses", []):
            glosses = sense.get("glosses", [])
            if not glosses:
                continue
            identity = "dictionary:" + md5_hex(
                json.dumps([anchor, glosses], sort_keys=True, ensure_ascii=False)
            )
            result[identity] = {
                "source_id": identity,
                "glosses": glosses,
                "tags": sense.get("tags", []),
                "word": entry.get("word"),
                "pos": entry.get("pos"),
                "noun_forms": kaikki.noun_forms(entry) if entry.get("pos") == "noun" else [],
            }
    return list(result.values())


def evidence(conn, lx):
    candidates = dictionary_candidates(candidate_entries(lx["lemma"], lx["pos"])) if lx["in_kaikki"] else []
    observations = []
    for row in conn.execute(
        "SELECT list_id,row_key,payload FROM source_observations WHERE lexeme_id=? ORDER BY list_id,row_key",
        (lx["id"],),
    ):
        item = json.loads(row["payload"])
        observations.append({"list": row["list_id"], "row": row["row_key"]})
        if item.get("english"):
            identity = "source:" + md5_hex(
                json.dumps([lx["id"], item["english"], item.get("context", {})], sort_keys=True)
            )
            candidates.append(
                {
                    "source_id": identity,
                    "glosses": [item["english"]],
                    "tags": [],
                    "context": item.get("context", {}),
                }
            )
    # An unchanged input phrase is evidence even without a dictionary entry.
    if not candidates:
        candidates = [
            {"source_id": "input:" + md5_hex(lx["id"] + ":" + lx["lemma"]), "glosses": [], "tags": []}
        ]
    return {"candidates": candidates, "observations": observations}


PRIMARY = (
    "s.active=1 AND s.idx=(SELECT min(s2.idx) FROM senses s2 WHERE s2.lexeme_id=s.lexeme_id AND s2.active=1)"
)


def primary(conn, lid):
    return conn.execute(f"SELECT * FROM senses s WHERE lexeme_id=? AND {PRIMARY}", (lid,)).fetchone()


def _stored(row, column) -> dict:
    """A row's JSON column; {} when it is empty or wasn't selected."""
    return json.loads(row[column] or "{}") if row and column in row.keys() else {}


def features(sense):
    return _stored(sense, "features")


#: How Claude words a compound tense whose English alone would fit both auxiliaries: "I
#: changed" is ho cambiato (qualcosa) and sono cambiato. Never "it": that is l'ho cambiato.
_WITH_OBJECT = (
    "transitive: {0} qualcosa. In passato prossimo and condizionale passato only, "
    "end the English with (something): I {1} / I have {1} (something)"
)
#: Verbs with either auxiliary whose features and source can leave it open. They take
#: avere, except for the meanings under ``essere``.
_MIXED_VERBS = {
    "cambiare": {"construction": _WITH_OBJECT.format("cambiare", "changed")},
    "passare": {
        "essere": {"to go by", "to pass by", "to stop by", "to drop by"},  # il tempo è passato
        "construction": _WITH_OBJECT.format("passare", "passed"),
    },
    "saltare": {},  # ho saltato, also to skip; essere only with where to (è saltato giù)
    "convivere": {},  # essere is rare
}

#: Verbs used only of things and events, in the third person (basta, avvengono).
THIRD_PERSON = {"accadere", "avvenire", "bastare", "occorrere", "spettare"}


def _mixed_auxiliary(lx, sense, rules) -> dict:
    """Usage rules for a verb the dictionary gives both auxiliaries and Claude neither:
    the auxiliary of the meaning taught, so its compound tenses don't wait for a choice
    nobody makes. {} when nothing settles it: no compound tense beats a wrong one."""
    candidates = _stored(sense, "context").get("candidates", [])
    chosen = next((c for c in candidates if c.get("source_id") == sense["source_id"]), {})
    # An object always takes avere, so evidence that names only that use settles it.
    source = " ".join([*chosen.get("tags", []), (chosen.get("context") or {}).get("cils_function", "")])
    transitive = any(
        re.search(r"\btransitiv[eo]\b", text) and "intransitiv" not in text
        for text in (rules.get("construction") or "", source)
    )
    known = _MIXED_VERBS.get(lx["lemma"])
    if not transitive:
        if known is None:
            return {}
        if known.get("essere", set()) & {m.strip() for m in re.split(r"[/;,]", normal(sense["prompt"]))}:
            return {"auxiliary": "essere"}
    wording = (known or {}).get("construction")
    return {"auxiliary": "avere"} | ({"construction": wording} if wording else {})


def usage(lx, sense=None):
    """Constraints attach to meaning, never to every meaning of a homonymous verb."""
    result = dict(features(sense))
    meaning = normal(sense["prompt"]) if sense else ""
    if sense and not result.get("auxiliary") and _stored(lx, "forms_json").get("auxiliary") == "both":
        result.update(_mixed_auxiliary(lx, sense, result))
    if lx["lemma"] in THIRD_PERSON and not result.get("persons"):
        result.update(persons=["lui_lei", "loro"], no_imperative=True)
    # An event can happen in singular or plural; first/second person drills are
    # inappropriate for this meaning (succedere also has succession meanings).
    alternatives = {m.strip() for m in re.split(r"[/;,]", meaning)}
    if (
        lx["lemma"] in {"succedere", "accadere", "avvenire", "capitare"}
        and alternatives
        and alternatives <= {"to happen", "happen", "to occur", "occur", "to come about", "come about"}
    ):
        result.update(
            persons=["lui_lei", "loro"],
            auxiliary="essere",
            construction="event subject; it happens / they happen",
            no_imperative=True,
        )
    return result


_BY_ITSELF = {"avere": "when someone does it", "essere": "when it happens by itself"}
_OBJECT = {"avere": "with an object", "essere": "with no object"}
_MOVEMENT = {"avere": "for the activity", "essere": "for going somewhere"}
_PEOPLE = {"avere": "for people", "essere": "for things"}
_MODAL = {"avere": "usually", "essere": "often before a verb that takes it"}  # sono dovuto andare
#: Verbs whose meaning on the card is said with both auxiliaries: {verb: (its English,
#: when to use each)}. The other verbs Wiktionary gives both were checked too: they take
#: the second one only in another meaning (crescere: avere is to raise children).
_BOTH_AUXILIARIES = {
    "affondare": ("sink", _BY_ITSELF),
    "aumentare": ("increase", _BY_ITSELF),
    "bruciare": ("burn", _BY_ITSELF),  # ho bruciato la cena, la casa è bruciata
    "cambiare": ("change", _BY_ITSELF),
    "cessare": ("cease", _BY_ITSELF),
    "cominciare": ("begin", _BY_ITSELF),  # ho cominciato a leggere, il film è cominciato
    "cuocere": ("cook", _BY_ITSELF),
    "diminuire": ("decrease", _BY_ITSELF),
    "finire": ("finish", _BY_ITSELF),
    "incominciare": ("begin", _BY_ITSELF),
    "iniziare": ("begin", _BY_ITSELF),
    "migliorare": ("improve", _BY_ITSELF),
    "peggiorare": ("worsen", _BY_ITSELF),
    "ricominciare": ("start again", _BY_ITSELF),
    "riprendere": ("resume", _BY_ITSELF),
    "rotolare": ("roll", _BY_ITSELF),
    "soffocare": ("suffocate", _BY_ITSELF),
    "terminare": ("finish", _BY_ITSELF),
    "continuare": ("continue", _PEOPLE),  # ho continuato a leggere, la festa è continuata
    "fallire": ("fail", _PEOPLE),
    "proseguire": ("go on", _PEOPLE),
    "procedere": (  # ho proceduto all'analisi, sono proceduto lentamente
        "proceed",
        {"avere": "for carrying on with something", "essere": "for moving forward or how things go"},
    ),
    "passare": ("pass", _OBJECT),  # ho passato l'esame, il tempo è passato
    "penetrare": ("penetrate", _OBJECT),
    "risalire": ("go back up", _OBJECT),
    "salire": ("go up", _OBJECT),  # ho salito le scale, sono salito in camera
    "scendere": ("go down", _OBJECT),
    "correre": ("run", _MOVEMENT),  # ho corso un'ora, sono corso a casa
    "saltare": ("jump", _MOVEMENT),
    "volare": ("fly", _MOVEMENT),
    "dovere": ("have to", _MODAL),
    "potere": ("be able to", _MODAL),
    "volere": ("want", _MODAL),
}
#: Said with either auxiliary, no difference: è piovuto, ha piovuto; ho vissuto a Roma,
#: sono vissuto a Roma.
_EITHER = {"appartenere", "atterrare", "durare", "grandinare", "nevicare", "piovere", "vivere"}


def auxiliary_label(lx, sense) -> str | None:
    """The auxiliary on an infinitive's card: the one of the meaning taught (as in its
    passato prossimo cards), and the other one too when that meaning also takes it."""
    aux = usage(lx, sense).get("auxiliary") or _stored(lx, "forms_json").get("auxiliary")
    if aux not in ("avere", "essere"):
        return "avere / essere" if aux == "both" else None
    other = "essere" if aux == "avere" else "avere"
    if lx["lemma"] in _EITHER:
        return f"{aux} or {other}"
    english, when = _BOTH_AUXILIARIES.get(lx["lemma"], ("", {}))
    if not when or not sense or not re.search(rf"\b{english}\b", normal(sense["prompt"])):
        return aux
    return f"{aux} {when[aux]}, {other} {when[other]}"


_ALL_PERSONS = {"io", "tu", "lui_lei", "noi", "voi", "loro"}


def person_allowed(persons, person) -> bool:
    """``persons`` restricts a meaning to some subjects; empty or all six = any.

    Formal ``Lei`` (imperative) uses the third-person singular, so it follows
    ``lui_lei``: a list of the six ordinary persons does not exclude it.
    """
    allowed = set(persons or ())
    if not allowed or _ALL_PERSONS <= allowed:
        return True
    return person in allowed or (person == "Lei" and "lui_lei" in allowed)


def form_exclusion(lemma, rules, tense, person):
    """Why a (tense, person) form doesn't suit a meaning's usage rules, or None."""
    if not person_allowed(rules.get("persons"), person):
        return "Person is not used with the selected meaning"
    if tense == "imperativo" and (rules.get("no_imperative") or lemma in {"dovere", "potere"}):
        return "No ordinary imperative exercise for this meaning"
    return None


def exclusion(lx, sense, tense, person):
    return form_exclusion(lx["lemma"], usage(lx, sense), tense, person)


def form_suffix(sense):
    # Keep historical keys for the original meaning only. New meanings must not
    # rewrite an old conjugation/noun drill's study history.
    return f":sense-{sense['idx']}" if sense and sense["idx"] else ""


def noun_variant(lx, sense, plural=False):
    f = features(sense)
    info = json.loads(lx["forms_json"] or "{}")
    variants = info.get("noun_forms", [])
    if not plural:
        return (lx["lemma"], f.get("singular_gender") or lx["gender"], sense["prompt"])
    word = f.get("plural") or lx["plural"]
    english = lx["english_plural"] or f.get("english_plural")  # the word's own is the corrected one
    gender = f.get("plural_gender")
    if not gender:
        matches = [v for v in variants if v.get("number") == "plural" and v.get("form") == word]
        genders = {v.get("gender") for v in matches if v.get("gender")}
        if len(genders) == 1:
            gender = genders.pop()
        elif len(genders) > 1 or len({v.get("form") for v in variants if v.get("number") == "plural"}) > 1:
            return None  # a sense must select among distinct plurals
        else:
            gender = lx["gender"]
    # Common gender-changing plurals cannot inherit the singular masculine.
    if word in {"braccia", "uova", "dita", "ginocchia", "labbra", "ossa", "mura", "lenzuola"}:
        gender = "feminine"
    if not word or not english or gender not in {"masculine", "feminine"}:
        return None
    if len({v.get("form") for v in variants if v.get("number") == "plural"}) > 1 and not f.get("plural"):
        return None
    return (word, gender, english)


def phrase_variant(lx, sense, plural=False):
    """``noun_variant`` for a noun phrase, which needs less: the Italian only has
    to be natural. A noun for either sex uses its masculine (il mio giudice), a
    loanword keeps its form (i miei manager), and English without a plural of its
    own repeats the word (nelle ricerche = in the research)."""
    row = dict(lx)
    either = "both" in (row["gender"], features(sense).get("singular_gender"))
    if either:
        row["gender"] = "masculine"
        info = json.loads(row["forms_json"] or "{}")
        row["forms_json"] = json.dumps(info | {"noun_forms": []})
        row["plural"] = (row["plural"] or "").split(" / ")[0]
    if plural:
        row["plural"] = row["plural"] or row["lemma"]
        row["english_plural"] = row["english_plural"] or sense["prompt"]
    found = noun_variant(row, sense, plural)
    if found and either:
        gender = "masculine" if found[1] == "both" else found[1]
        return (found[0].split(" / ")[0], gender, found[2])  # turisti / turiste
    return found


def note_hold(conn, key, context=None):
    """Reason a drill isn't published: it is removed from Anki automatically.

    Covers verb forms unsuitable for the meaning and noun-phrase plurals whose
    gender or form is ambiguous. Generation data and reasons stay stored.
    """
    if key.startswith("nphrase:"):
        parts = key.split(":")
        if len(parts) >= 4 and parts[3] == "plural":
            sense = context.senses.get(parts[1]) if context else primary(conn, parts[1])
            lx = (
                context.roots.get(parts[1])
                if context
                else conn.execute("SELECT * FROM lexemes WHERE id=?", (parts[1],)).fetchone()
            )
            if (
                sense
                and lx
                and ":".join(parts[4:]) == form_suffix(sense).lstrip(":")
                and not phrase_variant(lx, sense, plural=True)
            ):
                return "Choose a meaning-specific plural and gender before publishing this drill"
        return None
    if not key.startswith("form:"):
        return None
    parts = key.split(":")
    if len(parts) < 4:
        return None
    _, lid, tense, person, *suffix = parts
    sense = context.senses.get(lid) if context else primary(conn, lid)
    if not sense or ":".join(suffix) != form_suffix(sense).lstrip(":"):
        return None
    lx = (
        context.roots.get(lid)
        if context
        else conn.execute("SELECT * FROM lexemes WHERE id=?", (lid,)).fetchone()
    )
    reason = exclusion(lx, sense, tense, person)
    if reason:
        return reason
    if context:
        return context.exclusions.get((lid, sense["source_id"]), {}).get((tense, person))
    row = conn.execute(
        "SELECT reason FROM form_exclusions WHERE lexeme_id=? AND tense=? AND person=? AND source_id=?",
        (lid, tense, person, sense["source_id"]),
    ).fetchone()
    return row[0] if row else None
