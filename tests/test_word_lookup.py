"""A row of a list → the dictionary word its card is made from.

The dictionary is a small cut of the real one, taken in as the big file is:
tests/fixtures/wiktionary_words.json says where it comes from (Wiktionary, CC BY-SA).
"""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from flashcards import kaikki, lexicon, lists
from flashcards.domain import ListDef
from flashcards.italian import cognate

from .support import database

WORDS = json.loads((Path(__file__).parent / "fixtures" / "wiktionary_words.json").read_text(encoding="utf-8"))
HEADERS = {
    "csv": "italian,english",
    "cils": "italian_original,italian,function,english",
    "verbs": "italian,english",
    "subtlex": "wordform;zipf;dom_pos;dom_lemma",
}


class DictionaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        kaikki._close_read_connection()
        cls.addClassCleanup(kaikki._close_read_connection)
        lines = [json.dumps(entry).encode() for entry in WORDS["entries"]]
        for replaced in (
            patch.object(kaikki, "DATA_DIR", cls.folder),
            patch.object(kaikki, "KAIKKI_DB", cls.folder / "kaikki.sqlite"),
            patch.object(kaikki, "_lines", return_value=lines),
            patch.object(lexicon, "frequency", return_value={}),
        ):
            cls.enterClassContext(replaced)
        kaikki.import_stream("fixture")

    def source(self, kind, *rows, name="words"):
        path = self.folder / f"{name}.csv"
        path.write_text("\n".join((HEADERS[kind], *rows)) + "\n", encoding="utf-8")
        limits = {"noun_limit": 99, "adjective_limit": 99, "adverb_limit": 99}
        return ListDef(name, kind, name, f"Italian::{name}", path, extras=limits if kind == "subtlex" else {})

    def look_up(self, row, kind="csv"):
        source = self.source(kind, row)
        (item,) = lists.read(source)
        return lexicon._resolve(item, source)

    def check(self, field, cases, kind="csv"):
        for row, expected in cases.items():
            with self.subTest(row=row):
                found = self.look_up(row, kind)
                self.assertEqual(
                    tuple(found[f] for f in field) if isinstance(field, tuple) else found[field], expected
                )


class ChoiceTests(DictionaryTests):
    def test_the_english_chooses_among_words_with_one_spelling(self):
        self.check(
            ("display", "gender", "plural", "ipa"),
            {
                "fine,fine,sostantivo,end": ("la fine", "feminine", "fini", "/ˈfi.ne/"),
                "fine,fine,sostantivo,purpose": ("il fine", "masculine", "fini", "/ˈfi.ne/"),
                "radio,radio,sostantivo,radio": ("la radio", "feminine", None, None),
                "radio,radio,sostantivo,radius": ("il radio", "masculine", "radi", "/ˈra.djo/"),
                "riso,riso,sostantivo,rice": ("il riso", "masculine", "risi", "/ˈri.zo/"),
                "riso,riso,sostantivo,laughter": ("il riso", "masculine", "risa", "/ˈri.zo/"),
                "pesca,pesca,sostantivo,peach": ("la pesca", "feminine", "pesche", "/ˈpɛs.ka/"),
                "pesca,pesca,sostantivo,fishing": ("la pesca", "feminine", "pesche", "/ˈpes.ka/"),
            },
            kind="cils",
        )

    def test_the_article_decides_when_the_english_fits_both(self):
        self.check(
            ("display", "gender"),
            {
                "la capitale,capital": ("la capitale", "feminine"),
                "il capitale,capital": ("il capitale", "masculine"),
                "la fine,end": ("la fine", "feminine"),
                "il fine,end": ("il fine", "masculine"),
                "il collega,colleague": ("il/la collega", "both"),  # the dictionary knows more
            },
        )

    def test_without_a_part_of_speech_the_english_decides_that_too(self):
        self.check(
            ("lemma", "pos", "ipa"),
            {
                "ancora,still": ("ancora", "adv", "/anˈko.ra/"),
                "ancora,anchor": ("ancora", "noun", "/ˈan.ko.ra/"),
                "fine,thin": ("fine", "adj", "/ˈfi.ne/"),
            },
        )

    def test_the_lists_part_of_speech_is_never_swapped_for_another(self):
        # The dictionary has these spellings, but not as what the list says they are.
        for row, pos, ipa in (
            ("tanto,tanto/a/i/e,aggettivo,much", "adj", "/ˈtan.to/"),  # said as the others are
            ("ancora,ancora,congiunzione,still", "conj", None),  # but which of the two?
            ("andiamo,andiamo,interiezione,let's go", "intj", None),
        ):
            with self.subTest(row=row):
                found = self.look_up(row, "cils")
                self.assertEqual((found["lemma"], found["pos"]), (row.split(",")[0], pos))
                self.assertEqual((found["in_kaikki"], found["ipa"]), (0, ipa))

    def test_the_letter_di_is_not_the_preposition(self):
        letters = replace(self.source("csv", "di,D"), pos="letter")
        (item,) = lists.read(letters)
        found = lexicon._resolve(item, letters)
        self.assertEqual((found["lemma"], found["pos"], found["in_kaikki"]), ("di", "letter", 0))
        self.check(("pos", "ipa"), {"di,di,preposizione,of": ("prep", "/di/")}, kind="cils")


class NounTests(DictionaryTests):
    def test_articles(self):
        self.check(
            "display",
            {
                "lo studente,student": "lo studente",
                "l'amico,friend": "l'amico",
                "un’amica,friend": "l'amica",
                "lo gnocco,dumpling": "lo gnocco",
                "lo zaino,backpack": "lo zaino",
                "il bar,café": "il bar",
                "la mano,hand": "la mano",
                "il problema,problem": "il problema",
                "l'essere umano,human being": "l'essere umano",
            },
        )

    def test_a_noun_that_is_a_plural_has_a_plural_article(self):
        self.check(
            ("lemma", "display", "gender"),
            {
                "gli gnocchi,gnocchi": ("gnocchi", "gli gnocchi", "masculine"),
                "le nozze,wedding": ("nozze", "le nozze", "feminine"),
            },
        )

    def test_plurals(self):
        self.check(
            ("display", "plural"),
            {
                "l'uovo,egg": ("l'uovo", "uova"),
                "l'uomo,man": ("l'uomo", "uomini"),
                "l'amico,friend": ("l'amico", "amici"),
                "l'amica,friend": ("l'amica", "amiche"),
                "la mano,hand": ("la mano", "mani"),  # not the dialect plural mano
                "il problema,problem": ("il problema", "problemi"),
                # The same in the plural: none is made up.
                "la città,city": ("la città", None),
                "il bar,café": ("il bar", None),
            },
        )

    def test_a_plural_keeps_its_own_gender(self):
        for row, form in (("l'uovo,egg", "uova"), ("il dito,finger", "dita")):
            with self.subTest(row=row):
                found = self.look_up(row)
                forms = json.loads(found["forms_json"])["noun_forms"]
                self.assertEqual(found["gender"], "masculine")
                self.assertEqual({f["gender"] for f in forms if f["form"] == form}, {"feminine"})


class FormTests(DictionaryTests):
    def test_an_inflected_form_leads_to_its_own_word(self):
        self.check(
            ("lemma", "pos"),
            {
                "le uova,eggs": ("uovo", "noun"),
                "le dita,fingers": ("dito", "noun"),
                "le scarpe,shoes": ("scarpa", "noun"),
                "le amiche,friends": ("amica", "noun"),  # not amico, the adjective listed first
                "tante,many": ("tanto", "det"),
                "andiamo,we go": ("andare", "verb"),
            },
        )

    def test_a_word_of_its_own_is_never_taught_as_a_form_of_another(self):
        self.check(
            ("lemma", "pos", "ipa"),
            {
                "ti,ti,pronome,you": ("ti", "pron", "/ˈti/"),  # not tu
                "gli,gli,art. - pron.,the": ("gli", "article", "/ʎi/"),  # not la
                "tale,tale/i,aggettivo,such": ("tale", "adj", "/ˈta.le/"),  # not talo: such is a det there
            },
            kind="cils",
        )
        self.assertEqual(self.look_up("tale;4,6;ADJ;tale", "subtlex")["lemma"], "tale")
        # A verb form is one, even with an entry as something else.
        verb = lists.Item(raw="riso", lemma="riso", pos="verb", english="")
        self.assertFalse(lexicon._own_word(verb))

    def test_a_form_is_known_from_its_words_table_or_from_an_entry_of_its_own(self):
        found = [(lemma, pos) for lemma, pos, _tags in kaikki.lemmas_for("tante")]
        # Only the entry tante says it is an adjective too.
        self.assertEqual(found, [("tanto", "det"), ("tanto", "pron"), ("tanto", "adj")])

    def test_verbs_with_pronouns_are_words_of_their_own(self):
        for row, auxiliary, participle, io, tu in (
            ("andare,to go", "essere", "andato", "vado", "vai"),
            ("fidarsi,to trust", "essere", "fidatosi", "mi fido", "fidati"),
            ("andarsene,to leave", "essere", "andatosene", "me ne vado", "vattene"),
            # The dictionary has no table for this one: conjugated as ripensare is.
            ("ripensarci,to think again", "avere", "ripensatoci", "ci ripenso", "ripensaci"),
        ):
            with self.subTest(row=row):
                found = self.look_up(row, "verbs")
                info = json.loads(found["forms_json"])
                self.assertEqual((found["lemma"], found["pos"]), (row.split(",")[0], "verb"))
                self.assertEqual((info["auxiliary"], info["past_participle"]), (auxiliary, participle))
                self.assertEqual(info["forms"]["presente"]["io"], io)
                self.assertEqual(info["forms"]["imperativo"]["tu"], tu)

    def test_only_a_reflexive_verb_is_marked_so(self):
        for word, reflexive in (("fidarsi", True), ("andarsene", False), ("ripensare", False)):
            with self.subTest(word=word):
                info = json.loads(self.look_up(f"{word},x", "verbs")["forms_json"])
                self.assertIs(info["reflexive"], reflexive)


class SpellingTests(DictionaryTests):
    def test_accents_tell_words_apart(self):
        # Without English, as in the frequency list: the word as it is written.
        self.check(
            ("lemma", "display"),
            {
                "papa;4,1;NOM;papa": ("papa", "il papa"),
                "papà;5,9;NOM;papà": ("papà", "il papà"),
                "città;5,6;NOM;città": ("città", "la città"),
            },
            kind="subtlex",
        )
        self.check("lemma", {"però,but": "però", "il pero,pear tree": "pero"})

    def test_a_missing_accent_is_put_back_when_the_english_says_so(self):
        self.check(
            ("lemma", "pos"),
            {
                "perche,why": ("perché", "adv"),  # not perchè, a common misspelling
                "la citta,city": ("città", "noun"),
                "il papa,dad": ("papà", "noun"),
                "il papa,pope": ("papa", "noun"),
            },
        )

    def test_an_apostrophe_typed_for_an_accent_never_makes_it_another_word(self):
        for row, other in (("la citta',x", "citta"), ("e',x", "e")):  # a girl, and
            with self.subTest(row=row):
                self.assertNotEqual(self.look_up(row)["lemma"], other)

    def test_capitals(self):
        self.check(
            ("lemma", "display"),
            {
                "Lunedì,Monday": ("lunedì", "il lunedì"),
                "Il problema,problem": ("problema", "il problema"),
            },
        )
        self.check("lemma", {"sms;4;NOM;sms": "SMS"}, kind="subtlex")

    def test_phrases_stay_as_the_list_has_them(self):
        self.check(
            ("lemma", "pos", "display", "in_kaikki"),
            {
                "in bocca al lupo!,good luck!": ("in bocca al lupo!", "phrase", "in bocca al lupo!", 1),
                "Quanto costa?,how much is it?": ("Quanto costa?", "phrase", "Quanto costa?", 0),
                "buon viaggio,have a good trip": ("buon viaggio", "phrase", "buon viaggio", 0),
            },
        )

    def test_a_word_the_dictionary_lacks_keeps_what_the_list_says(self):
        self.check(
            ("lemma", "pos", "display", "gender", "plural", "in_kaikki"),
            {
                "la fiction,fiction": ("fiction", "noun", "la fiction", "feminine", None, 0),
                "lo spritz,spritz": ("spritz", "noun", "lo spritz", "masculine", None, 0),
                "smartworking,remote work": ("smartworking", "word", "smartworking", None, None, 0),
            },
        )


class CognateTests(DictionaryTests):
    def test_the_dictionarys_english_shows_a_look_alike(self):
        for row, rule in (("il problema,x", "similar spelling"), ("la mano,x", None), ("il bar,x", None)):
            with self.subTest(row=row):
                self.assertEqual(self.look_up(row).get("cognate_rule"), rule)

    def test_a_suffix_rule_is_named_only_when_it_makes_the_match(self):
        for italian, english, rule in (
            ("nazione", "nation", "-zione = -tion"),
            ("università", "university", "-ità = -ity"),
            ("possibile", "possible", "-bile = -ble"),
            ("problema", "problem", None),
        ):
            with self.subTest(italian=italian):
                score, found = cognate(italian, english)
                self.assertEqual(found, rule)
                self.assertGreaterEqual(score, 0.88)
        self.assertLess(cognate("stazione", "house")[0], 0.88)


class SyncTests(DictionaryTests):
    def sync(self, conn, *sources):
        with (
            patch.object(lists, "load", return_value=list(sources)),
            patch.object(lists, "validate", return_value=[]),
            patch.object(lexicon, "INPUTS_DIR", self.folder),
            patch("flashcards.paths.PROJECT_ROOT", self.folder),
        ):
            lexicon.sync(conn)

    def test_a_list_without_english_does_not_undo_the_choice_of_one_with_it(self):
        film = self.source("subtlex", "radio;4,9;NOM;radio", name="film")
        course = self.source("csv", "la radio,radio", "il riso,rice", name="course")
        frequency = self.source(
            "subtlex", "radio;4,9;NOM;radio", "riso;3,8;NOM;riso", "pesca;3,9;NOM;pesca", name="frequency"
        )
        conn = database(self)
        for run in ("first", "again"):
            self.sync(conn, film, course, frequency)
            words = {r["lemma"]: r for r in conn.execute("SELECT * FROM lexemes")}
            with self.subTest(run=run):
                radio, riso = words["radio"], words["riso"]
                self.assertEqual((radio["display"], radio["plural"]), ("la radio", None))
                self.assertIn("English radio", radio["etymology"])
                self.assertEqual((riso["display"], riso["plural"]), ("il riso", "risi"))
                self.assertIn("oryza", riso["etymology"])
                # How common they are, and an IPA the right entry lacks, still come from it.
                self.assertEqual((riso["zipf"], radio["ipa"]), (3.8, "/ˈra.djo/"))
                self.assertEqual(words["pesca"]["display"], "la pesca")


if __name__ == "__main__":
    unittest.main()
