"""A line of a list file → the word, part of speech and article it stands for."""

import tempfile
import unittest
from pathlib import Path

from flashcards import lists
from flashcards.domain import ListDef


class ListRowTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "list.csv"

    def read(self, kind, header, *rows, encoding="utf-8", **extras):
        self.path.write_bytes(("\n".join((header, *rows)) + "\n").encode(encoding))
        return lists.read(ListDef("list", kind, "List", "Italian::List", self.path, extras=extras))

    def check(self, kind, header, cases):
        """Each line → (lemma, part of speech, the gender its article shows)."""
        for row, expected in cases.items():
            with self.subTest(row=row):
                (item,) = self.read(kind, header, row)
                self.assertEqual((item.lemma, item.pos, item.gender), expected)

    def test_word_list(self):
        self.check(
            "csv",
            "italian,english",
            {
                "il cane,dog": ("cane", "noun", "masculine"),
                "gli occhiali,glasses": ("occhiali", "noun", "masculine"),
                "un'amica,friend": ("amica", "noun", "feminine"),
                "l’acqua,water": ("acqua", "noun", None),  # l' is either gender
                "lo studente/la studentessa,student": ("studente", "noun", "masculine"),
                "il/la collega,colleague": ("collega", "noun", "masculine"),
                "i/le clienti,customers": ("clienti", "noun", "masculine"),
                "bello/a/i/e,beautiful": ("bello", None, None),
                "sei (6),six": ("sei", None, None),
                "Ciao!,hi": ("ciao", None, None),
                "lavarsi,to wash": ("lavarsi", None, None),
                "Come stai?,how are you?": ("Come stai?", "phrase", None),
                "avere bisogno di…,to need": ("avere bisogno di…", "phrase", None),
                "la prima volta,the first time": ("la prima volta", "phrase", None),
                "il gatto/la gatta,cat": ("gatto", "noun", "masculine"),
                # Two expressions, or a note that belongs to one: kept whole.
                "buongiorno / buonasera,good day": ("buongiorno / buonasera", "phrase", None),
                "la strada / la via,street": ("la strada / la via", "phrase", None),
                "il direttore/la direttrice,manager": ("direttore", "noun", "masculine"),
                "il duomo/la cattedrale,cathedral": ("il duomo/la cattedrale", "phrase", None),
                "il pane/la pasta,bread / pasta": ("il pane/la pasta", "phrase", None),
                "il libro/i libri,book": ("il libro/i libri", "phrase", None),
                "avere fame/la sete,to be hungry": ("avere fame/la sete", "phrase", None),
                "a presto (ciao),see you soon": ("a presto (ciao)", "phrase", None),
            },
        )

    def test_course_list(self):
        self.check(
            "cils",
            "italian_original,italian,function,english",
            {
                "destra,la destra,sostantivo,right": ("destra", "noun", "feminine"),
                "amico/a,l'amico,sostantivo,friend": ("amico", "noun", None),
                "alimentari,gli alimentari,sostantivo plurale,groceries": ("alimentari", "noun", "masculine"),
                "ricco,ricco/a/chi/che,aggettivo,rich": ("ricco", "adj", None),
                "separare/si,separare,v.t. – v.rifl. recip.,separate": ("separare", "verb", None),
                "alzarsi,alzarsi,verbo riflessivo,to get up": ("alzarsi", "verb", None),
                # Used as several parts of speech: the first is the one meant.
                "senza,senza,prep. - avv.,without": ("senza", "prep", None),
                "salute,salute,s.f. - inter.,health": ("salute", "noun", None),
                "ecco,ecco,locuzione,here is": ("ecco", "phrase", None),
                # Not a part of speech: the dictionary has to say.
                "auto,auto,mobile,car": ("auto", None, None),
            },
        )

    def test_a_course_row_showing_the_noun_teaches_it_beside_the_adjective(self):
        for row, expected in {
            "dolce,il dolce,aggettivo - sostantivo,dessert": [("dolce", "adj"), ("dolce", "noun")],
            "aiuto,l'aiuto,interiezione - sostantivo,help": [("aiuto", "intj"), ("aiuto", "noun")],
            # No article: the noun isn't what the row shows.
            "giovane,giovane,aggettivo - sostantivo,young": [("giovane", "adj")],
            "gelato,il gelato,sostantivo - aggettivo,ice cream": [("gelato", "noun")],
        }.items():
            with self.subTest(row=row):
                items = self.read("cils", "italian_original,italian,function,english", row)
                self.assertEqual([(i.lemma, i.pos) for i in items], expected)
                self.assertEqual({i.raw for i in items}, {row.split(",")[1]})

    def test_every_function_the_course_lists_use(self):
        for function, pos in {
            "agg. - pron.": "adj",
            "articolo": "article",
            "art. - pron.": "article",
            "avverbio - preposizione": "adv",
            "avv - cong.": "adv",
            "congiunzione": "conj",
            "interiezione - sostantivo": "intj",
            "preposizione": "prep",
            "pronome - aggettivo": "pron",
            "s.m. - prep. - agg.": "noun",
            "v.int. - s.m.": "verb",
            "verbo transitivo": "verb",
        }.items():
            with self.subTest(function=function):
                self.assertEqual(lists.cils_pos(function), pos)

    def test_verb_and_expression_lists(self):
        self.check("verbs", "italian,english", {"Fidarsi ,to trust": ("fidarsi", "verb", None)})
        (item,) = self.read("avere", "italian,english", "avere fame,to be hungry")
        self.assertEqual(
            (item.lemma, item.pos, item.display, item.english),
            ("avere fame", "phrase", "avere fame", "to be hungry"),
        )

    def test_frequency_list_takes_each_word_once_and_skips_what_is_not_one(self):
        items = self.read(
            "subtlex",
            "wordform;zipf;dom_pos;dom_lemma",
            ".;8,2;SENT;.",
            "è;7,4;VER;essere",
            "sono;7,1;VER;essere",
            "x;5,1;NOM;x",
            "po';5,0;ADV;po'",
            "blah;4,9;NOM;<unknown>",
            "Città;4,8;NOM;Città",
            "città;4,7;NOM;città",
        )
        self.assertEqual([(i.lemma, i.pos) for i in items], [("essere", "verb"), ("città", "noun")])
        self.assertEqual([i.context["freq_rank"] for i in items], [2, 7])  # its line in the file
        self.assertEqual([i.context["zipf"] for i in items], [7.4, 4.8])

    def test_spelling(self):
        self.check(
            "csv",
            "italian,english",
            {
                "la càmera,room": ("camera", "noun", "feminine"),  # a stress mark isn't spelling
                "la città,city": ("città", "noun", "feminine"),
                "Lunedì,Monday": ("lunedì", None, None),
                "la TV,TV": ("TV", "noun", "feminine"),  # an abbreviation keeps its capitals
                "OK,OK": ("OK", None, None),
            },
        )

    def test_a_file_saved_by_an_old_windows_program_keeps_its_accents(self):
        (item,) = self.read("csv", "italian,english", "la città,city", encoding="cp1252")
        self.assertEqual(item.lemma, "città")

    def test_empty_lines_have_no_word(self):
        items = self.read("csv", "italian,english", ",nothing", "il cane,dog")
        self.assertEqual([i.lemma for i in items], ["cane"])


if __name__ == "__main__":
    unittest.main()
