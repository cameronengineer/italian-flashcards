import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flashcards import lists, lexicon, overrides, db, notes, quality
from flashcards.domain import ListDef, Item
from .support import database, lexeme, desired


class InputTests(unittest.TestCase):
    def test_article_boundaries(self):
        for word in ("lavoro", "uno", "una", "lei", "ics", "invece", "lasciare"):
            self.assertEqual(lists.split_article(word), (None, word))
        for text, article, word in [
            ("il cane", "il", "cane"),
            ("uno studente", "uno", "studente"),
            ("una studentessa", "una", "studentessa"),
            ("l’acqua", "l'", "acqua"),
        ]:
            self.assertEqual(lists.split_article(text), (article, word))

    def test_explicit_pos_and_variants(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "input.csv"
            p.write_text("italian,english\ni lunga,J\nvu / vi,V\nics,X\n")
            rows = lists.read(ListDef("letters", "csv", "Letters", "Italian::Letters", p, pos="letter"))
            self.assertEqual(
                [(r.lemma, r.pos) for r in rows], [("i lunga", "letter"), ("vu", "letter"), ("ics", "letter")]
            )

    def test_frequency_list_takes_each_part_of_speech_up_to_its_limit(self):
        header = "wordform;freq_count;zipf;cd_count;dom_pos;dom_lemma;dom_lemma_freq;id\n"
        rows = [
            ("casa", "NOM"), ("andare", "VER"), ("bello", "ADJ"), ("molto", "ADV"), ("case", "NOM"),
            ("cane", "NOM"), ("grande", "ADJ"), ("bene", "ADV"), ("Roma", "NPR"), ("fare", "VER"),
        ]  # fmt: skip
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "freq.csv"
            body = "".join(
                f"{w};1;5,0;1;{pos};{'casa' if w == 'case' else w};1;{i}\n" for i, (w, pos) in enumerate(rows)
            )
            p.write_text(header + body, encoding="utf-8")
            limits = {"verb_limit": 1, "noun_limit": 5, "adjective_limit": 2, "adverb_limit": 1}
            items = lists.read(ListDef("frequency", "subtlex", "F", "Italian::F", p, extras=limits))
        self.assertEqual(
            [(i.lemma, i.pos) for i in items],
            [("casa", "noun"), ("andare", "verb"), ("bello", "adj"), ("molto", "adv"), ("cane", "noun"),
             ("grande", "adj")],
        )  # fmt: skip
        self.assertEqual(lists.SUBTLEX_POS["ADJ"][1], 0)  # off unless lists.toml asks for them

    def test_bad_csv_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "bad.csv"
            for content in ("wrong,english\nx,y\n", "italian,english\nx,y,z\n", "italian,english\nx\n"):
                p.write_text(content)
                with self.assertRaises(ValueError):
                    lists._rows(p)

    def test_plan_validation(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "plan.toml"
            for body in (
                "new_cards_per_day = -1",
                "unexpected = true",
                '[cards]\npatterns = "false"',
                '[[priority]]\nlist="x"\nby="2026-99-99"',
            ):
                p.write_text(body)
                with self.assertRaises(ValueError):
                    lists.load_plan(p)


class IntegrityTests(unittest.TestCase):
    def test_foreign_keys_and_status(self):
        import sqlite3

        c = database(self)
        for sql in (
            "INSERT INTO senses(lexeme_id,idx,prompt) VALUES('missing',0,'bad')",
            "INSERT INTO lexemes(id,lemma,pos,status) VALUES('bad','bad','noun','typo')",
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute(sql)
            c.rollback()

    def test_future_schema_rejected(self):
        c = database(self)
        c.execute("PRAGMA user_version=999")
        with self.assertRaises(ValueError):
            db.init_schema(c)

    def test_human_overrides_and_sense_order(self):
        c = database(self)
        lexeme(c)
        overrides.set_override(c, "x", "display", "HUMAN")
        overrides.set_override(c, "x", "english_plural", "human houses")
        overrides.set_override(c, "x", "senses", [{"prompt": "home"}, {"prompt": "house"}])
        overrides.apply(c)
        c.execute("UPDATE lexemes SET display='generated'")
        overrides.apply(c)
        self.assertEqual(c.execute("SELECT display FROM lexemes").fetchone()[0], "HUMAN")
        self.assertEqual(
            {r["prompt"]: r["idx"] for r in c.execute("SELECT * FROM senses")}, {"home": 0, "house": 1}
        )
        # Reordering makes the first listed meaning the main one (idx 0); they swap.
        overrides.save_senses(c, "x", [{"prompt": "house"}, {"prompt": "home"}], "human")
        self.assertEqual(
            {r["prompt"]: r["idx"] for r in c.execute("SELECT * FROM senses")}, {"house": 0, "home": 1}
        )
        with self.assertRaises(ValueError):
            overrides.set_override(c, "x", "unknown", "x")

    def test_sync_removes_memberships_and_preserves_overrides(self):
        c = database(self)
        lexeme(c)
        overrides.set_override(c, "x", "display", "HUMAN")
        overrides.apply(c)
        c.commit()
        l = ListDef("replacement", "numbers", "Replacement", "Italian::Replacement", None)
        rec = {
            "id": "x",
            "lemma": "casa",
            "pos": "noun",
            "display": "GENERATED",
            "provenance": "{}",
            "in_kaikki": 1,
            "irregular": 0,
        }
        with (
            tempfile.TemporaryDirectory() as d,
            patch("flashcards.paths.PROJECT_ROOT", Path(d)),
            patch.object(lists, "load", return_value=[l]),
            patch.object(lists, "validate", return_value=[]),
            patch.object(lists, "read", return_value=[Item("casa", "casa", "noun")]),
            patch.object(lexicon.kaikki, "available", return_value=True),
            patch.object(lexicon, "_resolve", return_value=rec),
        ):
            lexicon.sync(c)
            lexicon.sync(c)
        self.assertEqual(c.execute("SELECT display FROM lexemes").fetchone()[0], "HUMAN")
        self.assertEqual(c.execute("SELECT count(*) FROM list_items WHERE list_id='test'").fetchone()[0], 0)
        self.assertEqual(list(c.execute("PRAGMA foreign_key_check")), [])

    def test_failed_staging_does_not_change_memberships(self):
        c = database(self)
        lexeme(c)
        with (
            patch.object(lists, "load", return_value=[ListDef("x", "csv", "X", "Italian::X", None)]),
            patch.object(lists, "validate", return_value=[]),
            patch.object(lists, "read", side_effect=ValueError("bad source")),
            patch.object(lexicon.kaikki, "available", return_value=True),
        ):
            with self.assertRaises(ValueError):
                lexicon.sync(c)
        self.assertEqual(c.execute("SELECT count(*) FROM list_items").fetchone()[0], 1)

    def test_flagged_derivative_publishes_and_audits_block_only_when_enabled(self):
        # No human review: Claude's doubts are recorded but never hold a card back.
        c = database(self)
        lexeme(
            c,
            status="ready",
            pos="verb",
            lemma="parlare",
            forms=json.dumps({"forms": {"presente": {"io": "parlo"}}}),
        )
        c.execute("UPDATE lexemes SET issues=?", (json.dumps(["Dictionary gender looks wrong"]),))
        c.execute(
            "INSERT INTO form_prompts(lexeme_id,tense,person,english) VALUES('x','presente','io','I speak')"
        )
        c.commit()
        b = notes._Builder(c)
        with patch("flashcards.notes.full_form_verbs", return_value={"x"}):
            b.verb_form_notes()
        blocked = b.notes[0]["blocked_by"] or ""
        self.assertNotIn("review", blocked)  # Claude's flag is never a reason to wait
        f = desired(c)
        c.execute(
            "INSERT INTO audit_reviews(card_hash,rules,outcome) VALUES(?,?,'unresolved')",
            (quality.note_hash(f), quality.AUDIT_RULES_VERSION),
        )
        self.assertNotIn("failed audit", quality.reasons(c, f["Key"], "x", f))
        from dataclasses import replace

        strict = replace(quality.settings, audit=replace(quality.settings.audit, block_failures=True))
        with patch.object(quality, "settings", strict):
            self.assertIn("failed audit", quality.reasons(c, f["Key"], "x", f))

    def test_missing_image_blocks_by_default(self):
        c = database(self)
        lexeme(c)
        overrides.save_senses(c, "x", [{"prompt": "house"}], "human")
        c.commit()
        b = notes._Builder(c)
        b.vocab_and_phrases()
        self.assertFalse(b.notes[0]["ready"])
        self.assertIn("image", b.notes[0]["blocked_by"])

    def test_optional_images_do_not_block_valid_content(self):
        c = database(self)
        lexeme(c)
        overrides.save_senses(c, "x", [{"prompt": "house"}], "human")
        c.execute("""UPDATE lists SET settings='{"image_policy":"optional"}'""")
        c.commit()
        b = notes._Builder(c)
        b.vocab_and_phrases()
        self.assertTrue(b.notes[0]["ready"])
        self.assertEqual(b.notes[0]["fields"]["Image"], "")
