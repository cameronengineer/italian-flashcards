"""Small offline v4 and website fixtures. No real profile, secrets or paid work."""

import html
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flashcards import (
    backup,
    cards,
    coverage,
    lists,
    notes,
    overrides,
    planning,
    quality,
    reconcile,
    safe_update,
)
from flashcards.commands import share
from flashcards.model import CSS
from flashcards.ownership import managed_tag
from tests.support import database, lexeme, desired
from tools import build_site


class LabelTests(unittest.TestCase):
    def test_primary_type_survives_exercise_and_register(self):
        fields = cards.present(
            cards.SelectedForm(
                "noun", "l’udienza", "formal", gender="feminine", rule="-enza = -ence · like la presenza"
            )
        )
        self.assertEqual(
            coverage.labels(fields), [("type", "noun"), ("practice", "cognate"), ("register", "formal")]
        )
        self.assertEqual(fields["Details"], "feminine · -enza = -ence · like la presenza")
        self.assertNotIn("feminine", fields["Labels"])
        for template in notes.TEMPLATES:
            self.assertIn("{{Labels}}", template["Front"])
            self.assertNotIn("{{Details}}", template["Front"])
            self.assertIn("{{Details}}", template["Back"])
        self.assertEqual(notes.FIELDS[-3:], ["Source", "Key", "Caution"])

    def test_every_kind_of_label_has_its_own_colours(self):
        # Without them a label takes the card's dark text, unreadable at night.
        for kind in cards.KINDS:
            self.assertRegex(CSS, rf"\.pill\.{kind}\b[^}}]*background-color: #\w+; color: #\w+")

    def test_single_value_escaping_and_elision(self):
        label = cards.render_labels([("type", "noun"), ("register", "A: <B> | C")])
        self.assertNotIn("<B>", label)
        self.assertEqual(coverage.labels({"Labels": label})[-1], ("register", "A: <B> | C"))
        with self.assertRaises(ValueError):
            cards.render_labels([("arbitrary", "no")])
        for word in [" l'acqua", "L’animale", "l&#x27;acqua", " L&rsquo;udienza"]:
            self.assertIn(
                "elided_without_gender", list(coverage.grammar_errors(dict(Italian=word, Labels=label)))
            )
        self.assertFalse(
            list(
                coverage.grammar_errors(
                    dict(Italian="l’ho visto", Labels=cards.render_labels([("type", "verb")]))
                )
            )
        )
        self.assertIn(
            "generic_label",
            list(
                coverage.grammar_errors(
                    dict(Key="vocab:x:0", Labels=cards.render_labels([("type", "core word")]))
                )
            ),
        )

    def test_number_and_displayed_form(self):
        c = database(self)
        lexeme(c, lemma="uovo")
        c.execute(
            "UPDATE lexemes SET display=?,gender='masculine',plural='uova',card_number='plural',english_plural='eggs'",
            ("l'uovo",),
        )
        overrides.save_senses(c, "x", [{"prompt": "egg"}], "human")
        b = notes._Builder(c)
        lx = b.data.roots["x"]
        self.assertEqual(b.shown(lx, "egg"), ("le uova", "egg"))
        self.assertEqual(b.presentation(lx, "le uova", None)["Details"], "feminine plural")
        self.assertEqual(b.presentation(lx, "l'uovo", None, "test")["Details"], "masculine · test")
        self.assertEqual(
            cards.present(cards.SelectedForm("noun", "l’artista", gender="both"))["Details"],
            "masculine / feminine",
        )
        self.assertIn("number", cards.present(cards.SelectedForm("num", "uno"))["Labels"])
        self.assertEqual(
            cards.present(cards.SelectedForm("adj", "possibile", gender="masculine"))["Details"], ""
        )

    def test_validated_row_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "list.csv"
            p.write_text("italian,english\ndue,two\nil cane,dog\n")
            config = Path(tmp) / "lists.toml"
            config.write_text('[[list]]\nid="test"\nkind="csv"\npath="list.csv"\npos_by_word={due="num"}\n')
            with patch.object(lists, "INPUTS_DIR", Path(tmp)):
                self.assertEqual([x.pos for x in lists._read_csv(lists.load(config)[0])], ["num", "noun"])
                config.write_text(config.read_text().replace('"num"', '"banana"'))
                self.assertRaises(ValueError, lists.load, config)


class PublicationTests(unittest.TestCase):
    def test_overlap_and_private_snapshot_through_real_package(self):
        c = database(self)
        lexeme(c, lemma="animale")
        c.execute(
            "UPDATE lexemes SET display=?,gender='masculine',plural='animali',english_plural='animals',key_list='test'",
            ("l'animale",),
        )
        overrides.save_senses(c, "x", [{"prompt": "animal"}], "human")
        c.execute(
            """UPDATE lists SET settings='{"public":true,"type":"core word","image_policy":"disabled"}'"""
        )
        for lid in ("fluent-forever", "frequency", "frequency-all", "private", "movie"):
            cfg = {"public": lid != "private", "examples_only": lid == "movie", "image_policy": "disabled"}
            c.execute(
                "INSERT INTO lists VALUES(?,?,?,?,?)",
                (lid, "csv", lid, "Cam's Decks - Italiano " + lid, json.dumps(cfg)),
            )
            c.execute("INSERT INTO list_items(list_id,lexeme_id,rank) VALUES(?,'x',1)", (lid,))
        c.execute("INSERT INTO mnemonics(key,mnemonic) VALUES('vocab:x:0','private memory')")
        c.execute("INSERT INTO mistakes(id,italian,english) VALUES('bad','privato','private mistake')")
        c.commit()
        with (
            patch.object(notes, "_snd", return_value="[sound:s.mp3]"),
            patch.object(notes, "image_exists", return_value=True),
        ):
            notes.build(c)
            self.assertIn(
                "private memory",
                c.execute("SELECT fields_json FROM v4_notes WHERE key='vocab:x:0'").fetchone()[0],
            )
            public = share.website_snapshot(c)
            self.addCleanup(public.close)
            rows = public.execute("SELECT fields_json,tags FROM v4_notes WHERE card_type='vocab'").fetchall()
            self.assertEqual(len(rows), 4)
            for raw, tags in rows:
                self.assertNotIn("private", raw + tags)
                f = json.loads(raw)
                self.assertEqual(coverage.labels(f), [("type", "noun")])
                self.assertEqual(f["Details"], "masculine · plural: gli animali")
            self.assertEqual(public.execute("SELECT count(*) FROM mistakes").fetchone()[0], 0)
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "s.mp3").write_bytes(b"fake")
                with patch.object(share, "locate", side_effect=lambda name: root / name):
                    share.export_decks(public, directory=root)
                    paths = build_site.current_packages(root, generation=notes.signature(public))
                    self.assertTrue(paths)
                    import zipfile

                    for path in paths:
                        db = sqlite3.connect(":memory:")
                        self.addCleanup(db.close)
                        with zipfile.ZipFile(path) as z:
                            db.deserialize(z.read("collection.anki2"))
                        for fields, tags in build_site.package_notes(db):
                            self.assertNotIn("private", str(fields) + str(tags))
                            self.assertNotIn("💡", fields["Note"])
                            if fields["Key"].startswith("nphrase:"):
                                self.assertIn("masculine", fields["Details"])
                            else:
                                self.assertEqual(html.unescape(fields["Italian"]), "l'animale")
                            self.assertFalse(list(coverage.grammar_errors(fields)))
                    paths[0].write_bytes(b"stale")
                    self.assertRaises(
                        ValueError, build_site.current_packages, root, generation=notes.signature(public)
                    )
        with patch.object(quality, "renderer_version", return_value="next"):
            self.assertFalse(quality.notes_current(c))

    def test_reader_follows_model_fields_and_rejects_duplicates(self):
        c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("create table col(models); create table notes(id,mid,sfld,flds,tags);")
        model = {
            "name": notes.MODEL_NAME,
            "flds": [{"name": k, "ord": i} for i, k in enumerate(reversed(notes.FIELDS))],
        }
        c.execute("INSERT INTO col VALUES(?)", (json.dumps({1: model}),))
        c.execute("INSERT INTO notes VALUES(1,1,'',?,'')", (chr(31).join(reversed(notes.FIELDS)),))
        self.assertEqual(next(build_site.package_notes(c))[0]["Italian"], "Italian")
        model["flds"][0]["name"] = "Labels"
        c.execute("UPDATE col SET models=?", (json.dumps({1: model}),))
        with self.assertRaises(ValueError):
            list(build_site.package_notes(c))

    def test_scrub_detects_equal_length_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f = root / "file"
            f.write_bytes(b"ab")
            backup._copy_new([f], root / "mirror")
            (root / "mirror" / "file").write_bytes(b"cd")
            self.assertEqual(backup._copy_new([f], root / "mirror", scrub=True), (1, 2))


class ProgressTests(unittest.TestCase):
    def test_only_active_matching_recognition_copies(self):
        c = database(self)
        lexeme(c)
        overrides.save_senses(c, "x", [{"prompt": "house"}], "human")
        c.execute("UPDATE senses SET source_id='dictionary:test'")
        desired(c)
        desired(c, key="vocab:x:0@test")
        c.execute(
            "INSERT INTO card_knowledge(key,direction,card_id,state,interval,lapses,reviews,suspended) VALUES('vocab:x:0@test','Recognition',1,'known',30,0,10,0)"
        )
        self.assertEqual(planning.knowledge_policies(c), {"plain": set(), "any": {"x"}, "all": set()})
        c.execute(
            """INSERT INTO metadata VALUES('recognition_sources','{"vocab:x:0@test":"dictionary:test"}')"""
        )
        c.execute("UPDATE senses SET source_id='other'")
        self.assertFalse(planning.known_roots(c))
        c.execute("UPDATE senses SET source_id='dictionary:test'")
        c.execute("DELETE FROM list_items")
        self.assertFalse(planning.known_roots(c))

    def test_update_only_scope_drift_and_idempotency(self):
        old = {"Key": "vocab:x:0", "Labels": "old", "Recognition": "1"}
        target = dict(old, Labels="noun")
        n = reconcile.AnkiNote(
            41, old["Key"], old, ["fc::owned", "personal"], [7], cards_info={7: {"queue": -1, "reps": 31}}
        )
        plan = reconcile.Plan(
            profile="learner", v4={n.key: n}, update=[(n, dict(fields=target, tags=n.tags))]
        )
        baseline = {n.key: (41, safe_update.digest(old), {"fc::owned"})}

        def review():
            return safe_update.review(plan, baseline, profile="learner", allowed={"Labels"})

        self.assertEqual(review()[0].changes, {"Labels": "noun"})
        self.assertTrue(managed_tag("cognate::ale"))
        self.assertFalse(managed_tag("cognate-personal"))
        plan.suspend = [7]
        self.assertRaises(ValueError, review)
        plan.suspend = []
        old["Labels"] = "manual correction"
        self.assertRaises(ValueError, review)
        n.fields = target
        plan.update = []
        self.assertFalse(review())
        self.assertEqual(n.cards_info[7], {"queue": -1, "reps": 31})


class MediaTests(unittest.TestCase):
    def test_corrupt_mp3_and_compression_provenance(self):
        from flashcards import media_inventory, paths

        c = database(self)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "media"
            audio = root / "audio"
            compressed = root / "audio_compressed"
            audio.mkdir(parents=True)
            compressed.mkdir()
            (compressed / "old.64k.mp3").write_bytes(b"invalid audio")
            with (
                patch.object(paths, "MEDIA_DIR", root),
                patch.object(paths, "AUDIO_DIR", audio),
                patch.object(paths, "AUDIO_DIR_COMPRESSED", compressed),
            ):
                result = media_inventory.scan(c, out=Path(tmp) / "inventory.sqlite", decode_audio=True)
                self.assertEqual(result["status"]["invalid"], 1)
                source = json.loads(media_inventory._source(compressed / "old.64k.mp3", {})["metadata"])
                self.assertFalse(source["original_present"])
                self.assertEqual(source["filename_spec"], "64k")
