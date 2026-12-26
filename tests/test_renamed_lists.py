import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flashcards import lexicon, lists, notes, queue, reconcile
from flashcards.decks import PREFIX
from flashcards.domain import ListDef
from .support import database


class Anki:
    """The notes and cards Anki holds, changed by the actions a sync uses."""

    def __init__(self):
        self.notes = {}  # note id → {"fields", "tags", "cards": card id → its state}
        self.added, self.deleted = [], []
        self.fail_after = None  # stop answering after this many changes

    def __call__(self, action, timeout=0, **kw):
        return getattr(self, action)(**kw)

    def add(self, note_id, fields, tags, cards):
        self.notes[note_id] = {"fields": dict(fields), "tags": set(tags), "cards": cards}

    def cards(self):
        return {c: state for n in self.notes.values() for c, state in n["cards"].items()}

    getActiveProfile = staticmethod(lambda: "Test")
    getMediaFilesNames = staticmethod(lambda pattern: [])
    modelNames = staticmethod(lambda: [notes.MODEL_NAME])
    modelFieldNames = staticmethod(lambda modelName: notes.FIELDS)
    modelTemplates = staticmethod(lambda modelName: reconcile._wanted_templates())
    modelStyling = staticmethod(lambda modelName: {"css": notes.CSS})
    deckNames = staticmethod(lambda: [])
    createDeck = staticmethod(lambda deck: 1)

    def findNotes(self, query):
        return list(self.notes)

    def notesInfo(self, notes):
        return [
            {
                "noteId": i,
                "fields": {k: {"value": v} for k, v in self.notes[i]["fields"].items()},
                "tags": sorted(self.notes[i]["tags"]),
                "cards": list(self.notes[i]["cards"]),
            }
            if i in self.notes
            else {}
            for i in notes
        ]

    def getDecks(self, cards):
        found, states = {}, self.cards()
        for c in cards:
            found.setdefault(states[c]["deckName"], []).append(c)
        return found

    def cardsInfo(self, cards, fields):
        states = self.cards()
        return [{"cardId": c, **states[c]} if c in states else {} for c in cards]

    def addNotes(self, notes):
        ids = []
        for n in notes:
            i = max(self.notes, default=0) + 1
            state = {"note": i, "type": 0, "queue": 0, "reps": 0, "deckName": n["deckName"]}
            directions = [d for d in ("Recognition", "Production") if n["fields"][d]]
            self.add(
                i,
                n["fields"],
                n["tags"],
                {i * 10 + o: {**state, "ord": o} for o, _d in enumerate(directions)},
            )
            ids.append(i)
        self.added += ids
        return ids

    def multi(self, actions):
        out = []
        for a in actions:
            if self.fail_after is not None:
                self.fail_after -= 1
                if self.fail_after < 0:
                    raise RuntimeError("Anki was closed")
            out.append({"result": self(a["action"], **a["params"]), "error": None})
        return out

    def updateNoteFields(self, note):
        self.notes[note["id"]]["fields"].update(note["fields"])

    def addTags(self, notes, tags):
        for i in notes:
            self.notes[i]["tags"] |= set(tags.split())

    def removeTags(self, notes, tags):
        for i in notes:
            self.notes[i]["tags"] -= set(tags.split())

    def changeDeck(self, cards, deck):
        states = self.cards()
        for c in cards:
            states[c]["deckName"] = deck

    def deleteNotes(self, notes):
        self.deleted += notes
        for i in notes:
            del self.notes[i]


class RenamedListTests(unittest.TestCase):
    """A list whose id changes in lists.toml keeps its notes and their review history."""

    CASA, PANE, SOLE = "casa,house", "pane,bread", "sole,sun"

    def setUp(self):
        self.conn, self.anki = database(self), Anki()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.inputs = Path(folder.name)
        self.stats = None
        for target in (
            patch.object(lexicon, "INPUTS_DIR", self.inputs),
            patch("flashcards.paths.PROJECT_ROOT", self.inputs),
            patch.object(lists, "validate", return_value=[]),
            patch.object(lexicon.kaikki, "available", return_value=True),
            patch.object(lexicon, "_pick_entry", return_value=None),
            patch.object(reconcile, "invoke", self.anki),
            patch("flashcards.report.VERBOSE", False),
        ):
            target.start()
            self.addCleanup(target.stop)

    def list(self, list_id, file, *rows, deck=None, title="A list"):
        (self.inputs / file).write_text("\n".join(["italian,english", *rows]), encoding="utf-8")
        deck = PREFIX + (deck or file.removesuffix(".csv"))
        return ListDef(list_id, "csv", title, deck, self.inputs / file, extras={"image_policy": "disabled"})

    def read(self, *defs):
        """The lists are read, and Claude has written every new word."""
        with patch.object(lists, "load", return_value=list(defs)):
            self.stats = lexicon.sync(self.conn)
        self.conn.execute(
            "INSERT INTO senses(lexeme_id,idx,prompt) SELECT l.id,0,max(i.hint) FROM lexemes l "
            "JOIN list_items i ON i.lexeme_id=l.id WHERE l.status='new' GROUP BY l.id"
        )
        self.conn.execute("UPDATE lexemes SET status='ready'")
        self.conn.commit()

    def publish(self):
        notes.build(self.conn)
        return reconcile.run(self.conn)

    def run_with(self, *defs):
        self.read(*defs)
        return self.publish()

    def held(self):
        """(Italian, list) → note id, from the Key field in Anki; the plain key has no list."""
        return {
            (n["fields"]["Italian"], n["fields"]["Key"].partition("@")[2]): i
            for i, n in self.anki.notes.items()
        }

    def key_lists(self):
        return dict(self.conn.execute("SELECT lemma, key_list FROM lexemes").fetchall())

    def assert_same_notes(self, before):
        self.assertEqual((self.anki.notes.keys(), self.anki.deleted), (before.keys(), []))

    def assert_settled(self, *defs):
        """Reading the same lists again finds no rename and changes nothing in Anki."""
        plan = self.run_with(*defs)
        self.assertNotIn("_renamed", self.stats)
        self.assertEqual((plan.add, plan.update, plan.move, plan.retire), ([], [], [], []))

    def test_a_renamed_list_keeps_its_notes(self):
        first = self.list("first", "first.csv", self.CASA)
        self.run_with(first, self.list("old", "words.csv", self.CASA, self.PANE))
        before = dict(self.anki.notes)
        self.assertEqual(self.held(), {("casa", ""): 1, ("casa", "old"): 2, ("pane", ""): 3})
        now = (first, self.list("new", "words.csv", self.CASA, self.PANE))
        plan = self.run_with(*now)
        self.assertEqual((self.stats["_renamed"], self.stats.get("_removed")), ({"old": "new"}, None))
        self.assertEqual((plan.add, plan.retire, plan.move, plan.skipped), ([], [], [], []))
        self.assert_same_notes(before)
        # pane's only note has the plain key; its home list is the renamed one.
        self.assertEqual(self.held(), {("casa", ""): 1, ("casa", "new"): 2, ("pane", ""): 3})
        self.assertEqual(self.key_lists(), {"casa": "first", "pane": "new"})
        for note in self.anki.notes.values():
            self.assertNotIn("list::old", note["tags"])
            self.assertIn("list::new", note["tags"])
        self.assert_settled(*now)
        # And back again.
        back = (first, self.list("old", "words.csv", self.CASA, self.PANE))
        self.run_with(*back)
        self.assertEqual(self.held(), {("casa", ""): 1, ("casa", "old"): 2, ("pane", ""): 3})
        self.assert_same_notes(before)
        self.assert_settled(*back)

    def test_ids_can_be_swapped_or_passed_on(self):
        rows = [self.CASA, self.PANE]
        home = self.list("home", "home.csv", *rows)
        self.run_with(home, self.list("a", "a.csv", *rows), self.list("b", "b.csv", *rows))
        before, held = dict(self.anki.notes), self.held()
        swapped = (home, self.list("b", "a.csv", *rows), self.list("a", "b.csv", *rows))
        self.run_with(*swapped)
        self.assertEqual(self.stats["_renamed"], {"a": "b", "b": "a"})
        other = {"": "", "a": "b", "b": "a"}
        self.assertEqual(self.held(), {(word, other[l]): i for (word, l), i in held.items()})
        self.assert_settled(*swapped)
        passed_on = (home, self.list("a", "a.csv", *rows), self.list("c", "b.csv", *rows))
        self.run_with(*passed_on)
        self.assertEqual(self.stats["_renamed"], {"b": "a", "a": "c"})
        self.assertEqual(self.held(), {(word, {"b": "c"}.get(l, l)): i for (word, l), i in held.items()})
        self.assert_same_notes(before)
        self.assert_settled(*passed_on)

    def test_a_rename_with_edited_rows(self):
        first = self.list("first", "first.csv", self.CASA, self.PANE)
        self.run_with(first, self.list("old", "words.csv", self.CASA, self.PANE))
        held = self.held()
        queue.plan(self.conn)
        self.conn.execute("UPDATE ai_jobs SET status='done'")
        self.conn.commit()
        # casa's English is corrected, pane goes and sole is new.
        now = (first, self.list("new", "words.csv", "casa,home", self.SOLE))
        plan = self.run_with(*now)
        self.assertEqual(self.anki.deleted, [held["pane", "old"]])
        self.assertEqual(list(plan.retirement_reasons.values()), ["No longer in list new"])
        self.assertEqual(self.held()["casa", "new"], held["casa", "old"])
        self.assertEqual((plan.added, len(self.held())), (1, 4))
        queue.plan(self.conn)
        asked = "SELECT l.lemma, j.status FROM ai_jobs j JOIN lexemes l ON l.id=j.subject WHERE kind='lexeme_enrich'"
        self.assertEqual(
            dict(self.conn.execute(asked).fetchall()),
            {"casa": "pending", "pane": "done", "sole": "done"},  # the edited English is noticed
        )
        self.assert_settled(*now)

    def test_a_sync_stopped_halfway_is_finished_by_the_next_one(self):
        rows = [self.CASA, self.PANE, self.SOLE]
        home = self.list("home", "home.csv", *rows)
        self.run_with(home, self.list("a", "a.csv", *rows), self.list("b", "b.csv", *rows))
        before, held = dict(self.anki.notes), self.held()
        swapped = (home, self.list("b", "a.csv", *rows), self.list("a", "b.csv", *rows))
        self.read(*swapped)
        self.anki.fail_after = 4  # of the six notes that get another key
        with self.assertRaisesRegex(RuntimeError, "Anki was closed"):
            self.publish()
        other = {"": "", "a": "b", "b": "a"}
        done = {(word, other[l]): i for (word, l), i in held.items()}
        self.assertNotIn(self.held(), (held, done))
        self.anki.fail_after = None
        self.run_with(*swapped)
        self.assertEqual(self.held(), done)
        self.assert_same_notes(before)
        self.assert_settled(*swapped)

    def test_two_renames_before_anki_is_open(self):
        first = self.list("first", "first.csv", self.CASA)
        self.run_with(first, self.list("one", "words.csv", self.CASA))
        before = dict(self.anki.notes)
        self.read(first, self.list("two", "words.csv", self.CASA))
        self.run_with(first, self.list("three", "words.csv", self.CASA))
        self.assertEqual(self.held(), {("casa", ""): 1, ("casa", "three"): 2})
        self.assert_same_notes(before)

    def test_a_note_in_a_custom_study_deck_is_not_added_again(self):
        first = self.list("first", "first.csv", self.CASA)
        self.run_with(first, self.list("old", "words.csv", self.CASA))
        self.anki.changeDeck([20], "Custom Study Session")
        plan = self.run_with(first, self.list("new", "words.csv", self.CASA))
        self.assertEqual((plan.add, plan.retire, len(plan.skipped)), ([], [], 1))
        self.anki.changeDeck([20], PREFIX + "words")
        self.run_with(first, self.list("new", "words.csv", self.CASA))
        self.assertEqual(self.held(), {("casa", ""): 1, ("casa", "new"): 2})

    def test_a_note_an_interrupted_sync_did_not_record_is_kept_too(self):
        first = self.list("first", "first.csv", self.CASA)
        old = self.list("old", "words.csv", self.CASA)
        self.run_with(first, old)
        self.conn.execute("DELETE FROM identity WHERE note_id=2")
        self.conn.commit()
        self.run_with(first, old)
        plan = self.run_with(first, self.list("new", "words.csv", self.CASA))
        self.assertEqual((plan.add, plan.skipped, self.held()["casa", "new"]), ([], [], 2))

    def test_a_renamed_list_that_lost_most_of_its_rows_stops_the_run(self):
        rows = [f"parola{chr(97 + i)},word {i}" for i in range(20)]
        self.run_with(self.list("old", "words.csv", *rows))
        with self.assertRaisesRegex(ValueError, "new: source shrank from 20 to 1"):
            self.read(self.list("new", "words.csv", rows[0]))
        self.assertEqual(set(self.key_lists().values()), {"old"})  # nothing was renamed yet
        self.run_with(self.list("new", "words.csv", *rows))
        self.assertEqual((set(self.key_lists().values()), len(self.anki.added)), ({"new"}, 20))

    def test_an_id_an_earlier_list_had(self):
        """casa's plain key belongs to a list called "gone" that was removed long ago."""
        gone = self.list("gone", "gone.csv", self.CASA)
        old = self.list("old", "words.csv", self.CASA)
        self.run_with(gone, old)
        self.run_with(old)
        self.assertEqual((self.held(), self.anki.deleted), ({("casa", "old"): 2}, [1]))
        now = self.list("gone", "words.csv", self.CASA)
        plan = self.run_with(now)
        self.assertEqual((plan.add, plan.retire, self.held()), ([], [], {("casa", "gone"): 2}))
        self.assert_settled(now)

    def test_without_one_clear_match_nothing_is_guessed(self):
        def described(*defs):
            self.read(*defs)
            return self.stats.get("_renamed", {})

        a, b = (self.list(i, "words.csv", self.CASA, deck=i) for i in "ab")
        c, d = (self.list(i, "words.csv", self.CASA, deck=deck) for i, deck in (("c", "a"), ("d", "b")))
        self.read(a, b)
        self.assertEqual(described(c, d), {"a": "c", "b": "d"})  # one file: their decks tell
        self.read(a, b)
        self.assertEqual(described(b, d), {"a": "d"})  # b is still there
        self.read(a, b)
        e = self.list("e", "words.csv", self.CASA, deck="e")
        f = self.list("f", "words.csv", self.CASA, deck="f")
        for new in ((e, f), (e,)):
            self.assertEqual(described(*new), {})
            self.assertEqual(self.stats["_removed"]["lists"], ["a", "b"])
            self.read(a, b)
        # Not renamed: removed, new, another file, another deck and title, another kind.
        words = self.list("words", "words.csv", self.CASA)
        other = self.list("other", "other.csv", self.PANE)
        verbs = ListDef("verbs", "verbs", words.title, words.deck, words.path)
        for before, after in (
            ((words, other), (words,)),
            ((words,), (words, other)),
            ((words,), (other,)),
            ((words,), (self.list("words", "words.csv", self.CASA, deck="new", title="New"),)),
            ((words,), (verbs,)),
            ((words,), (self.list("words", "other.csv", self.PANE), self.list("x", "words.csv", self.CASA))),
            ((words, other), (self.list("other", "words.csv", self.CASA),)),
        ):
            self.read(*before)
            self.assertEqual(described(*after), {})

    def test_an_unclear_rename_behaves_as_before(self):
        first = self.list("first", "first.csv", self.CASA)
        old = [self.list(i, "words.csv", self.CASA, deck="d") for i in ("a", "b")]
        self.run_with(first, *old)
        plan = self.run_with(first, *(self.list(i, "words.csv", self.CASA, deck="d") for i in ("c", "d")))
        self.assertEqual((plan.added, plan.retired, self.anki.deleted), (2, 2, [2, 3]))

    def test_everything_kept_by_key_moves(self):
        c = self.conn
        c.executemany(
            "INSERT INTO identity(key,guid,kind,note_id) VALUES(?,'','v4',?)",
            [("vocab:x:0@a", 1), ("vocab:x:0@b", 2), ("vocab:x:0@a-b", 3), ("vocab:x:0", 4)],
        )
        c.execute("INSERT INTO retirements(key,reason) VALUES('vocab:x:0@a','my reason')")
        c.execute("INSERT INTO mnemonics(key,mnemonic) VALUES('vocab:x:0@a','m')")
        c.execute(
            "INSERT INTO card_knowledge(key,direction,card_id,state,interval,lapses,reviews,suspended) "
            "VALUES('vocab:x:0@a','Recognition',10,'known',30,0,5,0)"
        )
        c.execute(
            "INSERT INTO ai_jobs(kind,subject,payload) VALUES('lexeme_enrich','x',?)",
            (json.dumps({"id": "x", "_glosses": {"a": ["house"], "b": ["home"]}}),),
        )
        lexicon._rename_lists(c, {"a": "b", "b": "a"})
        self.assertEqual(
            {r[0]: r[1] for r in c.execute("SELECT note_id, key FROM identity")},
            {1: "vocab:x:0@b", 2: "vocab:x:0@a", 3: "vocab:x:0@a-b", 4: "vocab:x:0"},
        )
        for table in ("retirements", "mnemonics", "card_knowledge"):
            self.assertEqual([r[0] for r in c.execute(f"SELECT key FROM {table}")], ["vocab:x:0@b"])
        payload = json.loads(c.execute("SELECT payload FROM ai_jobs").fetchone()[0])
        self.assertEqual(payload["_glosses"], {"b": ["house"], "a": ["home"]})
