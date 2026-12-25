import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from flashcards import kaikki, lexicon, lists, italian, notes, semantics, overrides, reconcile
from flashcards.domain import ListDef, Item
from .support import database, lexeme, desired

CASES = json.loads(Path(__file__).with_name("linguistic_cases.json").read_text())


class LinguisticCorpusTests(unittest.TestCase):
    def test_source_readers_preserve_expected_language_pos_and_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            for case in CASES["readers"]:
                with self.subTest(kind=case["kind"]):
                    path = Path(folder) / "fixture.csv"
                    path.write_text(case["body"])
                    rows = lists.read(ListDef("test", case["kind"], "Test", "Italian::Test", path))
                    self.assertEqual([(r.lemma, r.pos) for r in rows], [(case["lemma"], case["pos"])])
            # Subtitle token resolution is tested separately; the movie reader
            # must preserve its contextual evidence and count, not reclassify it.
            expected = Item(
                "succede", "succedere", "verb", context={"count": 2, "example": "Che cosa succede?"}
            )
            with patch("flashcards.srt.word_items", return_value=[expected]):
                item = lists.read(
                    ListDef("film", "movie", "Film", "Italian::Film", Path(folder) / "film.srt")
                )[0]
            self.assertEqual(item.context["count"], 2)
            self.assertEqual(item.lemma, "succedere")

    def test_number_and_plural_forms(self):
        for value, word in CASES["numbers"]:
            self.assertEqual(italian.number_words(value), word)
        for value, word in (
            (3, "tre"),
            (103, "centotré"),
            (23000, "ventitremila"),  # the accent only falls at the very end
            (1_000_003, "un milione tre"),  # a separate tre takes none
            (23_000_000, "ventitré milioni"),
            (1_000_000_000, "un miliardo"),
            (2_500_000_000, "due miliardi cinquecento milioni"),
            (180, "centottanta"),
            (21000, "ventunomila"),
        ):
            with self.subTest(value=value):
                self.assertEqual(italian.number_words(value), word)
        for word, gender, article in CASES["plural_articles"]:
            self.assertEqual(italian.definite_article(word, gender, True), article)

    def test_noun_display_articles(self):
        for word, gender, shown in (
            ("casa", "feminine", "la casa"),
            ("coma", "masculine", "il coma"),
            ("collega", "both", "il/la collega"),
            ("studente", "both", "lo/la studente"),
            ("artista", "both", "l'artista"),
            ("gennaio", "masculine", "gennaio"),  # months take no article
            ("Ottobre", None, "Ottobre"),
            ("internet", "both", "internet"),
            ("cosa", None, None),
        ):
            with self.subTest(word=word):
                self.assertEqual(italian.noun_display(word, gender), shown)

    def test_only_what_must_be_memorised_makes_a_verb_irregular(self):
        def verb(present, participle, future, **extra):
            persons = ("io", "tu", "lui_lei", "noi", "voi", "loro")
            forms = {
                "presente": dict(zip(persons, present.split(","), strict=True)),
                "futuro_semplice": {"io": future},
            }
            return {"past_participle": participle, "forms": forms, "irregular": True, **extra}

        for infinitive, info, expected in (
            ("dormire", verb("dormo,dormi,dorme,dormiamo,dormite,dormono", "dormito", "dormirò"), []),
            (
                "capire",
                verb("capisco,capisci,capisce,capiamo,capite,capiscono", "capito", "capirò"),
                ["-isc- verb"],
            ),
            ("cercare", verb("cerco,cerchi,cerca,cerchiamo,cercate,cercano", "cercato", "cercherò"), []),
            ("mangiare", verb("mangio,mangi,mangia,mangiamo,mangiate,mangiano", "mangiato", "mangerò"), []),
            ("sciare", verb("scio,scii,scia,sciamo,sciate,sciano", "sciato", "scierò"), []),
            (
                "conoscere",
                verb("conosco,conosci,conosce,conosciamo,conoscete,conoscono", "conosciuto", "conoscerò"),
                [],
            ),
            (
                "alzarsi",
                verb("mi alzo,ti alzi,si alza,ci alziamo,vi alzate,si alzano", "alzatosi", "mi alzerò"),
                [],
            ),
            ("andare", verb("vado,vai,va,andiamo,andate,vanno", "andato", "andrò"), ["irregular"]),
            (
                "vedere",
                verb("vedo,vedi,vede,vediamo,vedete,vedono", "visto", "vedrò"),
                ["irregular past participle", "irregular future"],
            ),
        ):
            with self.subTest(verb=infinitive):
                self.assertEqual(italian.irregularities(infinitive, info), expected)

    def test_subtitle_slips_are_tidied_and_names_kept(self):
        for line, shown in (
            ("Un po 'di succo", "Un po' di succo"),
            ("tranquillo per un po '.", "tranquillo per un po'."),
            ("un ingegnere In una fabbrica, a Milano", "un ingegnere in una fabbrica, a Milano"),
            ("Ciao, Pietro. Non ne ho", "Ciao, Pietro. Non ne ho"),
            ('è durato il sonno ",', "è durato il sonno"),
        ):
            with self.subTest(line=line):
                self.assertEqual(lexicon.tidy_line(line), shown)

    def test_everyday_verb_forms_win_over_less_used_variants(self):
        io = ["first-person", "indicative", "present", "singular"]
        future = ["first-person", "future", "indicative", "singular"]
        for verb, forms, tense, expected in (
            ("eseguire", [("eseguìsco", io), ("eséguo", io)], "presente", "eseguo"),
            ("prevedere", [("prevedrò", future), ("prevederò", future)], "futuro_semplice", "prevederò"),
            ("vedere", [("vedrò", future)], "futuro_semplice", "vedrò"),
            ("riavere", [("riò", io)], "presente", "riò"),
        ):
            with self.subTest(verb=verb):
                entry = {"word": verb, "forms": [{"form": f, "tags": t} for f, t in forms]}
                self.assertEqual(kaikki.verb_info(entry)["forms"][tense]["io"], expected)
        participles = [{"form": f, "tags": ["participle", "past"]} for f in ("riflèsso", "riflettùto")]
        info = kaikki.verb_info({"word": "riflettere", "forms": participles})
        self.assertEqual(info["past_participle"], "riflettuto")

    def test_participles_and_articles_of_awkward_words(self):
        self.assertEqual(italian.plain_participle("cavatosela", "cavarsela"), "cavata")
        self.assertEqual(italian.plain_participle("statoci", "esserci"), "stato")
        self.assertEqual(italian.plain_participle("lavatosi", "lavarsi"), "lavato")
        self.assertEqual(italian.definite_article("chef", "masculine", True), "gli")
        self.assertEqual(italian.definite_article("chilo", "masculine"), "il")

    def test_adjectives_list_every_form(self):
        def forms(word, *given, tags=()):
            entry = {
                "word": word,
                "forms": [{"form": f, "tags": t} for f, t in given],
                "senses": [{"tags": list(tags)}],
            }
            return " ".join(kaikki.adjective_forms(entry).values())

        nuovo = (
            ("nuova", ["feminine"]),
            ("nuovi", ["masculine", "plural"]),
            ("nuove", ["feminine", "plural"]),
        )
        self.assertEqual(forms("nuovo", *nuovo, ("nova", ["feminine", "archaic"])), "nuovo nuova nuovi nuove")
        self.assertEqual(
            forms("importante", ("importanti", ["plural"])), "importante importante importanti importanti"
        )
        self.assertEqual(forms("grande"), "grande grande grandi grandi")  # Wiktionary lists no forms
        self.assertEqual(forms("blu", tags=["invariable"]), "blu")

    def test_final_accents_survive_on_two_syllable_words(self):
        # "ioè" looks like one vowel cluster, but o and è are separate syllables.
        for written, shown in (
            ("cioè", "cioè"),
            ("Noè", "Noè"),
            ("ciò", "ciò"),
            ("può", "può"),
            ("già", "già"),
            ("pò", "po"),  # a monosyllable standard spelling writes without an accent
            ("perché", "perché"),
        ):
            with self.subTest(word=written):
                self.assertEqual(italian.normalise_spelling(written), shown)

    def test_invalid_published_event_drill_is_removed_even_when_studied(self):
        c = database(self)
        lexeme(
            c,
            pos="verb",
            lemma="succedere",
            forms=json.dumps({"forms": {"presente": {"io": "succedo", "lui_lei": "succede"}}}),
        )
        overrides.save_senses(c, "x", [{"prompt": "to happen"}], "human")
        c.commit()
        sense = semantics.primary(c, "x")
        c.execute(
            "INSERT INTO form_prompts(lexeme_id,tense,person,english,source_id) VALUES('x','presente','io','I happen',?)",
            (sense["source_id"],),
        )
        c.commit()
        fields = desired(c, key="form:x:presente:io")
        old = reconcile.AnkiNote(
            10,
            fields["Key"],
            fields,
            ["fc::owned"],
            [100],
            {"Italian::Test"},
            cards_info={100: {"type": 2, "reps": 20}},
        )
        with patch.object(notes, "full_form_verbs", return_value={"x"}):
            generated = notes.candidates(c).notes
        self.assertNotIn("form:x:presente:io", {n["key"] for n in generated})
        with (
            patch.object(reconcile, "owned_notes", return_value=[old]),
        ):
            planned = reconcile.build_plan(c, anki_media=set())
        self.assertNotIn(100, planned.suspend)
        self.assertEqual(planned.retire, [old])
        self.assertIsNone(planned.retire_dependencies[10])

    def test_materialized_examples_cover_every_card_type(self):
        c = database(self)
        lexeme(c, "home")
        overrides.save_senses(c, "home", [{"prompt": "house"}], "human")
        lexeme(c, "greeting", pos="phrase", lemma="Buongiorno!")
        overrides.save_senses(c, "greeting", [{"prompt": "Good morning!"}], "human")
        lexeme(
            c,
            "speak",
            pos="verb",
            lemma="parlare",
            forms=json.dumps({"forms": {"presente": {"io": "parlo"}}}),
        )
        overrides.save_senses(c, "speak", [{"prompt": "to speak"}], "human")
        source = semantics.primary(c, "speak")["source_id"]
        c.execute(
            "INSERT INTO form_prompts(lexeme_id,tense,person,english,source_id) VALUES('speak','presente','io','I speak / I am speaking',?)",
            (source,),
        )
        for word, english in [("azione", "action"), ("nazione", "nation"), ("stazione", "station")]:
            lexeme(c, word, lemma=word)
            overrides.save_senses(c, word, [{"prompt": english}], "human")
            c.execute("UPDATE lexemes SET cognate_rule='-zione = -tion' WHERE id=?", (word,))
        c.execute("INSERT INTO mistakes(id,italian,english) VALUES('m','Ho fame','I am hungry')")
        c.commit()
        with patch.object(notes, "full_form_verbs", return_value={"speak"}):
            rows = notes.candidates(c).notes
        self.assertEqual(
            {r["card_type"] for r in rows}, {"vocab", "phrase", "form", "nphrase", "cognate", "mistake"}
        )
        fields = {r["key"]: r["fields"] for r in rows}
        self.assertEqual(fields["vocab:home:0"]["Italian"], "la casa")
        self.assertEqual(fields["phrase:greeting:0"]["English"], "Good morning!")
        self.assertEqual(fields["form:speak:presente:io"]["English"], "I speak / I am speaking")
        self.assertEqual(fields["nphrase:home:poss-loro:plural"]["Italian"], "le loro case")
        self.assertEqual(fields["mistake:m"]["English"], "I am hungry")
        station = fields["cognate:stazione"]
        self.assertEqual((station["English"], station["Hint"]), ("station", ""))
        self.assertIn("-zione = -tion", station["Details"])

    def test_a_noun_for_men_and_women_shows_both_plurals(self):
        for plural, gender, shown in (
            ("azzardi", "masculine", "gli azzardi"),
            ("poesie", "feminine", "le poesie"),
            ("clienti", "both", "i/le clienti"),
            ("insegnanti", "both", "gli/le insegnanti"),
            ("turisti / turiste", "both", "i turisti / le turiste"),
        ):
            with self.subTest(plural=plural):
                self.assertEqual(italian.plural_display(plural, gender), shown)

    def test_a_noun_in_a_has_a_plural_for_men_and_one_for_women(self):
        conn = database(self)
        for lid, lemma, plural in (("c", "collega", "colleghi"), ("k", "cliente", "clienti")):
            lexeme(conn, lid, lemma=lemma)
            conn.execute("UPDATE lexemes SET plural=?, gender='both' WHERE id=?", (plural, lid))
            overrides.save_senses(conn, lid, [{"prompt": "person"}], "claude:test")
        b = notes._Builder(conn)
        shown = {
            r["lemma"]: b._details(r)[0].split("plural: ")[1] for r in conn.execute("SELECT * FROM lexemes")
        }
        self.assertEqual(shown["collega"], "i colleghi / le colleghe")
        self.assertNotIn("/ le", shown["cliente"])

    def test_verbs_whose_pronouns_are_already_elided(self):
        self.assertEqual(italian.contracted("aspettarsela", "me l'aspetto"), "me l'aspetto")
        self.assertEqual(italian.contracted("avercela", "ce la ho"), "ce l'ho")
        self.assertIsNone(italian._clitic("gettare perle ai porci"))

    def test_attached_pronouns_do_not_make_a_verb_irregular(self):
        present = (
            "ce la metto",
            "ce la metti",
            "ce la mette",
            "ce la mettiamo",
            "ce la mettete",
            "ce la mettono",
        )
        persons = ("io", "tu", "lui_lei", "noi", "voi", "loro")
        info = {
            "past_participle": "messacela",
            "irregular": True,
            "forms": {
                "presente": dict(zip(persons, present, strict=True)),
                "futuro_semplice": {"io": "ce la metterò"},
            },
        }
        self.assertEqual(italian.irregularities("mettercela", info), ["irregular past participle"])

    def test_adjectives_without_a_dictionary_entry_get_their_regular_forms(self):
        for word, shown in (
            ("ferito", "ferito ferita feriti ferite"),
            ("tuo", "tuo tua tuoi tue"),
            ("poco", "poco poca pochi poche"),
            ("quello", "quel/quello quella quei/quegli quelle"),
            ("nessuno", "nessuno nessuna"),
            ("entrambi", "entrambi entrambe"),
            # One form, or a plural the ending doesn't tell (-chi or -ci): nothing is guessed.
            *((word, "") for word in ("ogni", "ex", "mini", "qualche", "diciotto", "simpatico", "serio")),
        ):
            with self.subTest(word=word):
                self.assertEqual(" ".join(italian.adjective_forms(word).values()), shown)

    def test_verbs_with_one_pronoun(self):
        for verb, aux, participle, person, shown in (
            ("smetterla", "avere", "smessola", "io", ("l'ho smessa",) * 2),
            ("dirne", "avere", "dettone", "io", ("ne ho detto",) * 2),  # never n'ho
            ("metterci", "avere", "messoci", "tu", ("ci hai messo",) * 2),  # never c'hai
            ("volerci", "essere", "volutoci", "lui_lei", ("c'è voluto/a", "c'è voluto")),
            ("esserci", "essere", "statoci", "loro", ("ci sono stati/e", "ci sono stati")),
        ):
            with self.subTest(verb=verb):
                self.assertEqual(italian.pair_compound(verb, aux, "presente", participle, person), shown)
        self.assertEqual(italian.pair_progressive("smetterla", "smettendola", "noi"), "la stiamo smettendo")
        self.assertEqual(italian.plain_participle("smessola", "smetterla"), "smessa")
        for verb, form, shown in (
            ("esserci", "ci è", "c'è"),
            ("esserci", "ci era", "c'era"),
            ("esserci", "ci sono", "ci sono"),
            ("avercela", "ce la ho", "ce l'ho"),
            ("averne", "ne ho", "ne ho"),
            ("smetterla", "smettila", "smettila"),
            ("lavarsi", "ci alziamo", "ci alziamo"),
        ):
            with self.subTest(form=form):
                self.assertEqual(italian.contracted(verb, form), shown)

    def test_an_infinitive_with_pronouns_is_conjugated_as_its_plain_verb(self):
        def entry(word, participle="", gerund="", forms=()):
            tables = [
                (participle, ["participle", "past"]),
                (gerund, ["gerund"]),
                ("avére", ["auxiliary"]),
                *forms,
            ]
            return {"word": word, "forms": [{"form": f, "tags": t} for f, t in tables] if forms else []}

        def commands(tu, lei, noi, voi):
            return [
                (tu, ["imperative", "second-person", "singular"]),
                (lei, ["formal", "imperative", "second-person-semantically", "singular"]),
                (noi, ["first-person", "imperative", "plural"]),
                (voi, ["imperative", "plural", "second-person"]),
            ]

        io = ["first-person", "indicative", "present", "singular"]
        plain = {
            "dire": entry(
                "dire", "détto", "dicèndo", [("dìco", io), *commands("dì", "dìca", "diciàmo", "dìte")]
            ),
            "mettere": entry(
                "mettere", "mésso", "mettèndo", [("métto", io), *commands("métti", "métta", "mettiàmo", "mettéte")]
            ),
        }  # fmt: skip
        with patch.object(kaikki, "entries", lambda word, pos: [plain[word]] if word in plain else []):
            dirne = kaikki.verb_info(entry("dirne"))
            mettercela = kaikki.verb_info(entry("mettercela"))
            self.assertEqual(kaikki.verb_info(entry("vattelappesca"))["forms"], {})
        self.assertEqual(dirne["forms"]["presente"], {"io": "ne dico"})
        self.assertEqual(
            dirne["forms"]["imperativo"],
            {"tu": "dinne", "Lei": "ne dica", "noi": "diciamone", "voi": "ditene"},
        )
        self.assertEqual((dirne["auxiliary"], dirne["past_participle"]), ("avere", "dettone"))
        self.assertEqual(
            list(mettercela["forms"]["imperativo"].values()),
            ["metticela", "ce la metta", "mettiamocela", "mettetecela"],
        )
        self.assertEqual(
            italian.pair_compound("mettercela", "avere", "presente", mettercela["past_participle"], "io")[0],
            "ce l'ho messa",
        )

    def test_a_mixed_verbs_auxiliary_follows_the_meaning_taught(self):
        def usage(lemma, prompt, construction="", tags=(), function="", features=None):
            chosen = {"source_id": "s", "tags": list(tags), "context": {"cils_function": function}}
            sense = {
                "prompt": prompt,
                "source_id": "s",
                "context": json.dumps(
                    {"candidates": [chosen, {"source_id": "other", "tags": ["transitive"]}]}
                ),
                "features": json.dumps(features or {"auxiliary": "", "construction": construction}),
            }
            return semantics.usage({"lemma": lemma, "forms_json": '{"auxiliary": "both"}'}, sense)

        both = "transitive (avere) or intransitive (essere)"
        for lemma, prompt, extra, auxiliary in (
            ("cambiare", "to change", {"construction": both, "function": "verbo transitivo"}, "avere"),
            ("passare", "to pass", {"construction": both, "tags": ["ambitransitive"]}, "avere"),
            ("passare", "to spend (time)", {}, "avere"),
            ("passare", "to go by", {"construction": "intransitive"}, "essere"),
            ("saltare", "to jump", {"construction": "intransitive or transitive"}, "avere"),
            ("convivere", "to live together", {}, "avere"),
            ("rotolare", "to roll", {"construction": "transitive"}, "avere"),
            # What Claude, the audit or you decided is never second-guessed.
            ("passare", "to pass", {"features": {"auxiliary": "essere"}}, "essere"),
            # Nothing settles it: no guess.
            ("rotolare", "to roll", {"construction": both, "tags": ["intransitive"]}, ""),
        ):
            with self.subTest(lemma=lemma, prompt=prompt):
                self.assertEqual(usage(lemma, prompt, **extra).get("auxiliary"), auxiliary)
        # "I changed" alone would also be sono cambiato, and "I changed it" is l'ho cambiato.
        self.assertIn("I have changed (something)", usage("cambiare", "to change", both)["construction"])
        self.assertEqual(usage("saltare", "to jump", "intransitive")["construction"], "intransitive")

    def test_the_infinitive_card_says_when_each_auxiliary_is_used(self):
        def label(lemma, prompt, auxiliary, dictionary="both"):
            sense = {"prompt": prompt, "features": json.dumps({"auxiliary": auxiliary})}
            forms = json.dumps({"auxiliary": dictionary})
            return semantics.auxiliary_label({"lemma": lemma, "forms_json": forms}, sense)

        self.assertEqual(
            label("bruciare", "to burn", "avere"),
            "avere when someone does it, essere when it happens by itself",
        )
        self.assertEqual(label("salire", "to go up", "essere"), "essere with no object, avere with an object")
        self.assertEqual(label("piovere", "to rain", "essere"), "essere or avere")
        self.assertEqual(label("continuare", "to continue", "avere"), "avere for people, essere for things")
        self.assertEqual(label("crescere", "to grow up", "essere"), "essere")  # avere: to raise
        self.assertEqual(label("passare", "to spend (time)", "avere"), "avere")  # another meaning
        self.assertIsNone(label("competere", "to compete", "", "-"))
