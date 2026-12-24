import json
import unittest
from unittest.mock import patch

from flashcards import confusables as C
from flashcards import notes, overrides
from tests.support import database, lexeme


def W(id, italian, english, pos="noun", etymology=""):
    return C.Word(id, italian, english, pos, etymology)


class DetectorTests(unittest.TestCase):
    def test_bare_drops_the_article_and_variants(self):
        self.assertEqual(C.bare("il piano"), "piano")
        self.assertEqual(C.bare("l'ora"), "ora")
        self.assertEqual(C.bare("gli auguri"), "auguri")
        self.assertEqual(C.bare("il/la cantante"), "cantante")
        self.assertEqual(C.bare("uno"), "uno")
        self.assertEqual(C.bare("lasciare"), "lasciare")

    def test_same_word_with_another_meaning_gets_a_red_box_both_ways(self):
        found = C.find([W("a", "piano", "slowly", "adv"), W("b", "il piano", "plan")])
        self.assertEqual(found["a"], {"same": [("il piano", "plan")]})
        self.assertEqual(found["b"], {"same": [("piano", "slowly")]})

    def test_same_meaning_gets_no_box(self):
        found = C.find(
            [
                W("a", "mio", "my", "det"),
                W("b", "mio", "my", "adj"),
                W("c", "il tavolo", "table"),
                W("d", "la tavola", "table"),
                W("e", "il freddo", "cold (low temperature)"),
                W("f", "freddo", "cold", "adj"),
            ]
        )
        self.assertEqual(found, {})

    def test_a_number_and_its_noun_are_one_word(self):
        words = [W("n", "zero", "0", "num"), W("z", "lo zero", "zero")]
        self.assertEqual(C.find(words), {})

    def test_accents_and_doubled_consonants_get_an_orange_box(self):
        found = C.find(
            [
                W("a", "il papa", "Pope"),
                W("b", "il papà", "dad"),
                W("c", "la pena", "punishment"),
                W("d", "la penna", "pen"),
            ]
        )
        self.assertEqual(found["a"], {"lookalike": [("il papà", "dad")]})
        self.assertEqual(found["c"], {"lookalike": [("la penna", "pen")]})
        self.assertEqual(found["d"], {"lookalike": [("la pena", "punishment")]})

    def test_nouns_differing_in_the_last_vowel_except_male_female_pairs(self):
        found = C.find(
            [
                W("a", "la porta", "door"),
                W("b", "il porto", "port"),
                W("c", "il ragazzo", "boy"),
                W("d", "la ragazza", "girl"),
                W("e", "l'amico", "friend"),
                W("f", "l'amica", "friend (female)"),
            ]
        )
        self.assertEqual(found["a"], {"lookalike": [("il porto", "port")]})
        self.assertNotIn("c", found)
        self.assertNotIn("e", found)

    def test_forms_of_other_words_count(self):
        words = [
            W("sonno", "il sonno", "sleep"),
            W("essere", "essere", "to be", "verb"),
            W("porta", "la porta", "door"),
            W("portare", "portare", "to carry, to bring", "verb"),
            W("sole", "il sole", "sun"),
            W("solo", "solo", "alone", "adj"),
        ]
        forms = [
            C.Form("sono", "essere", "present"),
            C.Form("porta", "portare", "present"),
            C.Form("sole", "solo", "adjective"),
        ]
        found = C.find(words, forms)
        self.assertEqual(found["sonno"], {"lookalike": [("sono", "form of essere (to be)")]})
        self.assertEqual(found["porta"], {"same": [("porta", "form of portare (to carry)")]})
        self.assertEqual(found["sole"], {"same": [("sole", "form of solo (alone)")]})

    def test_a_verbs_own_noun_or_participle_is_not_a_trap(self):
        words = [
            W("ricordo", "il ricordo", "memory", etymology="Deverbal from ricordare + -o."),
            W("ricordare", "ricordare", "to remember", "verb"),
            W("viaggio", "il viaggio", "trip, journey"),
            W("viaggiare", "viaggiare", "to travel", "verb", "By surface analysis, viaggio + -are."),
            W("arrivo", "l'arrivo", "arrival"),
            W("arrivare", "arrivare", "to arrive", "verb"),
            W("ferito", "ferito", "injured, wounded", "adj"),
            W("ferire", "ferire", "to hurt", "verb"),
        ]
        forms = [
            C.Form("ricordo", "ricordare", "present"),
            C.Form("viaggio", "viaggiare", "present"),
            C.Form("arrivo", "arrivare", "present"),
            C.Form("ferito", "ferire", "participle"),
        ]
        self.assertEqual(C.find(words, forms), {})

    def test_box_html_is_escaped_red_first_and_capped(self):
        found = C.find(
            [W("a", "la casa", "house")]
            + [W(f"o{i}", "casa", f"meaning <{i}>", "intj") for i in range(6)]
            + [W("c", "la cassa", "till")]
        )
        html = C.box_html(found["a"])
        self.assertLess(html.index("caution same"), html.index("caution lookalike"))
        self.assertIn("meaning &lt;0&gt;", html)
        self.assertEqual(html.count("<br>"), C.MAX_SHOWN - 1)  # the red box is full, the orange has one line

    def test_articles_letters_and_empty_english_never_take_part(self):
        found = C.find(
            [W("a", "la", "the", "article"), W("b", "là", "there", "adv"), W("c", "lì", "", "adv")]
        )
        self.assertEqual(found, {})


class YallTests(unittest.TestCase):
    def test_plural_you_is_yall(self):
        for before, after in (
            ("you all speak / you all are speaking", "y'all speak / y'all are speaking"),
            ("Stay, you all!", "Stay, y'all!"),
            ("Ask! (you all)", "Ask! (y'all)"),
            ("You all have passed", "Y'all have passed"),
            ("your (pl.) glaciers", "y'all's glaciers"),
            ("your (plural)", "y'all's"),
            ("you speak", "you speak"),  # singular you stays
            ("your book", "your book"),
            ("a tall wall", "a tall wall"),
        ):
            with self.subTest(before=before):
                self.assertEqual(notes.yall(before), after)


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.c = database(self)
        lexeme(self.c, "x", lemma="piano")
        lexeme(self.c, "y", pos="adv", lemma="piano")
        self.c.execute("UPDATE lexemes SET in_kaikki=1")
        overrides.save_senses(self.c, "x", [{"prompt": "plan"}], "claude:test")
        overrides.save_senses(self.c, "y", [{"prompt": "slowly"}], "claude:test")
        image = patch.object(notes, "image_exists", return_value=True)
        image.start()
        self.addCleanup(image.stop)

    def test_both_cards_get_a_red_box_naming_the_other(self):
        self.c.commit()
        notes.build(self.c)
        fields = {
            r["lexeme_id"]: json.loads(r["fields_json"])
            for r in self.c.execute("SELECT lexeme_id, fields_json FROM v4_notes WHERE card_type='vocab'")
        }
        self.assertIn('class="caution same"', fields["x"]["Caution"])
        self.assertIn("<b>piano</b> = slowly", fields["x"]["Caution"])
        self.assertIn("<b>la piano</b> = plan", fields["y"]["Caution"])

    def test_the_box_is_on_the_answer_side_only(self):
        self.assertEqual(notes.FIELDS[-1], "Caution")
        for template in notes.TEMPLATES:
            self.assertNotIn("Caution", template["Front"])
            self.assertIn("{{#Caution}}", template["Back"])


if __name__ == "__main__":
    unittest.main()
