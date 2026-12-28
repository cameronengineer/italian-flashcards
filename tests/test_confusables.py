import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from flashcards import confusables as C
from flashcards import notes, overrides, quality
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

    def test_a_plural_is_named_by_its_own_english(self):
        words = [
            W("signore", "il signore", "gentleman"),
            W("signora", "la signora", "madam, lady"),
            W("serie", "la serie", "series"),
            W("serio", "serio", "serious", "adj"),
        ]
        forms = [
            C.Form("signore", "signora", "plural", "ladies, women"),
            C.Form("serie", "serio", "adjective"),
        ]
        found = C.find(words, forms)
        self.assertEqual(found["signore"], {"same": [("signore", "form of signora (ladies)")]})
        self.assertEqual(found["serie"], {"same": [("serie", "form of serio (serious)")]})
        # without a stored plural (la fama), the word's own English
        found = C.find(words, [C.Form("signore", "signora", "plural")])
        self.assertEqual(found["signore"], {"same": [("signore", "form of signora (madam)")]})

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


def A(id, italian, lemma, prompt, *hints, also=""):
    return C.Answer(id, italian, lemma, prompt, hints, also)


class SameEnglishTests(unittest.TestCase):
    def test_fronts_that_ask_the_same_thing(self):
        def same(a, b, hints=("", ""), labels=("verb", "verb")):
            return C.front(a, hints[0], labels[0]) == C.front(b, hints[1], labels[1])

        self.assertTrue(same("I knew / I used to know", "I used to know / I knew"))
        self.assertTrue(same("I will wait (for)", "I will wait for"))
        self.assertTrue(same("Begin!", "begin!"))
        self.assertFalse(same("I play (music)", "I play"))
        self.assertFalse(same("I know", "I know", hints=("a fact", "")))
        self.assertFalse(same("total", "total", labels=("noun", "adjective")))

    def test_what_a_prompt_says_in_brackets(self):
        self.assertEqual(C.bracketed("to know (a fact)"), "a fact")
        self.assertEqual(C.bracketed("to wait (for)"), "")
        self.assertEqual(C.bracketed("to turn out (to be)"), "to be")
        self.assertEqual(C.bracketed("table"), "")

    def test_each_card_gets_its_words_hint(self):
        hints, also, left = C.tell_apart(
            [
                A("s", "so", "sapere", "to know (a fact)", "a fact"),
                A("c", "conosco", "conoscere", "to know", "a person, place"),
            ]
        )
        self.assertEqual(hints, {"s": "a fact", "c": "a person, place"})
        self.assertEqual((also, left), ({}, []))

    def test_a_hint_the_other_card_could_have_too_is_no_hint(self):
        hints, _also, left = C.tell_apart(
            [
                A("stare", "sto", "stare", "to stay", "remain"),
                A("restare", "resto", "restare", "to stay, to remain"),
            ]
        )
        self.assertEqual(hints, {})
        self.assertEqual(left, ["stare", "restare"])
        # the next best is used instead
        hints, _also, left = C.tell_apart(
            [
                A("g", "la galera", "galera", "prison", "jail", "colloquial word"),
                A("c", "il carcere", "carcere", "prison, jail"),
            ]
        )
        self.assertEqual(hints, {"g": "colloquial word"})
        self.assertEqual(left, ["c"])

    def test_a_hint_never_shows_the_answer(self):
        hints, _also, left = C.tell_apart(
            [
                A("s", "significa", "significare", "to mean", "of words, signs"),
                A("i", "intende", "intendere", "to mean", "speaker's intention"),
            ]
        )
        self.assertEqual(hints, {"s": "of words"})
        self.assertEqual(left, ["i"])
        for hint, lemma in (("zone", "zona"), ("short for automobile", "auto")):
            with self.subTest(hint=hint):
                answers = [A("a", "x", lemma, "thing", hint), A("b", "y", "altro", "thing")]
                self.assertEqual(C.tell_apart(answers)[0], {})

    def test_words_that_accept_each_other_say_so_and_need_no_hint(self):
        auto = A("a", "quell'auto", "auto", "car", "formal word", also="la macchina, la vettura")
        macchina = A("m", "quella macchina", "macchina", "car", "everyday word", also="l'auto")
        self.assertEqual(
            C.tell_apart([auto, macchina]), ({}, {"a": ["quella macchina"], "m": ["quell'auto"]}, [])
        )
        # one way only: the hints still say which one each card wants
        hints, also, left = C.tell_apart([replace(auto, also=""), macchina])
        self.assertEqual(hints, {"a": "formal word", "m": "everyday word"})
        self.assertEqual((also, left), ({"m": ["quell'auto"]}, []))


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

    def test_a_line_the_audit_took_off_leaves_the_box(self):
        overrides.set_override(self.c, "x", "dropped_warnings", ["piano = slowly"], author="audit")
        cards = {n["key"]: n["fields"]["Caution"] for n in notes.candidates(self.c).notes}
        self.assertEqual(cards["vocab:x:0"], "")  # its only line
        self.assertIn("<b>la piano</b> = plan", cards["vocab:y:0"])

    def test_a_plural_in_a_box_has_the_plural_english(self):
        lexeme(self.c, "m", lemma="signore")
        lexeme(self.c, "f", lemma="signora")
        self.c.execute("UPDATE lexemes SET in_kaikki=1, plural='signore', english_plural=NULL WHERE id='f'")
        overrides.save_senses(self.c, "m", [{"prompt": "gentleman"}], "claude:test")
        overrides.save_senses(
            self.c, "f", [{"prompt": "madam", "features": {"english_plural": "ladies"}}], "claude:test"
        )
        self.c.commit()

        def caution():
            cards = {n["key"]: n["fields"]["Caution"] for n in notes.candidates(self.c).notes}
            return cards["vocab:m:0"]

        self.assertIn("form of signora (ladies)", caution())
        self.c.execute("UPDATE lexemes SET english_plural='madams' WHERE id='f'")  # the corrected one wins
        self.assertIn("form of signora (madams)", caution())

    def test_the_box_is_on_the_answer_side_only(self):
        self.assertEqual(notes.FIELDS[-1], "Caution")
        for template in notes.TEMPLATES:
            self.assertNotIn("Caution", template["Front"])
            self.assertIn("{{#Caution}}", template["Back"])


class SameEnglishBuildTests(unittest.TestCase):
    """Verb-form cards of sapere and conoscere: "I know" is both, "I met" only one."""

    def setUp(self):
        self.c = database(self)
        for lid, lemma, io, tu, prompts, sense in (
            ("s", "sapere", "so", "sai", ("I know", "you know how"), {"prompt": "to know (a fact)"}),
            (
                "c",
                "conoscere",
                "conosco",
                "conosci",
                ("I know", "you meet"),
                {"prompt": "to know", "hint": "a person, place"},
            ),
        ):
            forms = {"forms": {"presente": {"io": io, "tu": tu}, "imperativo": {"Lei": lemma}}}
            lexeme(self.c, lid, pos="verb", lemma=lemma, forms=json.dumps(forms))
            overrides.save_senses(self.c, lid, [sense], "claude:test")
            source = self.c.execute("SELECT source_id FROM senses WHERE lexeme_id=?", (lid,)).fetchone()[0]
            for tense, person, english in (
                ("presente", "io", prompts[0]),
                ("presente", "tu", prompts[1]),
                ("imperativo", "Lei", "Know!"),
            ):
                self.c.execute(
                    "INSERT INTO form_prompts(lexeme_id,tense,person,english,source_id) VALUES(?,?,?,?,?)",
                    (lid, tense, person, english, source),
                )
        self.c.commit()
        for target, value in (("image_exists", True), ("full_form_verbs", ["s", "c"])):
            p = patch.object(notes, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def forms(self):
        b = notes._Builder(self.c)
        b.verb_form_notes()
        b.same_english()
        return b, {n["fields"]["Italian"]: n for n in b.notes}

    def test_only_cards_that_share_a_front_get_a_hint(self):
        b, cards = self.forms()
        hints = {it: n["fields"]["Hint"] for it, n in cards.items()}
        self.assertEqual(hints["so"], "a fact")
        self.assertEqual(hints["conosco"], "a person, place")
        self.assertEqual((hints["sai"], hints["conosci"]), ("", ""))
        self.assertEqual(hints["sapere"], "formal you · a fact")
        self.assertEqual(b.ambiguous, [])

    def test_fronts_that_share_one_rendering_are_told_apart_only_for_words_that_clash_anyway(self):
        def said(person, sapere, conoscere):
            for lid, english in (("s", sapere), ("c", conoscere)):
                self.c.execute(
                    "UPDATE form_prompts SET english=? WHERE lexeme_id=? AND tense='presente' AND person=?",
                    (english, lid, person),
                )

        said("tu", "you know / you know how", "you know / you meet")
        _b, cards = self.forms()
        self.assertEqual(cards["sai"]["fields"]["Hint"], "a fact")
        self.assertEqual(cards["conosci"]["fields"]["Hint"], "a person, place")
        said("io", "I know how", "I meet")  # no front in common now: "you know" is a coincidence
        self.c.execute("UPDATE form_prompts SET english='Meet!' WHERE lexeme_id='c' AND tense='imperativo'")
        _b, cards = self.forms()
        self.assertEqual({n["fields"]["Hint"] for n in cards.values()}, {"", "formal"})

    def test_a_missing_for_is_still_the_same_question(self):
        fronts = {
            C.front(e, "", "verb")
            for e in ("I wait (for) / I am waiting", "I wait for / I am waiting for", "I am waiting / I wait")
        }
        self.assertEqual(len(fronts), 1)
        self.assertNotEqual(C.front("I look", "", "verb"), C.front("I look at", "", "verb"))

    def test_a_card_that_waits_for_its_image_still_counts(self):
        with patch.object(notes, "image_exists", return_value=False):
            _b, cards = self.forms()
        self.assertFalse(cards["conosco"]["ready"])
        self.assertEqual(cards["so"]["fields"]["Hint"], "a fact")

    def test_the_back_names_the_other_words_form(self):
        self.c.execute("UPDATE senses SET also='conoscere' WHERE lexeme_id='s'")
        self.c.execute("UPDATE senses SET also='sapere' WHERE lexeme_id='c'")
        _b, cards = self.forms()
        self.assertEqual(cards["so"]["fields"]["Note"], "also: conosco")
        self.assertEqual(cards["conosco"]["fields"]["Note"], "also: so")
        self.assertEqual(cards["so"]["fields"]["Hint"], "")
        self.assertEqual(cards["sai"]["fields"]["Note"], "")

    def test_what_stays_ambiguous_is_reported_and_left_alone(self):
        self.c.execute("UPDATE senses SET hint=NULL WHERE lexeme_id='c'")
        b, cards = self.forms()
        self.assertEqual([left for _notes, left in b.ambiguous], [["c"], ["c"]])
        self.assertEqual(cards["conosco"]["fields"]["Hint"], "")

    def test_a_failed_audit_is_matched_against_the_final_text(self):
        _b, cards = self.forms()
        final = dict(cards["so"]["fields"])
        self.c.executemany(
            "INSERT INTO audit_reviews(card_hash,rules,outcome) VALUES(?,?,'unresolved')",
            [
                (quality.note_hash(f), quality.AUDIT_RULES_VERSION)
                for f in (final, {**cards["conosco"]["fields"], "Hint": ""})
            ],
        )
        strict = replace(quality.settings, audit=replace(quality.settings.audit, block_failures=True))
        with patch.object(quality, "settings", strict):
            _b, cards = self.forms()
        self.assertEqual(cards["so"]["blocked_by"], "failed audit")
        self.assertTrue(cards["conosco"]["ready"])  # the text that failed is no longer shown


if __name__ == "__main__":
    unittest.main()
