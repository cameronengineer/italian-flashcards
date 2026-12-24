import unittest
from unittest.mock import patch

from flashcards import reconcile
from .support import database, desired, lexeme


DECK = "Cam's Decks - Italiano Test"


class FakeAnki:
    """Notes by id, each with one card (id × 10) in a deck; deletions are recorded."""

    def __init__(self, notes, decks=None):
        self.notes = notes  # id → fields
        self.decks = decks or {}
        self.deleted = []

    def __call__(self, action, **kw):
        if action == "notesInfo":
            return [
                {
                    "noteId": n,
                    "fields": {k: {"value": v} for k, v in self.notes[n].items()},
                    "cards": [n * 10],
                }
                if n in self.notes
                else {}
                for n in kw["notes"]
            ]
        if action == "getDecks":
            found = {}
            for c in kw["cards"]:
                found.setdefault(self.decks.get(c // 10, DECK), []).append(c)
            return found
        if action == "cardsInfo":
            return [{"cardId": c, "note": c // 10, "ord": 0} for c in kw["cards"]]
        if action == "deleteNotes":
            self.deleted += kw["notes"]
            return None
        raise AssertionError(action)


class RetirementTests(unittest.TestCase):
    """What must hold before a note, and its review history, is deleted."""

    NEW = {"Key": "vocab:x:0", "Recognition": "1", "Italian": "la casa"}

    def retire(self, anki, *, dependency=None, final=None, note_of=None):
        self.old = reconcile.AnkiNote(10, "vocab:x:2", {}, [], [100], {DECK})
        self.plan = reconcile.Plan(retire=[self.old], retire_dependencies={10: dependency})
        with patch.object(reconcile, "invoke", side_effect=anki):
            return reconcile._retire(database(self), self.plan, final or {}, note_of or {}, allow=True)

    def test_an_obsolete_note_is_deleted(self):
        anki = FakeAnki({10: {"Key": "vocab:x:2"}})
        self.assertEqual(self.retire(anki), 1)
        self.assertEqual((anki.deleted, self.plan.removed_ids), ([10], {10}))

    def test_a_replaced_note_goes_only_once_its_replacement_is_in_anki(self):
        dependency = ("vocab:x:0", "Recognition")
        anki = FakeAnki({10: {"Key": "vocab:x:2"}, 20: self.NEW})
        self.assertEqual(self.retire(anki, dependency=dependency), 0)  # no replacement known
        self.assertEqual(anki.deleted, [])
        known = {"final": {"vocab:x:0": self.NEW}, "note_of": {"vocab:x:0": 20}}
        self.assertEqual(self.retire(anki, dependency=dependency, **known), 1)
        self.assertEqual(anki.deleted, [10])

    def test_nothing_goes_when_anki_shows_another_replacement_than_was_sent(self):
        anki = FakeAnki({10: {"Key": "vocab:x:2"}, 20: {**self.NEW, "Italian": "la cosa"}})
        with self.assertRaisesRegex(RuntimeError, "read-back failed"):
            self.retire(
                anki,
                dependency=("vocab:x:0", "Recognition"),
                final={"vocab:x:0": self.NEW},
                note_of={"vocab:x:0": 20},
            )
        self.assertEqual(anki.deleted, [])

    def test_a_note_you_moved_to_your_own_deck_is_never_deleted(self):
        anki = FakeAnki({10: {"Key": "vocab:x:2"}}, decks={10: "ZCam's Decks - Old"})
        self.assertEqual(self.retire(anki), 0)
        self.assertEqual(anki.deleted, [])

    def test_a_note_that_is_now_another_card_stops_the_sync(self):
        anki = FakeAnki({10: {"Key": "vocab:y:0"}})
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            self.retire(anki)
        self.assertEqual(anki.deleted, [])


class SkippedNoteTests(unittest.TestCase):
    """One odd note in Anki is left alone; it does not stop every other card."""

    def plan(self, notes, *, model_current=True):
        c = database(self)
        lexeme(c)
        self.fields = desired(c)
        c.execute("INSERT INTO identity(key,guid,kind,note_id) VALUES('vocab:x:0','','v4',10)")
        found = [reconcile.AnkiNote(i, key, {}, tags, [i * 10], decks) for i, key, tags, decks in notes]
        with (
            patch.object(reconcile, "invoke", return_value=[reconcile.MODEL_NAME]),
            patch.object(reconcile, "_notes", return_value=found),
            patch.object(reconcile, "_model_current", return_value=model_current),
            patch("flashcards.quality.require_current_notes"),
            patch("flashcards.quality.reasons", return_value=[]),
        ):
            return reconcile.build_plan(c, anki_media=set())

    def test_a_card_in_a_custom_study_deck_is_neither_touched_nor_added_again(self):
        plan = self.plan([(10, "vocab:x:0", ["fc::owned"], {"Custom Study Session"})])
        self.assertEqual((plan.conflicts, plan.add, plan.update, plan.move), ([], [], [], []))
        self.assertEqual(plan.present, {"vocab:x:0"})  # it is not missing from Anki
        self.assertIn("1 notes left alone", plan.result())

    def test_the_recorded_note_goes_before_a_second_copy(self):
        plan = self.plan([(11, "vocab:x:0", ["fc::owned"], {DECK}), (10, "vocab:x:0", ["fc::owned"], {DECK})])
        self.assertEqual((plan.v4["vocab:x:0"].note_id, plan.conflicts), (10, []))
        self.assertEqual([n.note_id for n, _u in plan.update], [10])

    def test_a_strangers_note_stops_only_a_change_of_card_design(self):
        stranger = [(99, "mine", [], {"Other"})]
        plan = self.plan(stranger)
        self.assertEqual((plan.conflicts, len(plan.add)), ([], 1))
        self.assertTrue(self.plan(stranger, model_current=False).conflicts)


class RemovedListTests(unittest.TestCase):
    def test_removed_list_marks_only_orphaned_notes(self):
        from flashcards import lexicon

        c = database(self)
        lexeme(c, "kept", lemma="casa")  # still in a list
        c.execute(
            "INSERT INTO lexemes(id,lemma,pos,display,status) VALUES('gone','zitto','intj','zitto','ready')"
        )
        c.executemany(
            "INSERT INTO identity(key,guid,kind,note_id) VALUES(?,'','v4',?)",
            [("vocab:kept:0", 1), ("vocab:gone:0", 2), ("form:gone:presente:io", 3)],
        )
        n = lexicon._retire_removed_lists(c, ["italki"])
        keys = {r[0] for r in c.execute("SELECT key FROM retirements")}
        self.assertEqual(keys, {"vocab:gone:0", "form:gone:presente:io"})
        self.assertEqual(n, 2)
        c.execute(
            "INSERT INTO list_items(list_id,lexeme_id,rank,raw,hint) VALUES('test','gone',2,'zitto','')"
        )
        c.execute("INSERT INTO retirements(key,reason) VALUES('vocab:kept:0','my own reason')")
        lexicon._forget_returned_words(c)  # zitto is back in a list
        self.assertEqual([r[0] for r in c.execute("SELECT key FROM retirements")], ["vocab:kept:0"])
