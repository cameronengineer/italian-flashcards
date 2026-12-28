import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from flashcards import reconcile
from flashcards.commands import share
from .support import database, desired, lexeme


class DeckExportTests(unittest.TestCase):
    def fixture(self):
        c = database(self)
        lexeme(c)
        f = desired(c)
        f.update(Audio="[sound:fixture.mp3]", Example="Film line with its translation")
        c.execute("UPDATE v4_notes SET fields_json=?", (json.dumps(f),))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        audio = root / "fixture.mp3"
        audio.write_bytes(b"test audio")
        for target, value in (
            ("DECKS_DIR", root / "decks"),
            ("locate", lambda name: audio if audio.exists() else None),
        ):
            patcher = patch.object(share, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return c, root, audio

    def test_a_tense_that_starts_being_learnt_leaves_no_old_file(self):
        c, root, _audio = self.fixture()
        c.execute("UPDATE v4_notes SET deck='Cam''s Decks - Italiano Verbi Presente', tags='fc::dormant'")
        share.export_decks(c)
        c.execute("UPDATE v4_notes SET tags=''")
        self.assertEqual(share.export_decks(c)["archived"], 1)
        self.assertEqual(
            [p.name for p in (root / "decks").glob("*.apkg")], ["italian_verbs_learning_presente.apkg"]
        )
        self.assertEqual(len(list((root / "decks" / "archive").iterdir())), 1)
        self.assertEqual(share.export_decks(c)["archived"], 0)

    def test_packages_include_content_media_and_dormancy_and_are_stable(self):
        c, root, audio = self.fixture()
        c.execute(
            "UPDATE v4_notes SET deck='Italian::Verbs::Dormant::Condizionale Presente', tags='fc::dormant'"
        )
        result = share.export_decks(c)
        self.assertEqual(len(result["written"]), 1)
        package = result["written"][0]
        with zipfile.ZipFile(package) as z:
            mapping = json.loads(z.read("media"))
            self.assertEqual(list(mapping.values()), ["fixture.mp3"])
            self.assertEqual(z.read(next(iter(mapping))), audio.read_bytes())
            path = root / "export.sqlite"
            path.write_bytes(z.read("collection.anki2"))
        with sqlite3.connect(path) as saved:
            self.assertEqual(saved.execute("SELECT DISTINCT queue FROM cards").fetchall(), [(-1,)])
            self.assertIn(
                "Film line with its translation", saved.execute("SELECT flds FROM notes").fetchone()[0]
            )
        stamp = package.stat().st_mtime_ns
        self.assertEqual(share.export_decks(c)["unchanged"], 1)
        self.assertEqual(package.stat().st_mtime_ns, stamp)

    def test_media_template_and_sort_changes_rebuild_and_missing_media_retains_package(self):
        c, _root, audio = self.fixture()
        package = share.export_decks(c)["written"][0]
        audio.write_bytes(b"changed audio")
        self.assertEqual(len(share.export_decks(c)["written"]), 1)
        with patch.object(share, "CSS", share.CSS + "\n.card { color: red; }"):
            self.assertEqual(len(share.export_decks(c)["written"]), 1)
        c.execute("UPDATE v4_notes SET sort_order=20")
        self.assertEqual(len(share.export_decks(c)["written"]), 1)
        before = package.read_bytes()
        with patch.object(share, "locate", return_value=None):
            result = share.export_decks(c)
        self.assertEqual(result["missing_media"], 1)
        self.assertEqual(result["written"], [])
        self.assertEqual(package.read_bytes(), before)

    def test_empty_deck_is_archived_and_manual_exports_are_preserved(self):
        c, root, _audio = self.fixture()
        package = share.export_decks(c)["written"][0]
        before = package.read_bytes()
        manual = root / "decks" / "my-export.apkg"
        manual.write_bytes(b"personal")
        c.execute("DELETE FROM v4_notes")
        self.assertEqual(share.export_decks(c)["archived"], 1)
        self.assertEqual(next((root / "decks" / "archive").glob("*.apkg")).read_bytes(), before)
        self.assertEqual(manual.read_bytes(), b"personal")
        self.assertFalse(package.exists())


class DormancyTests(unittest.TestCase):
    def test_only_pipeline_suspensions_are_reactivated_and_reruns_are_idempotent(self):
        c = database(self)
        lexeme(c, pos="verb")
        key = "form:x:condizionale_presente:io"
        desired(c, key=key)
        c.execute("UPDATE v4_notes SET card_type='form',tags='fc::dormant'")
        states = {100: 2, 101: -1, 102: -1}  # studied, manually suspended, leech
        note = reconcile.AnkiNote(
            10, key, {}, [], list(states), cards_info={cid: {"queue": q} for cid, q in states.items()}
        )
        calls = []

        def invoke(action, **kw):
            calls.append(action)
            if action == "notesInfo":
                return [{"noteId": 10, "cards": list(states), "tags": []}]
            if action == "cardsInfo":
                return [{"cardId": cid, "queue": states[cid]} for cid in kw["cards"]]
            if action in {"suspend", "unsuspend"}:
                for cid in kw["cards"]:
                    states[cid] = -1 if action == "suspend" else 2
                return True
            raise AssertionError(action)

        with patch.object(reconcile, "invoke", side_effect=invoke):
            plan = reconcile.Plan(v4={key: note}, profile="Test")
            reconcile._sync_dormancy(c, plan, {key: 10})
            self.assertEqual(plan.suspended, 1)
            self.assertEqual(states, {100: -1, 101: -1, 102: -1})
            self.assertEqual(note.cards_info[100]["queue"], -1)
            reconcile._sync_dormancy(c, plan, {key: 10})
            self.assertEqual(calls.count("suspend"), 1)
            c.execute("UPDATE v4_notes SET tags='verb-form'")
            reconcile._sync_dormancy(c, plan, {key: 10})
            self.assertEqual(states, {100: 2, 101: -1, 102: -1})
            self.assertEqual(plan.resumed, 1)
            reconcile._sync_dormancy(c, plan, {key: 10})
            self.assertEqual(calls.count("unsuspend"), 1)

    def test_unsuspend_answering_null_still_activates_every_batch(self):
        """AnkiConnect's unsuspend returns null even when it worked: the run used to
        stop after the first 500 cards. The state read back is what counts."""
        c = database(self)
        lexeme(c, pos="verb")
        key = "form:x:condizionale_presente:io"
        desired(c, key=key)
        c.execute("UPDATE v4_notes SET card_type='form',tags='fc::dormant'")
        states = dict.fromkeys(range(1000, 1600), 2)

        def invoke(action, **kw):
            if action == "notesInfo":
                return [{"noteId": 10, "cards": list(states), "tags": []}]
            if action == "cardsInfo":
                return [{"cardId": cid, "queue": states[cid]} for cid in kw["cards"]]
            if action in {"suspend", "unsuspend"}:
                states.update(dict.fromkeys(kw["cards"], -1 if action == "suspend" else 2))
                return True if action == "suspend" else None
            raise AssertionError(action)

        with patch.object(reconcile, "invoke", side_effect=invoke):
            reconcile._sync_dormancy(c, reconcile.Plan(profile="Test"), {key: 10})
            self.assertTrue(all(q == -1 for q in states.values()))
            c.execute("UPDATE v4_notes SET tags='verb-form'")
            plan = reconcile.Plan(profile="Test")
            reconcile._sync_dormancy(c, plan, {key: 10})
        self.assertEqual(plan.resumed, 600)
        self.assertTrue(all(q == 2 for q in states.values()))

    def test_dormant_notes_are_suspended(self):
        c = database(self)
        lexeme(c, pos="verb")
        key = "form:x:condizionale_presente:io"
        desired(c, key=key)
        c.execute("UPDATE v4_notes SET card_type='form',tags='fc::dormant'")
        states = {100: 0}
        plan = reconcile.Plan()

        def invoke(action, **kw):
            if action == "notesInfo":
                return [{"noteId": nid, "cards": [nid * 10], "tags": []} for nid in kw["notes"]]
            if action == "cardsInfo":
                return [{"cardId": cid, "queue": states[cid]} for cid in kw["cards"]]
            if action == "suspend":
                states.update(dict.fromkeys(kw["cards"], -1))
                return True
            raise AssertionError(action)

        with patch.object(reconcile, "invoke", side_effect=invoke):
            reconcile._sync_dormancy(c, plan, {key: 10})
        self.assertEqual(states, {100: -1})
        self.assertEqual(plan.suspended, 1)

    def test_interruption_after_suspension_can_resume_and_leech_is_not_reactivated(self):
        c = database(self)
        lexeme(c, pos="verb")
        key = "form:x:condizionale_presente:io"
        desired(c, key=key)
        c.execute("UPDATE v4_notes SET card_type='form',tags='fc::dormant'")
        state = {"queue": 2, "leech": False, "interrupt": True}

        def invoke(action, **kw):
            if action == "notesInfo":
                return [{"noteId": 10, "cards": [100], "tags": ["leech"] if state["leech"] else []}]
            if action == "cardsInfo":
                return [{"cardId": 100, "queue": state["queue"]}]
            if action == "suspend":
                state["queue"] = -1
                if state.pop("interrupt", False):
                    raise KeyboardInterrupt
                return True
            if action == "unsuspend":
                state["queue"] = 2
                return True
            raise AssertionError(action)

        with patch.object(reconcile, "invoke", side_effect=invoke):
            with self.assertRaises(KeyboardInterrupt):
                reconcile._sync_dormancy(c, reconcile.Plan(profile="Test"), {key: 10})
            checkpoint = c.execute(
                "SELECT value FROM metadata WHERE key='dormant_suspensions:Test'"
            ).fetchone()[0]
            self.assertEqual(json.loads(checkpoint), {"100": 10})
            reconcile._sync_dormancy(c, reconcile.Plan(profile="Test"), {key: 10})
            c.execute("UPDATE v4_notes SET tags='verb-form'")
            state["leech"] = True
            reconcile._sync_dormancy(c, reconcile.Plan(profile="Test"), {key: 10})
            self.assertEqual(state["queue"], -1)
            state["leech"] = False
            reconcile._sync_dormancy(c, reconcile.Plan(profile="Test"), {key: 10})
            self.assertEqual(state["queue"], 2)


class DeckOrderTests(unittest.TestCase):
    """Exported decks are ordered by the study plan alone, numbered per deck."""

    def build(self, c):
        from flashcards import lists, notes

        with (
            patch.object(notes, "image_exists", return_value=True),
            patch.object(notes, "_img", return_value=""),
            patch.object(notes, "load_plan", return_value=lists.Plan(shuffle_window=0)),
        ):
            notes.build(c)
        return {
            r["key"]: (r["sort_order"], r["deck_order"])
            for r in c.execute("SELECT key, sort_order, deck_order FROM v4_notes WHERE card_type='vocab'")
        }

    def test_knowing_a_word_moves_it_last_for_you_but_not_in_the_exported_deck(self):
        from flashcards import overrides

        c = database(self)
        lexeme(c, "a", lemma="casa")
        lexeme(c, "b", lemma="cane")
        c.execute("UPDATE list_items SET rank=CASE lexeme_id WHEN 'a' THEN 1 ELSE 2 END")
        for lid, english in (("a", "house"), ("b", "dog")):
            overrides.save_senses(c, lid, [{"prompt": english}], "human")
        c.commit()
        before = self.build(c)
        self.assertLess(before["vocab:a:0"], before["vocab:b:0"])
        self.assertEqual(sorted(v[1] for v in before.values()), [1, 2])  # numbered within the deck
        c.execute(
            "INSERT INTO card_knowledge(key,direction,card_id,state,interval,lapses,reviews,suspended) "
            "VALUES('vocab:a:0','Recognition',1,'known',30,0,9,0)"
        )
        c.commit()
        after = self.build(c)
        self.assertGreater(after["vocab:a:0"][0], after["vocab:b:0"][0])  # your order: known last
        self.assertEqual(
            {k: v[1] for k, v in after.items()}, {k: v[1] for k, v in before.items()}
        )  # the deck's order is unchanged


class DeckNameTests(unittest.TestCase):
    """Deck names are flat "Cam's Decks - Italiano <name>"; decks/ file names don't change."""

    def test_every_deck_keeps_its_old_export_file_name(self):
        from flashcards.decks import export_stem

        dormant = {
            "Condizionale Presente",
            "Condizionale Passato",
            "Imperativo con noi",
            "Imperativo con voi",
        }
        expected = {
            "Fluent Forever 625 Words": "italian_core_fluent_forever_625",
            "Numeri": "italian_basics_numbers",
            "CILS A1": "italian_cils_a1",
            "CILS B2": "italian_cils_b2",
            "Cognates": "italian_cognates",
            "Frequency": "italian_frequency",
            "Noun Phrases": "italian_noun_phrases",
            "Mistakes": "italian_mistakes",
            "Movies Le otto montagne": "italian_movies_le_otto_montagne",
            "Movies Benvenuti al Sud": "italian_movies_benvenuti_al_sud",
            "Verbi Presente": "italian_verbs_learning_presente",
            "Verbi Presente Progressivo": "italian_verbs_learning_presente_progressivo",
            "Verbi Imperativo con Lei": "italian_verbs_learning_imperativo_con_lei",
            "Verbi Condizionale Presente": "italian_verbs_dormant_condizionale_presente",
            "Verbi Imperativo con voi": "italian_verbs_dormant_imperativo_con_voi",
        }
        for name, stem in expected.items():
            with self.subTest(name=name):
                deck = "Cam's Decks - Italiano " + name
                is_dormant = name.removeprefix("Verbi ") in dormant
                self.assertEqual(export_stem(deck, dormant=is_dormant), stem)

    def test_ownership_validity_and_deck_filters(self):
        from flashcards import decks

        self.assertTrue(decks.owned("Cam's Decks - Italiano CILS A1"))
        self.assertFalse(decks.owned("ZCam's Decks - Old::Cam's Decks - Italiano Fluent Forever 625 Words"))
        self.assertFalse(decks.owned("Italian::CILS::A1"))
        self.assertTrue(decks.valid("Cam's Decks - Italiano Verbi Presente"))
        self.assertFalse(decks.valid("Cam's Decks - Italiano Verbi::Presente"))
        self.assertTrue(
            decks.matches("Cam's Decks - Italiano Verbi Presente", "Cam's Decks - Italiano Verbi")
        )
        self.assertFalse(decks.matches("Cam's Decks - Italiano Verbiage", "Cam's Decks - Italiano Verbi"))

    def test_lists_must_use_flat_names(self):
        from flashcards import lists
        from flashcards.domain import ListDef

        bad = [
            ListDef("x", "numbers", "X", "Italian::X", None),
            ListDef("y", "numbers", "Y", "Cam's Decks - Italiano A::B", None),
        ]
        with patch.object(lists, "load_plan", return_value=lists.Plan()):
            errors = lists.validate(bad)
        self.assertEqual(len([e for e in errors if "flat name" in e]), 2)

    def test_a_renamed_deck_keeps_its_file_and_it_is_not_archived(self):
        c, root, _audio = DeckExportTests.fixture(self)
        c.execute("UPDATE v4_notes SET deck='Cam''s Decks - Italiano CILS A1'")
        decks_dir = root / "decks"
        decks_dir.mkdir()
        (decks_dir / "italian_cils_a1.apkg").write_bytes(b"old package")
        (decks_dir / ".exports.json").write_text(
            json.dumps({"Italian::CILS::A1": {"filename": "italian_cils_a1.apkg"}})
        )
        result = share.export_decks(c)
        self.assertEqual([p.name for p in result["written"]], ["italian_cils_a1.apkg"])
        self.assertEqual(result["archived"], 0)
        self.assertNotEqual((decks_dir / "italian_cils_a1.apkg").read_bytes(), b"old package")
        manifest = json.loads((decks_dir / ".exports.json").read_text())
        self.assertEqual(list(manifest), ["Cam's Decks - Italiano CILS A1"])


class DecksByPartOfSpeechTests(unittest.TestCase):
    """The frequency list sends nouns, verbs and adjectives to their own decks."""

    def test_a_list_routes_each_part_of_speech_to_its_deck(self):
        from flashcards import notes, overrides

        c = database(self)
        lexeme(c, "n", lemma="casa")
        lexeme(c, "a", pos="adv", lemma="presto")
        c.execute(
            "UPDATE lists SET settings=? WHERE id='test'",
            (json.dumps({"decks_by_pos": {"noun": "Cam's Decks - Italiano Sostantivi"}}),),
        )
        c.execute("UPDATE lexemes SET in_kaikki=1")
        overrides.save_senses(c, "n", [{"prompt": "house"}], "claude:test")
        overrides.save_senses(c, "a", [{"prompt": "soon"}], "claude:test")
        c.commit()
        with patch.object(notes, "image_exists", return_value=True):
            notes.build(c)
        decks = dict(c.execute("SELECT lexeme_id, deck FROM v4_notes WHERE card_type='vocab'").fetchall())
        self.assertEqual(
            decks, {"n": "Cam's Decks - Italiano Sostantivi", "a": "Cam's Decks - Italiano Test"}
        )

    def test_the_mapping_must_use_flat_deck_names(self):
        from flashcards import lists

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "lists.toml"
            path.write_text(
                '[[list]]\nid = "f"\nkind = "csv"\npath = "f.csv"\n'
                'decks_by_pos = { noun = "Italian::Nouns" }\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "decks_by_pos"):
                lists.load(path)

    def test_new_decks_get_plain_export_names(self):
        from flashcards.decks import export_stem

        for name, stem in (
            ("Sostantivi", "italian_sostantivi"),
            ("Verbi Infinito", "italian_verbi_infinito"),
            ("Aggettivi", "italian_aggettivi"),
            ("Avverbi", "italian_avverbi"),
        ):
            self.assertEqual(export_stem("Cam's Decks - Italiano " + name), stem)

    def test_cards_anki_did_not_move_are_counted_not_silent(self):
        moves = [([1, 2], "Cam's Decks - Italiano Sostantivi")]

        def anki(action, **kw):
            self.assertEqual(action, "cardsInfo")
            return [
                {"cardId": 1, "deckName": "Cam's Decks - Italiano Sostantivi"},
                {"cardId": 2, "deckName": "Cam's Decks - Italiano Frequency"},
            ]

        with patch.object(reconcile, "invoke", side_effect=anki):
            self.assertEqual(reconcile._unmoved(moves), 1)
        plan = reconcile.Plan(move=moves, unmoved=1)
        self.assertIn("1 cards moved", plan.result())
        self.assertIn("1 cards Anki did not move", plan.result())
