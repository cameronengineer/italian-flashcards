import json
import threading
import unittest
from unittest.mock import patch

from flashcards import job_planning
from flashcards import lexicon, notes, queue
from .support import database, lexeme

LINE = "Sono andato da Grana in due ore e 37 minuti. Ottima corsa."
WORDS = [
    {"it": "Sono", "en": "I-am"},
    {"it": "andato", "en": "gone"},
    {"it": "da", "en": "from"},
    {"it": "Grana", "en": "Grana"},
    {"it": "in", "en": "in"},
    {"it": "due", "en": "two"},
    {"it": "ore", "en": "hours"},
    {"it": "e", "en": "and"},
    {"it": "37", "en": "37"},
    {"it": "minuti.", "en": "minutes."},
    {"it": "Ottima", "en": "Excellent"},
    {"it": "corsa.", "en": "run."},
]


def film_word(conn, lid, lemma):
    lexeme(conn, lid, lemma=lemma)
    conn.execute(
        "UPDATE list_items SET context=? WHERE lexeme_id=?",
        (json.dumps({"example": f'"{LINE}"', "example_at": "1:49:33"}), lid),
    )
    conn.commit()


def judge(conn, line, ok=True):
    conn.execute(
        "INSERT INTO film_lines(key, italian, ok, reason) VALUES(?,?,?,?)",
        (lexicon.film_line_key(line), line, int(ok), None if ok else "broken"),
    )


class FilmLineTests(unittest.TestCase):
    def test_a_line_is_checked_before_it_is_glossed(self):
        c = database(self)
        film_word(c, "a", "corsa")
        kinds = "SELECT kind FROM ai_jobs WHERE kind LIKE 'film%' AND status='pending'"
        with (
            patch.object(job_planning, "_lexeme_payload", side_effect=lambda conn, lx: {"id": lx["id"]}),
            patch.object(queue.kaikki, "version", return_value="v"),
        ):
            queue.plan(c)
            self.assertEqual([r[0] for r in c.execute(kinds)], ["film_line"])
            c.execute("UPDATE ai_jobs SET status='done'")
            judge(c, LINE)
            queue.plan(c)
            self.assertEqual([r[0] for r in c.execute(kinds)], ["film_gloss"])

    def test_a_broken_line_leaves_every_card_and_the_next_one_takes_its_place(self):
        c = database(self)
        good = "La corsa è stata bellissima."
        film_word(c, "a", "corsa")
        film_word(c, "b", "ottimo")
        context = {"example": LINE, "example_at": "0:01:00", "more_examples": [[good, "0:02:00"]]}
        c.execute("UPDATE list_items SET context=? WHERE lexeme_id='a'", (json.dumps(context),))
        self.assertEqual(lexicon.film_examples(c)["a"]["example"], LINE)
        judge(c, LINE, ok=False)
        found = lexicon.film_examples(c)
        self.assertEqual((found["a"]["example"], found["a"]["example_at"]), (good, "0:02:00"))
        self.assertNotIn("b", found)
        self.assertEqual(notes._Builder(c).example_field("a"), "")  # not checked and glossed yet

    def test_a_word_whose_lines_keep_being_rejected_gets_no_example(self):
        from flashcards import overrides

        c = database(self)
        film_word(c, "a", "successo")
        lines = ["Che è successo?", "Ma sai cosa è successo?", "Non è successo niente."]
        context = {"example": lines[0], "more_examples": [[text, "0:02:00"] for text in lines[1:]]}
        c.execute("UPDATE list_items SET context=? WHERE lexeme_id='a'", (json.dumps(context),))
        overrides.set_override(c, "a", "dropped_examples", lines[:1], author="audit")
        self.assertEqual(lexicon.film_examples(c)["a"]["example"], lines[1])
        overrides.set_override(c, "a", "dropped_examples", lines[:2], author="audit")
        self.assertNotIn("a", lexicon.film_examples(c))

    def test_a_broken_verdict_needs_a_reason(self):
        with self.assertRaises(ValueError):
            queue._check_film_line({}, {"ok": False, "reason": " "})
        queue._check_film_line({}, {"ok": True, "reason": ""})

    def test_the_line_on_the_card_loses_its_own_quotes(self):
        self.assertEqual(lexicon.film_line(f'  "{LINE}"\n'), LINE)

    def test_one_job_per_distinct_line_and_none_once_glossed(self):
        c = database(self)
        film_word(c, "a", "corsa")
        film_word(c, "b", "ottimo")  # same line, different word
        judge(c, LINE)
        with (
            patch.object(job_planning, "_lexeme_payload", side_effect=lambda conn, lx: {"id": lx["id"]}),
            patch.object(queue.kaikki, "version", return_value="v"),
        ):
            queue.plan(c)
            jobs = c.execute("SELECT subject, payload FROM ai_jobs WHERE kind='film_gloss'").fetchall()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(json.loads(jobs[0]["payload"])["italian"], LINE)
            c.execute(
                "INSERT INTO film_glosses(key, italian, words) VALUES(?,?,?)",
                (lexicon.film_line_key(LINE), LINE, json.dumps(WORDS)),
            )
            c.execute("UPDATE ai_jobs SET status='done' WHERE kind='film_gloss'")
            queue.plan(c)
        self.assertEqual(
            c.execute("SELECT count(*) FROM ai_jobs WHERE kind='film_gloss' AND status='pending'").fetchone()[
                0
            ],
            0,
        )


class FilmGlossAnswerTests(unittest.TestCase):
    def job(self, c):
        key = lexicon.film_line_key(LINE)
        c.execute(
            "INSERT INTO ai_jobs(kind,subject,payload) VALUES('film_gloss',?,?)",
            (key, json.dumps({"id": key, "italian": LINE})),
        )
        c.commit()
        return key, c.execute("SELECT * FROM ai_jobs").fetchone()

    def run_batch(self, c, job, words):
        class Fake:
            def run(self, task, refresh=False, validate_result=None):
                result = {"lines": [{"id": job["subject"], "words": words}]}
                if validate_result:
                    validate_result(result)
                return result

        return queue._run_text_batch(Fake(), "film_gloss", [job], c, threading.Lock())

    def test_a_gloss_that_skips_a_word_is_rejected(self):
        c = database(self)
        _key, job = self.job(c)
        skipped = [w for w in WORDS if w["it"] != "andato"]
        with self.assertRaises(ValueError):
            self.run_batch(c, job, skipped)
        self.assertEqual(c.execute("SELECT count(*) FROM film_glosses").fetchone()[0], 0)

    def test_a_full_gloss_is_saved_and_shown_on_the_card(self):
        c = database(self)
        key, job = self.job(c)
        self.assertEqual(self.run_batch(c, job, WORDS), 1)
        self.assertEqual(json.loads(c.execute("SELECT words FROM film_glosses").fetchone()[0]), WORDS)
        film_word(c, "a", "corsa")
        field = notes._Builder(c).example_field("a")
        self.assertIn("“Sono andato", field)  # outer quotes from the subtitle are gone
        self.assertIn(
            "word for word: I-am gone from Grana in two hours and 37 minutes. Excellent run.", field
        )
        self.assertEqual(key, lexicon.film_line_key(f'"{LINE}"'))


class VersionBumpTests(unittest.TestCase):
    def test_plan_is_stable_and_a_task_version_bump_redoes_hints_and_film_lines(self):
        from dataclasses import replace

        from flashcards import overrides

        c = database(self)
        film_word(c, "a", "corsa")
        judge(c, LINE)
        lexeme(c, "b", lemma="gara")
        for lid in ("a", "b"):  # two words, one English prompt → a hint group
            overrides.save_senses(c, lid, [{"prompt": "race", "hint": "given"}], "claude:test")
        c.commit()

        def pending(kind):
            return c.execute(
                "SELECT count(*) FROM ai_jobs WHERE kind=? AND status='pending'", (kind,)
            ).fetchone()[0]

        with (
            patch.object(job_planning, "_lexeme_payload", side_effect=lambda conn, lx: {"id": lx["id"]}),
            patch.object(queue.kaikki, "version", return_value="v"),
        ):
            queue.plan(c)
            self.assertEqual((pending("film_gloss"), pending("disambiguate")), (1, 1))
            c.execute(
                "INSERT INTO film_glosses(key, italian, words) VALUES(?,?,?)",
                (lexicon.film_line_key(LINE), LINE, json.dumps(WORDS)),
            )
            c.execute("UPDATE ai_jobs SET status='done'")
            queue.plan(c)
            queue.plan(c)
            self.assertEqual((pending("film_gloss"), pending("disambiguate")), (0, 0))
            bumped = replace(queue.settings, ai=replace(queue.settings.ai, task_version="999"))
            with patch.object(queue, "settings", bumped):
                queue.plan(c)
                # Words and film lines are redone first; hints depend on the new prompts.
                self.assertEqual((pending("lexeme_enrich"), pending("film_gloss")), (2, 1))
                c.execute("UPDATE lexemes SET status='ready'")  # the words come back from Claude
                c.execute("UPDATE ai_jobs SET status='done' WHERE kind='lexeme_enrich'")
                queue.plan(c)
                self.assertEqual(pending("disambiguate"), 1)


class ExamplesOnlyFilmTests(unittest.TestCase):
    """A film lends its lines to other decks' cards but has no cards or deck of its own."""

    def setUp(self):
        from flashcards import overrides

        self.c = database(self)
        lexeme(self.c, "x", lemma="casa")  # in the Test list and the film
        lexeme(self.c, "y", lemma="porta")  # only in the film
        self.c.execute("DELETE FROM list_items WHERE lexeme_id='y'")
        self.c.execute(
            "INSERT INTO lists(id,kind,title,deck,settings) VALUES('film','movie','Film','Cam''s Decks - Italiano Movies Film',"
            '\'{"examples_only": true, "recognition_only": true}\')'
        )
        for lid, rank in (("x", 1), ("y", 2)):
            self.c.execute(
                "INSERT INTO list_items(list_id,lexeme_id,rank,raw,context) VALUES('film',?,?,?,?)",
                (lid, rank, lid, json.dumps({"example": LINE, "count": 1})),
            )
        self.c.execute("UPDATE lexemes SET in_kaikki=1")
        overrides.save_senses(self.c, "x", [{"prompt": "house"}], "claude:test")
        overrides.save_senses(self.c, "y", [{"prompt": "door"}], "claude:test")
        self.c.commit()

    def build(self):
        with patch.object(notes, "image_exists", return_value=True):
            notes.build(self.c)
        return {r["key"]: r for r in self.c.execute("SELECT * FROM v4_notes WHERE card_type='vocab'")}

    def test_the_film_has_no_cards_but_its_line_shows_on_other_decks(self):
        self.c.execute(
            "INSERT INTO film_glosses(key, italian, words) VALUES(?,?,?)",
            (lexicon.film_line_key(LINE), LINE, json.dumps(WORDS)),
        )
        self.c.commit()
        built = self.build()
        self.assertEqual(sorted(built), ["vocab:x:0"])
        self.assertEqual(built["vocab:x:0"]["deck"], "Cam's Decks - Italiano Test")
        self.assertIn("Grana", json.loads(built["vocab:x:0"]["fields_json"])["Example"])
        self.assertIn("list::film", built["vocab:x:0"]["tags"].split())

    def test_film_only_words_get_no_ai_work(self):
        from flashcards.planning import CARD_ROOTS, study_order

        self.assertEqual({r[0] for r in self.c.execute(CARD_ROOTS)}, {"x"})
        self.assertNotIn("y", study_order(self.c, with_knowledge=False))

    def test_planning_skips_film_only_words_even_ignored_ones(self):
        # A film-only word Claude had ignored used to crash planning (no study order).
        self.c.execute("UPDATE lexemes SET ignored='not useful' WHERE id='y'")
        self.c.commit()
        with (
            patch.object(job_planning, "_lexeme_payload", side_effect=lambda conn, lx: {"id": lx["id"]}),
            patch.object(queue.kaikki, "version", return_value="v"),
            patch.object(job_planning, "image_exists", return_value=True),
        ):
            queue.plan(self.c)
        subjects = {r[0] for r in self.c.execute("SELECT subject FROM ai_jobs")}
        self.assertNotIn("y", subjects)

    def test_film_deck_notes_have_a_reason_to_leave_anki(self):
        from flashcards.reconcile import _StaleReasons

        self.c.execute("UPDATE lexemes SET key_list='film' WHERE id='y'")
        stale = _StaleReasons(self.c)
        self.assertIn("examples only", stale.reason("vocab:x:0@film"))
        self.assertIn("examples only", stale.reason("vocab:y:0"))
        self.assertIsNone(stale.reason("vocab:x:0@test"))
        # …and a film-only word keeps no drills: noun phrases, verb forms, cognates.
        self.assertIn("examples only", stale.reason("nphrase:y:prep-di:singular"))
        self.assertIn("examples only", stale.reason("form:y:presente:io"))
        self.assertIsNone(stale.reason("nphrase:x:prep-di:singular"))
