"""Edits to lexicon/lexemes.jsonl survive the run writing the file again."""

import json
import sqlite3
import unittest
from unittest.mock import patch

from flashcards import lexicon, overrides, quality
from flashcards.domain import ListDef

from .support import database, lexeme


class LiveEditTests(unittest.TestCase):
    def setUp(self):
        self.c = database(self)
        lexeme(self.c)
        self.c.execute("INSERT INTO metadata VALUES('source_generation','g1')")
        self.c.execute("INSERT INTO metadata VALUES('notes_generation','g1')")
        self.c.execute("INSERT INTO metadata VALUES('renderer_version',?)", (quality.renderer_version(),))
        self.c.commit()
        configured = patch.object(
            lexicon.lists_mod, "load", return_value=[ListDef("test", "csv", "Test", "Italian::Test", None)]
        )
        configured.start()
        self.addCleanup(configured.stop)
        self.path = lexicon.export_jsonl(self.c)

    def edit(self, **fields):
        record = json.loads(self.path.read_text(encoding="utf-8").splitlines()[0])
        record.update(fields)
        record["provenance"] = {**record.get("provenance", {}), **{k: "human" for k in fields}}
        self.path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

    def test_an_edit_made_during_a_run_is_taken_in_not_overwritten(self):
        self.edit(display="la casetta")
        lexicon.export_jsonl(self.c)  # the run writes the file again
        self.assertEqual(self.c.execute("SELECT display FROM lexemes").fetchone()[0], "la casetta")
        self.assertIn('"la casetta"', self.path.read_text(encoding="utf-8"))
        self.assertFalse(quality.notes_current(self.c))  # the notes are rebuilt before publishing

    def test_an_unchanged_file_takes_nothing_in(self):
        with patch.object(lexicon, "import_human_edits") as take_in:
            lexicon.export_jsonl(self.c)
        take_in.assert_not_called()
        self.assertTrue(quality.notes_current(self.c))

    def test_reading_the_same_edits_again_changes_nothing(self):
        self.edit(display="la casetta")
        self.assertEqual(lexicon.import_human_edits(self.c), 1)
        self.assertEqual(lexicon.import_human_edits(self.c), 0)

    def record(self):
        return json.loads(self.path.read_text(encoding="utf-8").splitlines()[0])

    def restore(self, before):
        """Put an older database back; lexicon/ stays as the later run left it."""
        before.backup(self.c)

    def snapshot(self):
        copy = sqlite3.connect(":memory:")
        self.addCleanup(copy.close)
        self.c.commit()
        self.c.backup(copy)
        return copy

    def meaning(self, prompt, author):
        value = [{"idx": 0, "prompt": prompt, "source_id": "s1", "features": {}, "same_meaning": True}]
        overrides.set_override(self.c, "x", "senses", value, author=author)
        overrides.apply(self.c, "x")
        self.c.commit()

    def authors(self):
        return {r[0]: r[1] for r in self.c.execute("SELECT field, author FROM overrides")}

    def test_the_file_says_who_corrected_a_field(self):
        overrides.set_override(self.c, "x", "ipa", "/ˈka.za/", author="audit")
        overrides.set_override(self.c, "x", "plural", "case")
        overrides.apply(self.c)
        self.meaning("home", "audit")
        lexicon.export_jsonl(self.c)
        rec = self.record()
        self.assertEqual(rec["provenance"], {"ipa": "audit", "plural": "human", "senses": "audit"})
        self.assertEqual(rec["senses"][0]["provenance"], "audit")

    def test_a_restored_backup_keeps_audit_fixes_apart_from_your_edits(self):
        self.meaning("house", "audit")
        old = self.snapshot()
        self.meaning("home", "audit")
        overrides.set_override(self.c, "x", "ipa", "/ˈka.za/", author="audit")
        overrides.set_override(self.c, "x", "display", "la casetta")
        overrides.apply(self.c)
        lexicon.export_jsonl(self.c)
        self.restore(old)
        self.assertEqual(lexicon.import_human_edits(self.c), 1)  # yours, made after the backup
        self.assertEqual(self.authors(), {"senses": "audit", "display": "human"})
        lexicon.export_jsonl(self.c)
        self.assertEqual(self.record()["display"], "la casetta")
        self.assertEqual(self.record()["senses"][0]["prompt"], "house")

    def test_your_reworded_meaning_goes_back_into_a_restored_backup(self):
        self.meaning("house", "audit")
        old = self.snapshot()
        self.meaning("home", "human")
        lexicon.export_jsonl(self.c)
        self.restore(old)
        self.assertEqual(lexicon.import_human_edits(self.c), 1)
        self.assertEqual(self.authors(), {"senses": "human"})
        lexicon.export_jsonl(self.c)
        self.assertEqual(self.record()["senses"][0]["prompt"], "home")
        self.assertEqual(lexicon.import_human_edits(self.c), 0)

    def test_an_edit_to_a_word_newer_than_the_backup_waits_for_the_lists(self):
        old = self.snapshot()
        lexeme(self.c, "y", lemma="porta")
        overrides.set_override(self.c, "y", "display", "la portina")
        overrides.apply(self.c)
        self.c.commit()
        lexicon.export_jsonl(self.c)
        self.restore(old)
        self.assertEqual(lexicon.import_human_edits(self.c), 0)  # no such word yet: not an error
        lexeme(self.c, "y", lemma="porta")  # the lists are read again
        lexicon.export_jsonl(self.c)
        self.assertEqual(self.authors(), {"display": "human"})

    def test_marking_an_audit_fix_human_makes_it_yours(self):
        overrides.set_override(self.c, "x", "ipa", "/ˈka.za/", author="audit")
        overrides.set_override(self.c, "x", "etymology", "From Latin.", author="audit")
        overrides.apply(self.c)
        lexicon.export_jsonl(self.c)
        self.edit(ipa="/ˈka.za/")
        self.assertEqual(lexicon.import_human_edits(self.c), 1)
        self.assertEqual(self.authors(), {"ipa": "human", "etymology": "audit"})


if __name__ == "__main__":
    unittest.main()
