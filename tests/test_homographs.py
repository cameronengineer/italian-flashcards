"""Words spelled the same with different meanings keep their own picture and fun fact."""

import json
import unittest
from unittest.mock import patch

from flashcards import card_audit, codex, lexicon, notes, overrides, queue
from flashcards.util import md5_hex
from tests.support import database, lexeme


class Pictures(unittest.TestCase):
    def setUp(self):
        self.conn = database(self)
        self.drawn = {"spesso"}  # the picture for "often"
        found = patch.object(
            lexicon, "existing_image", lambda *texts: next((t for t in texts if t in self.drawn), None)
        )
        found.start()
        self.addCleanup(found.stop)
        lexeme(self.conn, "often", pos="adv", lemma="spesso")
        lexicon._assign_images(self.conn)
        self.had_card("often")

    def had_card(self, lid):
        """The first build that gives a word a card records the list it came from."""
        self.conn.execute("UPDATE lexemes SET key_list='test' WHERE id=?", (lid,))

    def key(self, lid):
        return self.conn.execute("SELECT image_key FROM lexemes WHERE id=?", (lid,)).fetchone()[0]

    def replace_picture(self, lid, own, old):
        self.conn.execute("UPDATE lexemes SET image_key=? WHERE id=?", (own, lid))
        self.conn.execute("INSERT INTO metadata VALUES('replaced_images',?)", (json.dumps({own: old}),))

    def test_own_picture_is_named_after_the_word(self):
        self.assertEqual(md5_hex(lexicon.own_image_key("spesso", "adj")), lexicon.lexeme_id("spesso", "adj"))

    def test_a_new_homograph_does_not_take_a_picture_that_is_another_words(self):
        lexeme(self.conn, "thick", pos="adj", lemma="spesso")
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("often"), "spesso")
        self.assertEqual(self.key("thick"), lexicon.own_image_key("spesso", "adj"))

    def test_two_new_homographs_do_not_share_one(self):
        lexeme(self.conn, "pink", pos="adj", lemma="rosa")
        lexeme(self.conn, "rose", pos="noun", lemma="rosa")
        lexicon._assign_images(self.conn)
        self.assertEqual(
            {self.key("pink"), self.key("rose")}, {"rosa", lexicon.own_image_key("rosa", "noun")}
        )

    def test_cards_that_already_share_a_picture_keep_it(self):
        lexeme(self.conn, "thick", pos="adj", lemma="spesso")
        self.conn.execute("UPDATE lexemes SET image_key='spesso'")
        self.had_card("thick")
        lexicon._assign_images(self.conn)
        self.assertEqual((self.key("often"), self.key("thick")), ("spesso", "spesso"))

    def test_a_picture_drawn_for_the_word_is_found_after_an_older_database_is_restored(self):
        lexeme(self.conn, "thick", pos="adj", lemma="spesso")
        self.conn.execute("UPDATE lexemes SET image_key='spesso'")
        self.had_card("thick")
        own = lexicon.own_image_key("spesso", "adj")
        with patch.object(lexicon, "image_exists", lambda key: key in ("spesso", own)):
            lexicon._assign_images(self.conn)
        self.assertEqual((self.key("often"), self.key("thick")), ("spesso", own))

    def test_a_film_word_needs_its_own_picture_once_it_gets_a_card(self):
        lexeme(self.conn, "thick", pos="adj", lemma="spesso")
        self.conn.execute("UPDATE lexemes SET image_key='spesso'")
        self.conn.execute("DELETE FROM list_items WHERE lexeme_id='thick'")
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("thick"), "spesso")
        self.conn.execute("INSERT INTO list_items(list_id,lexeme_id,rank) VALUES('test','thick',2)")
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("often"), "spesso")
        self.assertEqual(self.key("thick"), lexicon.own_image_key("spesso", "adj"))

    def test_a_first_card_takes_a_picture_only_a_film_word_has(self):
        self.conn.execute("UPDATE lexemes SET key_list=NULL")
        self.conn.execute("DELETE FROM list_items")
        lexeme(self.conn, "thick", pos="adj", lemma="spesso")
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("thick"), "spesso")

    def test_a_words_own_key_survives_while_its_picture_is_missing(self):
        own = lexicon.own_image_key("spesso", "adv")
        self.replace_picture("often", own, "spesso")
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("often"), own)

    def test_the_old_picture_shows_until_the_new_one_exists(self):
        own = lexicon.own_image_key("spesso", "adv")
        self.replace_picture("often", own, "spesso")
        self.assertEqual(lexicon.shown_image(self.conn, own), "spesso")
        self.drawn.add(own)
        self.assertEqual(lexicon.shown_image(self.conn, own), own)
        self.assertEqual(lexicon.shown_image(self.conn, "casa"), "casa")
        self.assertIsNone(lexicon.shown_image(self.conn, None))

    def test_a_word_with_a_new_meaning_gets_a_new_picture(self):
        """The audit made alieno "alien" minutes after its picture was drawn for "averse"."""
        own = lexicon.own_image_key("spesso", "adv")
        self.replace_picture("often", own, "spesso")
        self.drawn.add(own)
        overrides.save_senses(self.conn, "often", [{"prompt": "frequently"}], "claude:opus")
        unit = card_audit.Unit([card_audit.Group("often", {"lemma": "spesso"}, [])])
        change = {"word": "w1", "tense": "", "subject": ""}
        card_audit.apply_changes(
            self.conn,
            unit,
            [
                {**change, "change": "picture", "value": "another meaning"},
                {**change, "change": "meaning", "value": "thickly"},
            ],
            "audit",
        )
        new = f"{own}::thickly"
        self.assertEqual(self.key("often"), new)
        self.assertEqual(lexicon.shown_image(self.conn, new), own)  # until it is drawn
        lexicon._assign_images(self.conn)
        self.assertEqual(self.key("often"), new)
        self.drawn.add(new)
        lexicon._assign_images(self.conn)
        self.assertEqual(lexicon.shown_image(self.conn, self.key("often")), new)


class ImagePrompt(unittest.TestCase):
    def test_the_meaning_and_its_hint_decide_not_the_look_of_the_italian(self):
        prompt = codex.image_prompt("il secondo", "second", "noun", "unit of time")
        self.assertIn('"meaning": "second", "hint": "unit of time", "italian": "il secondo"', prompt)
        self.assertIn("don't draw the hint", prompt)
        self.assertIn("never read it as an English word", prompt)

    def test_without_a_hint(self):
        prompt = codex.image_prompt("il water", "toilet bowl", "noun")
        self.assertNotIn("hint", prompt)
        self.assertIn("never read it as an English word", prompt)

    def test_a_run_passes_the_cards_hint(self):
        conn = database(self)
        lexeme(conn, "x", lemma="secondo")
        overrides.save_senses(conn, "x", [{"prompt": "second", "hint": "unit of time"}], "claude")
        with (
            patch.object(codex, "generate") as generate,
            patch.object(queue, "record") as record,
        ):
            queue._run_image({"subject": "x"}, conn, queue.threading.Lock())
        self.assertEqual(generate.call_args[0][1:], ("la secondo", "second", "noun", "unit of time"))
        self.assertIn("unit of time", record.call_args[1]["spec"]["prompt"])


class Facts(unittest.TestCase):
    def setUp(self):
        self.conn = database(self)
        lexeme(self.conn, "health", pos="noun", lemma="salute")
        lexeme(self.conn, "cheers", pos="intj", lemma="salute")
        self.store("salute", "From Latin salus, 'health'.")

    def store(self, word, fact, **columns):
        row = {"has_fact": 1, "kind": "etymology", "confidence": 0.9, "model": "claude:opus", **columns}
        self.conn.execute(
            f"INSERT OR REPLACE INTO word_facts(word,fact,{','.join(row)}) VALUES(?,?{',?' * len(row)})",
            (word, fact, *row.values()),
        )

    def shown(self, lid):
        lx = self.conn.execute("SELECT * FROM lexemes WHERE id=?", (lid,)).fetchone()
        return notes._Builder(self.conn).fact_fields(lx).get("Fact")

    def enrich(self, lid, fact):
        word = {
            "id": lid,
            "senses": [{"prompt": "x"}],
            "fact": {"has_fact": bool(fact), "kind": "usage", "text": fact, "confidence": 0.9},
        }
        queue._apply_lexeme(self.conn, word, "opus")

    def test_without_a_fact_of_its_own_a_word_shows_its_spellings(self):
        self.assertEqual(self.shown("health"), self.shown("cheers"))

    def test_writing_one_words_fact_leaves_the_others_alone(self):
        self.enrich("cheers", "Said when you raise a glass.")
        self.assertEqual(self.shown("cheers"), "Said when you raise a glass.")
        self.assertIn("Latin salus", self.shown("health"))

    def test_a_word_written_without_a_fact_shows_none(self):
        self.enrich("cheers", "")
        self.assertIsNone(self.shown("cheers"))
        self.assertIn("Latin salus", self.shown("health"))

    def test_correcting_one_words_fact_leaves_the_others_alone(self):
        overrides.set_override(self.conn, "cheers", "fact", {"text": "A toast.", "kind": "usage"})
        overrides.apply(self.conn)
        self.assertEqual(self.shown("cheers"), "A toast.")
        self.assertIn("Latin salus", self.shown("health"))

    def test_a_word_alone_in_its_spelling_keeps_the_spellings_row(self):
        lexeme(self.conn, "dog", lemma="cane")
        self.enrich("dog", "Lat. canis.")
        self.assertEqual(
            self.conn.execute("SELECT fact FROM word_facts WHERE word='cane'").fetchone()[0], "Lat. canis."
        )

    def test_an_unsure_or_rejected_fact_is_not_replaced_by_the_other_words(self):
        for columns in ({"confidence": 0.1}, {"checked": "drop"}):
            self.store("cheers", "Doubtful.", **columns)
            self.assertIsNone(self.shown("cheers"))

    def test_each_fact_is_checked_with_the_meaning_of_its_own_word(self):
        self.store("cheers", "Said when you raise a glass.")
        for lid, meaning in (("health", "health"), ("cheers", "cheers!")):
            overrides.save_senses(self.conn, lid, [{"prompt": meaning}], "claude")
        plan = queue._Planning(self.conn, {}, set(), {"health", "cheers"}, set(), "v")
        queue._plan_fact_checks(self.conn, plan)
        checks = {
            r[0]: json.loads(r[1])["meaning"]
            for r in self.conn.execute("SELECT subject, payload FROM ai_jobs WHERE kind='fact_check'")
        }
        self.assertEqual(checks, {"salute": "health", "cheers": "cheers!"})


if __name__ == "__main__":
    unittest.main()
