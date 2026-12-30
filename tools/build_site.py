"""Export the public decks and the data for the Italian Anki decks pages.

Run with the project dev dependencies after refreshing notes and exports.
Regenerate public content in a private snapshot, render the matching samples
and verify all packages before replacing either directory. Only list sources
with public=true participate. Personal mistakes and mnemonics are excluded.
Set CAMERONENGINEER_SITE to select the website checkout.
"""

from __future__ import annotations

import datetime
from contextlib import closing
import shutil
import html
from flashcards.coverage import labels, grammar_errors
from flashcards.model import FIELDS, MODEL_NAME
from flashcards import paths, notes
from flashcards.commands.share import website_snapshot, export_decks
import json
import os
import re
import sqlite3
import hashlib
import unicodedata
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DECKS_DIR = ROOT / "decks"
DIST_DIR = ROOT / "dist" / "decks"
WEBSITE_DIR = Path(os.environ.get("CAMERONENGINEER_SITE", ROOT.parent / "cameronengineer-site"))
EXPORT_DIR = WEBSITE_DIR / "content" / "italian"
# The textbook list is purged: its deck is never published and its tag never ships.
PRIVATE_DECKS = {"italian_core_tutto_bene"}
PRIVATE_TAGS = {"list::tutto-bene"}
# Published under another name, which is also the deck page's address: never change one.
PUBLIC_NAMES = {
    "italian_sostantivi": "italian_common_nouns",
    "italian_verbi_infinito": "italian_common_verbs",
    "italian_aggettivi": "italian_common_adjectives",
    "italian_avverbi": "italian_common_adverbs",
}

# Real cards shown on the page: (deck file stem, Italian field).
SAMPLES = [
    ("italian_cils_a1", "il caffè"),
    ("italian_verbs_learning_presente", "vedo"),
    ("italian_noun_phrases", "il loro mondo"),
    ("italian_basics_numbers", "undici"),
    ("italian_cils_a2", "la fine"),
    ("italian_cils_b1", "il passaggio"),
    ("italian_cils_b2", "vestirsi"),
    ("italian_cognates", "possibile"),
    ("italian_core_fluent_forever_625", "il cane"),
    ("italian_frequency", "la grazia"),
    ("italian_common_nouns", "la notte"),
    ("italian_common_verbs", "dormire"),
    ("italian_common_adjectives", "felice"),
    ("italian_common_adverbs", "spesso"),
    ("italian_verbs_more_tenses_condizionale_passato", "avremmo visto"),
    ("italian_verbs_more_tenses_condizionale_presente", "vedrebbe"),
    ("italian_verbs_more_tenses_imperativo_con_noi", "pensiamo"),
    ("italian_verbs_more_tenses_imperativo_con_voi", "chiedete"),
    ("italian_verbs_learning_futuro_semplice", "vedrai"),
    ("italian_verbs_learning_imperativo_con_lei", "pensi"),
    ("italian_verbs_learning_imperativo_con_tu", "chiedi"),
    ("italian_verbs_learning_imperfetto", "vedevamo"),
    ("italian_verbs_learning_passato_prossimo", "hanno visto"),
    ("italian_verbs_learning_presente_progressivo", "stiamo vedendo"),
]
SAMPLE_KEYS = {
    "italian_cils_a1": "vocab:739f75f36f68fb786ad9e294a3ba0963:0@cils-a1",
    "italian_verbs_learning_presente": "form:06d6511c55a1a65ed5fc526455784d59:presente:io",
    "italian_noun_phrases": "nphrase:6ff75e8a42c8b7e5f06b23c785cd0a5d:poss-loro:singular",
    "italian_basics_numbers": "vocab:1158c152f80ce01e7a6ebce11f3b8043:0@numbers",
    "italian_cils_a2": "vocab:9b9cc1535d4fa8bb5985b2f75dfff121:0@cils-a2",
    "italian_cils_b1": "vocab:c16402329013f16c6fc00a8d9f5a2dcc:0",
    "italian_cils_b2": "vocab:8db84010f02252672481155acb47dafd:0@cils-b2",
    "italian_cognates": "cognate:701f9a66b85eb3e76c494b86b80ca6c1",
    "italian_core_fluent_forever_625": "vocab:d15c73ddf49325ea04be908b5a78684b:0@fluent-forever",
    "italian_frequency": "vocab:215749d735c1c0c1d097e5c2af603996:0@frequency-all",
    "italian_common_nouns": "vocab:f26fec6a683a7360e3b79a19cffbe075:0@frequency",
    "italian_common_verbs": "vocab:51967ac35863b8e5b179da2de41201fd:0@frequency",
    "italian_common_adjectives": "vocab:472158c78c107a8ab7c286a48a649a31:0@frequency",
    "italian_common_adverbs": "vocab:47ca848efb1c683fd4e213fb277960fe:0@frequency",
    "italian_verbs_more_tenses_condizionale_passato": "form:06d6511c55a1a65ed5fc526455784d59:condizionale_passato:noi",
    "italian_verbs_more_tenses_condizionale_presente": "form:06d6511c55a1a65ed5fc526455784d59:condizionale_presente:lui_lei",
    "italian_verbs_more_tenses_imperativo_con_noi": "form:a6804a488a6b032c0e49158c98b9d5fe:imperativo:noi",
    "italian_verbs_more_tenses_imperativo_con_voi": "form:f0031ae79fe95b43fb7681488f9ad817:imperativo:voi",
    "italian_verbs_learning_futuro_semplice": "form:06d6511c55a1a65ed5fc526455784d59:futuro_semplice:tu",
    "italian_verbs_learning_imperativo_con_lei": "form:a6804a488a6b032c0e49158c98b9d5fe:imperativo:Lei",
    "italian_verbs_learning_imperativo_con_tu": "form:f0031ae79fe95b43fb7681488f9ad817:imperativo:tu",
    "italian_verbs_learning_imperfetto": "form:06d6511c55a1a65ed5fc526455784d59:imperfetto:noi",
    "italian_verbs_learning_passato_prossimo": "form:06d6511c55a1a65ed5fc526455784d59:passato_prossimo:loro",
    "italian_verbs_learning_presente_progressivo": "form:06d6511c55a1a65ed5fc526455784d59:presente_progressivo:noi",
}


def package_notes(db):
    """Read the model referenced by each note. Field order is package-specific."""
    models = json.loads(db.execute("SELECT models FROM col").fetchone()[0])
    names = {}
    for mid, model in models.items():
        fields = [field["name"] for field in sorted(model["flds"], key=lambda f: f["ord"])]
        if model["name"] != MODEL_NAME or set(fields) != set(FIELDS) or len(fields) != len(FIELDS):
            raise ValueError(f"Missing or duplicate v4 fields in model {mid}")
        names[mid] = fields
    seen = set()
    for mid, raw, tags in db.execute("SELECT mid,flds,tags FROM notes ORDER BY sfld,id"):
        row = dict(zip(names[str(mid)], raw.split("\x1f"), strict=True))
        if not row["Key"] or row["Key"] in seen:
            raise ValueError(f"Duplicate or empty key: {row['Key']}")
        seen.add(row["Key"])
        yield row, tags.split()


def validate_package(db, media):
    from collections import Counter

    expected = Counter()
    refs = set()
    for row, tags in package_notes(db):
        key = row["Key"]
        if key.startswith("mistake:") or "💡" in row["Note"] or set(tags) & PRIVATE_TAGS:
            raise ValueError(f"Private content: {key}")
        if errors := list(grammar_errors(row)):
            raise ValueError(f"{key}: {errors}")
        for ordinal, direction in enumerate(("Recognition", "Production")):
            expected[ordinal] += int(row[direction] == "1")
        refs.update(
            a or b for a, b in re.findall(r'<img src="([^"]+)"|\[sound:([^\]]+)\]', " ".join(row.values()))
        )
    if refs != set(media) or not refs:
        raise ValueError(f"Media mismatch: {sorted(refs ^ set(media))[:4]}")
    if Counter(dict(db.execute("SELECT ord,count(*) FROM cards GROUP BY ord"))) != expected:
        raise ValueError("Card counts do not match enabled directions")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sanitise(src: Path, dst: Path, verified=None) -> dict:
    """Write a public copy of ``src`` to ``dst``; return its counts."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        with zipfile.ZipFile(src) as z:
            z.extractall(tmp)
        db = sqlite3.connect(tmp / "collection.anki2")
        import miniaudio

        inventory = json.loads((tmp / "media").read_text())
        validate_package(db, inventory.values())
        if verified is None:
            verified = set()
        for index, name in inventory.items():
            if not index.isdigit() or Path(name).name != name:
                raise ValueError("Invalid media map")
            if name.endswith(".mp3"):
                raw = (tmp / index).read_bytes()
                digest = hashlib.sha256(raw).digest()
                if digest not in verified:
                    if not miniaudio.mp3_read_s16(raw).samples:
                        raise ValueError(f"Empty audio in {name}")
                    verified.add(digest)
        rows = db.execute("SELECT id, flds, tags FROM notes").fetchall()
        for nid, _flds, tags in rows:
            kept = " ".join(t for t in tags.split() if t not in PRIVATE_TAGS)
            db.execute("UPDATE notes SET tags=? WHERE id=?", (f" {kept} ", nid))
        db.execute("UPDATE cards SET queue=0 WHERE queue=-1")
        counts = {
            "notes": db.execute("SELECT count(*) FROM notes").fetchone()[0],
            "cards": db.execute("SELECT count(*) FROM cards").fetchone()[0],
            "tutto_left": db.execute("SELECT count(*) FROM notes WHERE tags LIKE '%tutto%'").fetchone()[0],
        }
        db.commit()
        db.close()
        # Re-zip: Anki wants the collection and media map first, media files numbered.
        dst.parent.mkdir(parents=True, exist_ok=True)
        part = dst.with_suffix(".apkg.tmp")
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as out:
            for f in sorted(
                tmp.iterdir(), key=lambda p: (p.name not in ("collection.anki2", "media"), p.name)
            ):
                out.write(
                    f, f.name, compress_type=zipfile.ZIP_STORED if f.name.isdigit() else zipfile.ZIP_DEFLATED
                )
        part.replace(dst)
    return counts


def _samples(public: dict[str, Path], directory=None) -> list[dict]:
    """Copy the sample cards' fields, picture and recording into the website's samples/."""

    out_dir = (directory or EXPORT_DIR) / "samples"
    out_dir.mkdir(parents=True, exist_ok=True)
    found = []
    for stem, italian in SAMPLES:
        with zipfile.ZipFile(public[stem]) as z, tempfile.TemporaryDirectory() as tmp:
            media = {v: k for k, v in json.loads(z.read("media")).items()}
            z.extract("collection.anki2", tmp)
            db = sqlite3.connect(Path(tmp) / "collection.anki2")
            matches = [r for r, _ in package_notes(db) if r["Key"] == SAMPLE_KEYS[stem]]
            if len(matches) != 1:
                raise ValueError(f"Expected one sample for {stem}")
            for row in matches:
                if html.unescape(row["Italian"]) != italian:
                    raise ValueError(f"Sample identity changed for {stem}")
                ascii_name = (
                    unicodedata.normalize("NFKD", html.unescape(italian)).encode("ascii", "ignore").decode()
                )
                slug = re.sub(r"\W+", "-", ascii_name).strip("-")
                if any(sample["slug"] == slug for sample in found):
                    raise ValueError(f"Duplicate sample slug {slug}")
                img = re.search(r'src="([^"]+)"', row["Image"]).group(1)
                snd = re.search(r"\[sound:([^\]]+)\]", row["Audio"]).group(1)
                (out_dir / f"{slug}.jpg").write_bytes(z.read(media[img]))
                (out_dir / f"{slug}.mp3").write_bytes(z.read(media[snd]))
                ex = re.search(
                    r"<i>(.*?)</i><br><span class=\"literal\">(.*?)</span><br><span class=\"src\">(.*?)</span>",
                    row["Example"],
                )
                pairs = [{"kind": k, "value": v} for k, v in labels(row)]
                pills = [pair["value"] for pair in pairs]
                found.append(
                    {
                        "slug": slug,
                        "deck": stem,
                        "recognition": row["Recognition"] == "1",
                        "production": row["Production"] == "1",
                        "pills": pills,
                        "labels": pairs,
                        "key": row["Key"],
                        "media": {ext: sha256_file(out_dir / f"{slug}.{ext}") for ext in ("mp3", "jpg")},
                        "caution": _plain(row["Caution"]),
                        "example": [html.unescape(re.sub(r"<[^>]+>", "", x)) for x in ex.groups()]
                        if ex
                        else [],
                        **{
                            k.lower(): _plain(row[k])
                            for k in (
                                "Italian",
                                "English",
                                "Hint",
                                "Details",
                                "Forms",
                                "IPA",
                                "Note",
                                "Fact",
                                "FactTitle",
                            )
                        },
                    }
                )
                break
            else:
                raise SystemExit(f"sample not found: {italian!r} in {stem}")
            db.close()
    return found


# Where the .apkg files are hosted (GitHub release assets — too big for git).
REPO = "cameronengineer/italian-flashcards"
RELEASE_TAG = "decks"
DOWNLOAD_BASE = f"https://github.com/{REPO}/releases/download/{RELEASE_TAG}/"

# (title, blurb, [(deck file stem, name, one-line description)])
GROUPS = [
    (
        "start",
        "Everyday vocabulary",
        "Two collections of everyday words and numbers.",
        [
            ("italian_core_fluent_forever_625", "Fluent Forever 625", "Family, food, home, body and time."),
            (
                "italian_basics_numbers",
                "Numbers",
                "Practice with easily confused numbers, including the teens and tens.",
            ),
        ],
    ),
    (
        "levels",
        "Words by level",
        "Based on the CILS exam levels. The lists overlap substantially. Choose the level closest to your studies.",
        [
            (
                "italian_cils_a1",
                "Level A1 · Beginner",
                "{new_a1} words for shopping, family, food and getting around.",
            ),
            (
                "italian_cils_a2",
                "Level A2 · Elementary",
                "Everyday conversation: work, travel, health, plans. {new_a2} new entries beyond A1.",
            ),
            (
                "italian_cils_b1",
                "Level B1 · Intermediate",
                "Situations, stories and opinions. {new_b1} new entries beyond A1 and A2.",
            ),
            (
                "italian_cils_b2",
                "Level B2 · Upper-intermediate",
                "Vocabulary for films, news and discussion. {new_b2} new entries beyond A1 to B1.",
            ),
        ],
    ),
    (
        "common",
        "Frequent words",
        "Chosen by how often they appear in film and TV dialogue. The first deck contains the other four, so take that one or just the parts you want.",
        [
            (
                "italian_frequency",
                "Most common words",
                "Nouns, verbs, adjectives and adverbs from the SUBTLEX-IT frequency list, all in one deck.",
            ),
            (
                "italian_common_nouns",
                "Most common nouns",
                "Practise gender and common plurals with nouns such as la notte (night).",
            ),
            (
                "italian_common_verbs",
                "Most common verbs",
                "Verbs in the infinitive: dormire (to sleep). The tense decks below practise their forms.",
            ),
            (
                "italian_common_adjectives",
                "Most common adjectives",
                "With their masculine, feminine and plural forms: felice (happy).",
            ),
            (
                "italian_common_adverbs",
                "Most common adverbs",
                "Small words that turn up everywhere: spesso (often).",
            ),
        ],
    ),
    (
        "verbs",
        "Verbs, one tense at a time",
        "Each card is one verb form, like “we will eat” → mangeremo.",
        [
            ("italian_verbs_learning_presente", "Presente", "Present indicative: mangio (I eat)."),
            (
                "italian_verbs_learning_passato_prossimo",
                "Passato prossimo",
                "Compound past: ho mangiato (I ate / I have eaten).",
            ),
            (
                "italian_verbs_learning_imperfetto",
                "Imperfetto",
                "Imperfect: mangiavo (I used to eat / I was eating).",
            ),
            (
                "italian_verbs_learning_futuro_semplice",
                "Futuro semplice",
                "Simple future: mangerò (I will eat).",
            ),
            (
                "italian_verbs_learning_presente_progressivo",
                "Presente progressivo",
                "Present progressive: sto mangiando (I am eating).",
            ),
            (
                "italian_verbs_learning_imperativo_con_tu",
                "Imperativo · tu",
                "Informal singular imperative: mangia! (eat!).",
            ),
            (
                "italian_verbs_learning_imperativo_con_lei",
                "Imperativo · Lei",
                "Formal singular imperative: si sieda (please sit down).",
            ),
            (
                "italian_verbs_more_tenses_condizionale_presente",
                "Condizionale presente",
                "Present conditional: mangerei (I would eat).",
            ),
            (
                "italian_verbs_more_tenses_condizionale_passato",
                "Condizionale passato",
                "Past conditional: avrei mangiato (I would have eaten).",
            ),
            (
                "italian_verbs_more_tenses_imperativo_con_noi",
                "Imperativo · noi",
                "First-person plural imperative: mangiamo! (let’s eat!).",
            ),
            (
                "italian_verbs_more_tenses_imperativo_con_voi",
                "Imperativo · voi",
                "Plural imperative: mangiate! (eat!).",
            ),
        ],
    ),
    (
        "extras",
        "Extra practice",
        "Small decks for common stumbling blocks.",
        [
            (
                "italian_noun_phrases",
                "Noun phrases",
                "Articles, prepositions and possessives with Italian nouns: il, la, un, del, nel, mio… English → Italian.",
            ),
            ("italian_cognates", "Cognates", "Related Italian and English words: generoso = generous."),
        ],
    ),
]


_WORD_DECKS = [
    "italian_basics_numbers",
    "italian_cils_a1",
    "italian_cils_a2",
    "italian_cils_b1",
    "italian_cils_b2",
    "italian_core_fluent_forever_625",
    "italian_frequency",
]
_CILS = ["a1", "a2", "b1", "b2"]


def _stats(public: dict[str, Path]) -> dict:
    """Distinct words, CILS words new at each level, notes that have a fun fact.

    Every list keeps its own copy of a word, so deck totals overcount: the CILS
    levels overlap, and common words recur across decks.
    """

    words: set[str] = set()
    new_at: dict[str, int] = {}
    facts = total = 0
    for stem in _WORD_DECKS:
        level = stem.rsplit("_", 1)[-1] if stem.startswith("italian_cils_") else None
        with zipfile.ZipFile(public[stem]) as z, tempfile.TemporaryDirectory() as tmp:
            z.extract("collection.anki2", tmp)
            db = sqlite3.connect(Path(tmp) / "collection.anki2")
            lower = {f"list::cils-{x}" for x in _CILS[: _CILS.index(level)]} if level else None
            new = 0
            for row, tags in package_notes(db):
                words.add(html.unescape(row["Italian"]))
                total += 1
                facts += bool(row["Fact"])
                if lower is not None and not lower & set(tags):
                    new += 1
            db.close()
        if lower is not None:
            new_at[level] = new
    return {"words": len(words), "new_at": new_at, "fact_share": facts / total}


def _plain(value: str) -> str:

    # Preserve block boundaries in caution boxes and multi-line notes.
    value = re.sub(r"</div>\s*<div[^>]*>|<br\s*/?>", " · ", value)
    return html.unescape(re.sub(r"<[^>]+>", "", value.replace("</span><b>", " </span><b>"))).strip()


def _spread(rows: list, k: int) -> list:
    """``k`` rows evenly spaced through ``rows`` (all of them if there are fewer)."""
    if len(rows) <= k:
        return list(rows)
    return [rows[round(i * (len(rows) - 1) / (k - 1))] for i in range(k)]


# Conjugations shown in full on each tense page, if the deck has them.
_SHOWN_VERBS = ("vedere", "parlare")
_PERSONS = ("I ", "y'all ", "you ", "he/she ", "we ", "they ")
_PERSON_ORDER = ("I ", "you ", "he/she ", "we ", "y'all ", "they ")


def _person(english: str) -> int:
    for prefix in _PERSONS:
        if english.startswith(prefix):
            return _PERSON_ORDER.index(prefix)
    return len(_PERSON_ORDER)


def _preview(path: Path, stem: str | None = None) -> dict:
    """Source-derived text for the public deck guide.

    ``preview`` is a spread of the deck's words (for a CILS level, only the
    words new at that level); verb decks add ``verbs`` (every infinitive, with
    the form when the deck has one form per verb) and ``conjugations``.
    """
    stem = stem or path.stem
    with zipfile.ZipFile(path) as archive, tempfile.TemporaryDirectory() as folder:
        archive.extract("collection.anki2", folder)
        db = sqlite3.connect(Path(folder) / "collection.anki2")
        try:
            rows = list(package_notes(db))
        finally:
            db.close()
    out: dict = {}
    if stem.startswith("italian_cils_"):
        level = stem.rsplit("_", 1)[-1]
        lower = {f"list::cils-{x}" for x in _CILS[: _CILS.index(level)]}
        rows = [(f, tags) for f, tags in rows if not lower & set(tags)]
    if not stem.startswith("italian_verbs_"):
        out["preview"] = [
            {"italian": _plain(f["Italian"]), "english": _plain(f["English"])} for f, _t in _spread(rows, 40)
        ]
        return out
    out["preview"] = [
        {"italian": _plain(f["Italian"]), "english": _plain(f["English"])} for f, _t in _spread(rows, 12)
    ]
    by_verb: dict[str, list] = {}
    for f, tags in rows:
        verb = next((t.removeprefix("verb::") for t in tags if t.startswith("verb::")), None)
        if verb:
            by_verb.setdefault(verb, []).append(f)
    verbs = []
    for verb in sorted(by_verb):
        forms = by_verb[verb]
        meaning = _plain(forms[0]["Details"]).partition(" — ")[2]
        entry = {"infinitive": verb, "english": meaning}
        if len(forms) == 1:
            entry |= {"form": _plain(forms[0]["Italian"]), "prompt": _plain(forms[0]["English"])}
        verbs.append(entry)
    out["verbs"] = verbs
    out["conjugations"] = {
        verb: [
            {"italian": _plain(f["Italian"]), "english": _plain(f["English"])}
            for f in sorted(
                by_verb[verb],
                key=lambda f: (
                    ("io", "tu", "lui_lei", "noi", "voi", "loro", "Lei").index(f["Key"].split(":")[3]),
                    _plain(f["Italian"]),
                ),
            )
        ]
        for verb in _SHOWN_VERBS
        if len(by_verb.get(verb, [])) >= 5
    }
    return out


def public_stem(stem: str) -> str:
    """The name a deck is published under: the one the site already links to."""
    if stem in PUBLIC_NAMES:
        return PUBLIC_NAMES[stem]
    listed = {s for _gid, _title, _blurb, items in GROUPS for s, _name, _desc in items}
    more = stem.replace("_dormant_", "_more_tenses_").replace("_learning_", "_more_tenses_")
    return more if more in listed or "_dormant_" in stem else stem


def current_packages(directory=None, *, generation=None, expected=None) -> list[Path]:
    """The deck files the last run wrote; anything else in decks/ is out of date."""
    directory = directory or DECKS_DIR
    try:
        manifest = json.loads((directory / ".exports.json").read_text(encoding="utf-8"))
    except OSError:
        raise SystemExit("decks/.exports.json is missing: run ./run.sh first") from None
    if not isinstance(manifest, dict) or expected is not None and set(manifest) != set(expected):
        raise ValueError("Incomplete package manifest")
    files = [directory / entry["filename"] for entry in manifest.values()]
    if any(f.parent != directory or f.suffix != ".apkg" or f.is_symlink() for f in files) or len(
        set(files)
    ) != len(files):
        raise ValueError("Unsafe or duplicate package name")
    if generation is not None:
        for path, entry in zip(files, manifest.values(), strict=True):
            if (
                not entry.get("complete")
                or entry.get("generation") != generation
                or entry.get("sha256") != sha256_file(path)
            ):
                raise ValueError(f"Stale or incomplete package {path.name}")
    if gone := sorted(f.name for f in files if not f.is_file()):
        raise SystemExit(f"decks/ is missing {', '.join(gone)}: run ./run.sh first")
    for old in sorted(set(directory.glob("*.apkg")) - set(files)):
        print(f"  skip   {old.name} (not a current deck)")
    return sorted(files)


def coverage(stems) -> tuple[list[str], list[str]]:
    """(decks the page lists but decks/ doesn't have, decks built but not on the page)."""
    listed = {stem for _gid, _title, _blurb, items in GROUPS for stem, _name, _desc in items}
    return sorted(listed - set(stems)), sorted(set(stems) - listed)


def export_groups() -> list[dict]:
    """GROUPS as JSON for the website: which decks it lists, in order, with their copy."""
    return [
        {
            "id": gid,
            "title": title,
            "blurb": blurb,
            "decks": [{"stem": stem, "name": name, "description": desc} for stem, name, desc in items],
        }
        for gid, title, blurb, items in GROUPS
    ]


def render(packages, dist, content):
    stems = [public_stem(p.stem) for p in packages]
    if (
        len(set(stems)) != len(stems)
        or any(coverage(stems))
        or set(stems) != set(SAMPLE_KEYS)
        or sorted(stems) != sorted(stem for stem, _ in SAMPLES)
    ):
        raise ValueError(f"Invalid public package or sample set: {coverage(stems)}")
    verified = set()
    decks = {}
    for src in packages:
        if src.stem in PRIVATE_DECKS:
            print(f"  skip   {src.name} (private source)")
            continue
        dst = dist / f"{public_stem(src.stem)}.apkg"
        if dst.stem in decks:
            raise SystemExit(f"two decks would be published as {dst.name}")
        counts = _sanitise(src, dst, verified)
        if counts["tutto_left"]:
            raise SystemExit(f"{dst.name}: Tutto bene tag left after sanitising")
        decks[dst.stem] = {
            "file": dst.name,
            "bytes": dst.stat().st_size,
            "sha256": sha256_file(dst),
            **_preview(dst),
            **counts,
        }
        print(f"  ok     {dst.name:58} {counts['notes']:>5} notes  {dst.stat().st_size / 1e6:5.1f} MB")
    public = {stem: dist / info["file"] for stem, info in decks.items()}
    samples = _samples(public, content)
    today = datetime.date.today()
    data = {
        "schema": 2,
        "generated": today.isoformat(),
        "generated_label": today.strftime("%B %Y"),
        "download_base": DOWNLOAD_BASE,
        "groups": export_groups(),
        "decks": decks,
        "samples": samples,
        "stats": _stats(public),
    }
    data["stats"]["verb_forms"] = sum(
        d["notes"] for stem, d in decks.items() if stem.startswith("italian_verbs_")
    )
    (content / "site_data.json").write_text(
        json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return data


def promote(pairs):
    backups = []
    try:
        for staged, live in pairs:
            if live.is_symlink():
                raise ValueError(f"Refusing symlink {live}")
            old = staged.with_name(staged.name + ".previous")
            if live.exists():
                live.rename(old)
            backups.append((live, old, staged))
            staged.rename(live)
    except BaseException:
        for live, old, staged in reversed(backups):
            if live.exists():
                live.rename(staged)
            if old.exists():
                old.rename(live)
        raise
    for _, old, _ in backups:
        if old.exists():
            shutil.rmtree(old)


def main() -> int:
    if not (WEBSITE_DIR / "build.py").is_file():
        raise SystemExit("Set CAMERONENGINEER_SITE to the website checkout")
    DIST_DIR.parent.mkdir(parents=True, exist_ok=True)
    EXPORT_DIR.parent.mkdir(parents=True, exist_ok=True)
    with (
        closing(sqlite3.connect(paths.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)) as source,
        tempfile.TemporaryDirectory(dir=DIST_DIR.parent) as build,
        tempfile.TemporaryDirectory(dir=EXPORT_DIR.parent) as web,
    ):
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        expected = {r[0] for r in source.execute("SELECT DISTINCT deck FROM v4_notes WHERE ready=1")}
        current_packages(generation=notes.signature(source), expected=expected)
        with closing(website_snapshot(source)) as conn:
            personal = Path(build) / "packages"
            result = export_decks(conn, directory=personal)
            if result["missing_media"]:
                raise ValueError("Missing public media")
            packages = current_packages(personal, generation=notes.signature(conn))
            dist = Path(build) / "decks"
            content = Path(web) / "italian"
            render(packages, dist, content)
            from tools.verify_release import verify

            verify(dist, content)
            promote([(dist, DIST_DIR), (content, EXPORT_DIR)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
