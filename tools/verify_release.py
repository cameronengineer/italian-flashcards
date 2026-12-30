"""Read back a finished website export. No credentials, collection or provider calls."""

import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import zipfile

import genanki

from tools.build_site import coverage, package_notes, sha256_file, validate_package, SAMPLE_KEYS
from flashcards.model import CSS, TEMPLATES, MODEL_NAME


def inspect(path, *, legacy=False):
    with zipfile.ZipFile(path) as archive, closing(sqlite3.connect(":memory:")) as db:
        if bad := archive.testzip():
            raise ValueError(f"{path.name}: bad ZIP entry {bad}")
        db.deserialize(archive.read("collection.anki2"))
        inventory = json.loads(archive.read("media"))
        if set(archive.namelist()) != {"collection.anki2", "media", *inventory}:
            raise ValueError("Unexpected ZIP contents")
        if not legacy:
            validate_package(db, inventory.values())
        models = json.loads(db.execute("SELECT models FROM col").fetchone()[0])
        for model in models.values():
            if not legacy and model.get("css") != CSS:
                raise ValueError("Package style differs from the current v4 model")
            if model["name"] != MODEL_NAME or [(t["name"], t["qfmt"], t["afmt"]) for t in model["tmpls"]] != [
                (t["Name"], t["Front"], t["Back"]) for t in TEMPLATES
            ]:
                raise ValueError("Template mismatch")
        cards = {}
        for guid, ordinal, queue in db.execute(
            "SELECT n.guid,c.ord,c.queue FROM notes n JOIN cards c ON n.id=c.nid"
        ):
            if queue != 0 or ordinal in cards.setdefault(guid, set()):
                raise ValueError("Unexpected public card state")
            cards[guid].add(ordinal)
        result = {}
        for fields, tags in package_notes(db):
            key = fields["Key"]
            guid = genanki.guid_for(key)
            expected = {i for i, d in enumerate(("Recognition", "Production")) if fields[d]}
            if cards.get(guid) != expected:
                raise ValueError(f"Wrong identity or direction for {key}")
            result[key] = (fields, set(tags))
        return result


def verify(folder, content, previous=None):
    data = json.loads((content / "site_data.json").read_text())
    decks = data["decks"]
    if any(coverage(decks)) or set(decks) != {f.stem for f in folder.glob("*.apkg")}:
        raise ValueError("Unexpected release set")
    samples = {s["deck"]: s for s in data["samples"]}
    if len(samples) != len(data["samples"]) or set(samples) != set(decks):
        raise ValueError("Invalid samples")
    keys = set()
    summary = Counter()
    for stem, info in decks.items():
        path = folder / (stem + ".apkg")
        if (
            info["file"] != path.name
            or path.stat().st_size != info["bytes"]
            or sha256_file(path) != info["sha256"]
        ):
            raise ValueError(f"Wrong package bytes for {stem}")
        notes = inspect(path)
        n_cards = sum(bool(f[d]) for f, t in notes.values() for d in ("Recognition", "Production"))
        if len(notes) != info["notes"] or n_cards != info["cards"] or keys.intersection(notes):
            raise ValueError(f"Counts or keys disagree for {stem}")
        keys.update(notes)
        summary.update(decks=1, notes=len(notes), cards=n_cards)
        sample = samples[stem]
        if sample["key"] != SAMPLE_KEYS[stem] or sample["key"] not in notes:
            raise ValueError(f"Sample missing from {stem}")
        for ext, digest in sample["media"].items():
            if sha256_file(content / "samples" / (sample["slug"] + "." + ext)) != digest:
                raise ValueError(f"Sample media mismatch for {stem}")
        if previous:
            old = inspect(previous / path.name, legacy=True)
            summary["removed"] += len(old.keys() - notes.keys())
            summary["added"] += len(notes.keys() - old.keys())
            for key in old.keys() & notes.keys():
                a, x = old[key]
                b, y = notes[key]
                summary["tags"] += int(x != y)
                summary["changed"] += int(a != b)
                summary.update(k for k in a if a[k] != b[k])
    return dict(summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("content", type=Path)
    parser.add_argument("--previous", type=Path)
    print(json.dumps(verify(**vars(parser.parse_args())), indent=2))
