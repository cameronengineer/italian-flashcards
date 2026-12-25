import io
import json
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from flashcards import (
    ai,
    card_audit,
    confusables,
    content_review,
    italian,
    lexicon,
    notes,
    overrides,
    quality,
    queue,
    reconcile,
    semantics,
    tasks,
)
from flashcards.card_audit import Card, Group, Unit
from flashcards.commands import audit
from flashcards.tasks import AUDIT_MEANING
from flashcards.validation import validate
from .support import database, desired, lexeme


class FakeAI:
    """Answers each audit level from a script (in order) and keeps the prompts."""

    def __init__(self, **answers):
        self.answers = {name: list(values) for name, values in answers.items()}
        self.tasks = []
        self.lock = threading.Lock()

    def run(self, task, validate_result=None, refresh=False):
        self.tasks.append(task)
        answer = self.answers[task.name].pop(0)
        validate(answer, task.schema)
        if validate_result:
            validate_result(answer)
        return answer


class closing_guard:
    """The test's connection, left open when the command closes its own."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self):
        pass


def card(h="h1", lexeme_id="x", card_type="vocab", tense="", person="", key=None, **text):
    return Card(
        hash=h,
        keys=[key or f"vocab:{lexeme_id}:0"],
        lexeme_id=lexeme_id,
        card_type=card_type,
        tense=tense,
        person=person,
        text=text or {"italian": "la casa", "english": "home"},
        media=[],
        sort=1,
        deck="Cam's Decks - Italiano Test",
    )


OK = {"cards": [{"id": "c1", "ok": True, "problems": []}]}
FLAGGED = {
    "cards": [
        {
            "id": "c1",
            "ok": False,
            "problems": [{"field": "english", "issue": "Casa is house here.", "severity": 3}],
        }
    ]
}


def fix(verdict="fix", changes=()):
    return {
        "decisions": [{"problem": 0, "verdict": verdict, "reason": ""}],
        "changes": [{"tense": "", "subject": "", **c} for c in changes],
    }


def check(changes=(), decision=True, reason=""):
    return {
        "changes": [{"index": i, "ok": ok, "reason": "" if ok else reason} for i, ok in enumerate(changes)],
        "decisions": [{"problem": 0, "ok": decision, "reason": "" if decision else reason}],
    }


MEANING = {"word": "w1", "change": "meaning", "value": "house"}


class CardAuditTests(unittest.TestCase):
    def setUp(self):
        self.conn = database(self)
        lexeme(self.conn)
        self.conn.execute(
            "INSERT INTO senses(lexeme_id,idx,prompt,active,source_id,features) VALUES('x',0,'home',1,'s1','{}')"
        )
        self.conn.commit()

    def unit(self, *cards):
        return Unit(
            [Group("x", {"lemma": "casa", "shown": "la casa", "meaning": "home"}, list(cards or [card()]))]
        )

    def test_reviewers_must_answer_for_every_card_exactly_once(self):
        unit = self.unit(card("h1"), card("h2"))
        check_ids = card_audit._check_verdicts(unit)
        for ids in (("c1", "c1"), ("c1",), ("c1", "c9")):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                check_ids({"cards": [{"id": i, "ok": True, "problems": []} for i in ids]})
        check_ids({"cards": [{"id": i, "ok": True, "problems": []} for i in ("c1", "c2")]})

    def test_the_same_card_in_two_decks_is_reviewed_once(self):
        fields = desired(self.conn)
        self.conn.execute(
            "INSERT INTO v4_notes(key,lexeme_id,card_type,deck,fields_json,fields_hash,tags,sort_order,ready) VALUES(?,?,?,?,?,?,?,?,1)",
            (
                "vocab:x:0@other",
                "x",
                "vocab",
                "Cam's Decks - Italiano Other",
                json.dumps(fields),
                "h",
                "fc::owned",
                5,
            ),
        )
        groups = card_audit.load_groups(self.conn)
        self.assertEqual(
            [sorted(c.keys) for g in groups for c in g.cards], [["vocab:x:0", "vocab:x:0@other"]]
        )
        self.assertEqual(groups[0].word["meaning"], "home")
        self.conn.execute(
            "INSERT INTO audit_reviews(card_hash,rules,lexeme_id,outcome) VALUES(?,?,?,?)",
            (groups[0].cards[0].hash, card_audit.AUDIT_RULES_VERSION, "x", "passed"),
        )
        self.assertEqual(card_audit.load_groups(self.conn), [])

    def test_a_verb_gets_a_call_of_its_own_and_other_words_are_packed(self):
        verb = Group("v", {}, [card(f"v{i}", "v", "form", "presente", "io") for i in range(3)])
        nouns = [Group(f"n{i}", {}, [card(f"n{i}{j}", f"n{i}") for j in range(10)]) for i in range(3)]
        batches = card_audit.units([nouns[0], verb, nouns[1], nouns[2]], per_call=25)
        self.assertEqual([[g.lexeme_id for g in b] for b in batches], [["v"], ["n0", "n1"], ["n2"]])

    def test_a_reported_problem_is_fixed_checked_and_applied_at_its_source(self):
        unit = self.unit()
        ai = FakeAI(
            audit_meaning=[FLAGGED],
            audit_italian=[OK],
            audit_fix=[fix(changes=[MEANING])],
            audit_check=[check([True])],
        )
        result = card_audit.review_unit(ai, unit)
        self.assertTrue(result.approved)
        self.assertEqual((result.rounds, [c["value"] for c in result.changes]), (1, ["house"]))
        # The checker sees the card as it will read.
        checked = json.loads(ai.tasks[-1].prompt.split("Input:\n", 1)[1])
        self.assertEqual(checked["after"]["cards"][0]["english"], "house")

        self.assertEqual(card_audit.apply_changes(self.conn, unit, result.changes, "audit"), {"x"})
        sense = self.conn.execute(
            "SELECT prompt, source_id FROM senses WHERE lexeme_id='x' AND active=1"
        ).fetchone()
        self.assertEqual(tuple(sense), ("house", "s1"))  # same meaning id: verb forms stay joined
        self.assertEqual(
            self.conn.execute(
                "SELECT author FROM overrides WHERE lexeme_id='x' AND field='senses'"
            ).fetchone()[0],
            "audit",
        )
        outcomes = card_audit.card_outcomes(unit, result)
        self.assertEqual(outcomes["c1"][0], "fixed")
        card_audit.record(self.conn, unit, result, outcomes)
        self.assertEqual(
            self.conn.execute("SELECT outcome FROM audit_reviews WHERE card_hash='h1'").fetchone()[0], "fixed"
        )
        # The old table of verdicts is kept, but audit_reviews is the one record.
        self.assertEqual(self.conn.execute("SELECT count(*) FROM audits").fetchone()[0], 0)

    def test_rejected_changes_go_back_to_the_fixer_with_the_checkers_reasons(self):
        ai = FakeAI(
            audit_meaning=[FLAGGED],
            audit_italian=[OK],
            audit_fix=[fix(changes=[{**MEANING, "value": "dwelling"}]), fix(changes=[MEANING])],
            audit_check=[check([False], reason="Too formal; say house."), check([True])],
        )
        result = card_audit.review_unit(ai, self.unit())
        self.assertEqual((result.rounds, result.approved), (2, True))
        second_fix = [t for t in ai.tasks if t.name == "audit_fix"][1]
        self.assertIn("Too formal; say house.", second_fix.prompt)

    def test_a_wrong_report_is_dismissed_and_an_unfixable_one_stays_a_doubt(self):
        for verdict, outcome in (
            ("not_a_problem", "dismissed"),
            ("cannot_fix", "unresolved"),
            ("fix", "unresolved"),  # called a real problem, but nothing was changed
        ):
            with self.subTest(verdict=verdict):
                unit = self.unit()
                ai = FakeAI(
                    audit_meaning=[FLAGGED],
                    audit_italian=[OK],
                    audit_fix=[fix(verdict)],
                    audit_check=[check()],
                )
                result = card_audit.review_unit(ai, unit)
                outcomes = card_audit.card_outcomes(unit, result)
                self.assertEqual(outcomes["c1"][0], outcome)
                card_audit.record(self.conn, unit, result, outcomes)
                self.assertEqual(
                    tuple(self.conn.execute("SELECT outcome, changes FROM audit_reviews").fetchone()),
                    (outcome, None),
                )

    def test_a_card_that_reads_the_same_after_its_fix_is_not_called_fixed(self):
        """The report was about the word's hint, which its noun phrase doesn't show;
        or the change went elsewhere and the card still shows the problem."""
        fields = desired(self.conn)
        h = quality.note_hash(fields)
        for reported, outcome in (("hint", "unchanged"), ("english", "unresolved")):
            with self.subTest(reported=reported):
                unit = Unit([Group("x", {"lemma": "casa"}, [card(h)]), Group("y", {}, [card("h2", "y")])])
                result = card_audit.UnitResult(
                    problems=[card_audit.Problem("c1", reported, "Wrong.", 3, "reviewer")],
                    decisions={0: {"verdict": "fix", "reason": "", "ok": True}},
                    changes=[
                        {"word": "w1", "change": "hint", "tense": "", "subject": "", "value": "building"},
                        {"word": "w2", "change": "hint", "tense": "", "subject": "", "value": "other word"},
                    ],
                )
                outcomes = card_audit.card_outcomes(unit, result)
                self.assertEqual(outcomes["c1"][0], "fixed")
                card_audit.record(self.conn, unit, result, outcomes)
                rep = card_audit.PassReport(rows=[(unit.cards["c1"], *outcomes["c1"], [])])
                rep.outcomes["fixed"] = 1
                rep.settle(card_audit.settle_fixes(self.conn))
                self.assertEqual(
                    ({k: v for k, v in rep.outcomes.items() if v}, rep.rows[0][1]), ({outcome: 1}, outcome)
                )
                row = self.conn.execute(
                    "SELECT outcome, changes FROM audit_reviews WHERE card_hash=?", (h,)
                ).fetchone()
                self.assertEqual(row["outcome"], outcome)
                self.assertEqual([c["value"] for c in json.loads(row["changes"])], ["building"])
                self.assertEqual(card_audit.fixes_so_far(self.conn, "x"), 1)
                self.assertEqual(card_audit.settle_fixes(self.conn), {})
        self.assertEqual(content_review.audit_coverage(self.conn)["unresolved"], 1)
        fields["English"] = "home"
        self.conn.execute("UPDATE v4_notes SET fields_json=?", (json.dumps(fields),))
        self.assertEqual(
            content_review.audit_coverage(self.conn), {"publishable": 1, "audited": 0, "unaudited": 1}
        )

    def test_a_raised_rules_version_asks_claude_again(self):
        unit = self.unit()
        today = AUDIT_MEANING.task(unit.payload())
        self.assertEqual(set(unit.payload()), {"words", "cards"})  # version 1's cached answers still count
        with patch.object(card_audit, "AUDIT_RULES_VERSION", "2"):
            raised = AUDIT_MEANING.task(unit.payload())
        self.assertNotEqual(raised.cache_key(), today.cache_key())

    def test_each_warning_is_checked_once_and_a_pointless_one_goes(self):
        fields = desired(self.conn)
        boxes = {
            "x": {
                "same": [("casa", "form of casare (to 'x')")],
                "lookalike": [("cassa", "till"), ("caso", "case")],
            }
        }
        fields["Caution"] = confusables.box_html(boxes["x"])
        before = quality.note_hash(fields)
        for key in ("vocab:x:0", "vocab:x:0@other"):
            self.conn.execute(
                "INSERT OR REPLACE INTO v4_notes(key,lexeme_id,card_type,deck,fields_json,fields_hash,tags,sort_order,ready) "
                "VALUES(?,'x','vocab','D',?,'h','',1,1)",
                (key, json.dumps(fields)),
            )
        lines = [w.other for w in card_audit.load_warnings(self.conn)]
        self.assertEqual(lines, ["casa = form of casare (to 'x')", "cassa = till", "caso = case"])
        verdicts = [{"id": f"n{i}", "keep": i != 2, "reason": "" if i != 2 else "No."} for i in (1, 2, 3)]
        ai = FakeAI(audit_warnings=[{"warnings": verdicts}])
        rep = card_audit.check_warnings(self.conn, ai, workers=1)
        self.assertEqual((rep.checked, [w.other for w, _why in rep.dropped]), (3, ["cassa = till"]))
        self.assertEqual(
            overrides.kept_warnings(self.conn, boxes),
            {"x": {"same": boxes["x"]["same"], "lookalike": [("caso", "case")]}},
        )
        self.assertEqual(card_audit.fixes_so_far(self.conn, "x"), 0)  # not a change to the word
        # Nothing is asked twice, and only a new line is asked when the box changes.
        self.assertEqual(card_audit.check_warnings(self.conn, ai, workers=1).checked, 0)
        fields["Caution"] = confusables.box_html({"lookalike": [("caso", "case"), ("cosa", "thing")]})
        self.conn.execute("UPDATE v4_notes SET fields_json=?", (json.dumps(fields),))
        self.assertEqual([w.other for w in card_audit.load_warnings(self.conn)], ["cosa = thing"])
        self.assertEqual(quality.note_hash(fields), before)  # its card isn't reviewed again for it

    def test_a_good_card_costs_two_reviews_and_nothing_more(self):
        ai = FakeAI(audit_meaning=[OK], audit_italian=[OK])
        result = card_audit.review_unit(ai, self.unit())
        self.assertEqual(
            ([t.name for t in ai.tasks], result.problems), (["audit_meaning", "audit_italian"], [])
        )

    def test_changes_that_cannot_be_made_are_refused_with_a_reason(self):
        unit = self.unit(card(), card("h2", "x", "form", "condizionale_presente", "io"))

        def refused(**change):
            base = {"word": "w1", "tense": "", "subject": "", "value": "x"}
            return card_audit.usable_changes(unit, [{**base, **change}])[1]

        self.assertEqual(refused(change="form_english", tense="condizionale_presente", subject="io"), [])
        self.assertEqual(refused(change="form_english", tense="Condizionale Presente", subject="io"), [])
        self.assertIn("tense and subject", refused(change="form_english", tense="futuro", subject="io")[0])
        self.assertIn("no word", refused(change="meaning", word="w9")[0])
        self.assertIn("gender must be", refused(change="gender", value="neuter")[0])
        self.assertIn("empty", refused(change="meaning", value=" ")[0])

    def test_a_refused_change_goes_back_to_the_fixer_before_any_check(self):
        unit = self.unit(card("f1", "x", "form", "presente", "loro", italian="trovano", english="we find"))
        good = {
            "word": "w1",
            "change": "form_english",
            "tense": "presente",
            "subject": "loro",
            "value": "they find",
        }
        ai = FakeAI(
            audit_meaning=[FLAGGED],
            audit_italian=[OK],
            audit_fix=[fix(changes=[{**good, "subject": "they"}]), fix(changes=[good])],
            audit_check=[check([True])],
        )
        result = card_audit.review_unit(ai, unit)
        self.assertEqual((result.approved, [c["value"] for c in result.changes]), (True, ["they find"]))
        names = [t.name for t in ai.tasks]
        self.assertEqual(names[2:], ["audit_fix", "audit_fix", "audit_check"])
        self.assertIn("copy both from the card", ai.tasks[3].prompt)
        self.assertIn('"tense": "presente", "subject": "loro"', ai.tasks[0].prompt)

    def test_verb_prompts_are_written_in_one_style(self):
        for given, tense, person, shown in (
            ("they used to run / were running", "imperfetto", "loro", "they used to run / they were running"),
            ("he/she met / has met", "passato_prossimo", "lui_lei", "he/she met / he/she has met"),
            ("I run / I am running", "presente", "io", "I run / I am running"),
            ("Try, all of you!", "imperativo", "voi", "Try! (y'all)"),
            ("Discover, y'all! / Find out!", "imperativo", "voi", "Discover! / Find out! (y'all)"),
            ("Y'all, cook!", "imperativo", "voi", "Cook! (y'all)"),
            ("Bring it! (y'all)", "imperativo", "voi", "Bring it! (y'all)"),
            ("Sleep! (you)", "imperativo", "tu", "Sleep!"),
            ("Let's eat!", "imperativo", "noi", "Let's eat!"),
            ("", "imperativo", "voi", ""),
        ):
            with self.subTest(given=given):
                self.assertEqual(notes.form_prompt(given, tense, person), shown)
        for given, tense, shown in (
            (
                "he/she would have liked / wanted",
                "condizionale_passato",
                "he/she would have liked / he/she would have wanted",
            ),
            (
                "he/she will discover / find out",
                "futuro_semplice",
                "he/she will discover / he/she will find out",
            ),
            (
                "they are noticing / realizing",
                "presente_progressivo",
                "they are noticing / they are realizing",
            ),
            (
                "he/she should / would have to",
                "condizionale_presente",
                "he/she should / he/she would have to",
            ),
            ("it is necessary / one needs to", "presente", "it is necessary / one needs to"),
            ("I would like / could want", "condizionale_presente", "I would like / I could want"),
        ):
            with self.subTest(given=given):
                self.assertEqual(notes.form_prompt(given, tense, "lui_lei"), shown)
        self.assertEqual(italian.normalise_spelling("dì'"), "di'")

    def test_phrases_need_natural_italian_not_an_english_plural(self):
        def noun(lemma, gender, plural, english_plural, prompt, forms=()):
            lx = dict(lemma=lemma, gender=gender, plural=plural, english_plural=english_plural)
            lx["forms_json"] = json.dumps({"noun_forms": list(forms)})
            sense = dict(prompt=prompt, features="{}")
            return [semantics.phrase_variant(lx, sense, p) for p in (False, True)]

        self.assertEqual(
            noun("ricerca", "feminine", "ricerche", None, "research"),
            [("ricerca", "feminine", "research"), ("ricerche", "feminine", "research")],
        )
        self.assertEqual(
            noun("turista", "both", "turisti / turiste", "tourists", "tourist"),
            [("turista", "masculine", "tourist"), ("turisti", "masculine", "tourists")],
        )
        self.assertEqual(
            noun("manager", "masculine", "", "managers", "manager")[1], ("manager", "masculine", "managers")
        )

    def test_articles_of_gods_and_halls(self):
        self.assertEqual(italian.articulated_phrase("su", "dei", "masculine", True), "sugli dei")
        self.assertEqual(italian.articulated_phrase("a", "hall", "feminine"), "alla hall")
        self.assertEqual(italian.demonstrative_phrase("questo", "hall", "feminine"), "questa hall")
        self.assertEqual(italian.definite_article("hotel", "masculine"), "l'")

    def test_verbs_with_two_pronouns(self):
        for verb, aux, mood, participle, person, shown in (
            ("farcela", "avere", "presente", "fattocela", "io", ("ce l'ho fatta", "ce l'ho fatta")),
            ("farcela", "avere", "condizionale", "fattocela", "noi", ("ce l'avremmo fatta",) * 2),
            ("prendersela", "essere", "presente", "presosela", "io", ("me la sono presa",) * 2),
            ("prendersela", "essere", "presente", "presosela", "lui_lei", ("se l'è presa",) * 2),
            (
                "andarsene",
                "essere",
                "presente",
                "andatosene",
                "io",
                ("me ne sono andato/a", "me ne sono andato"),
            ),
            (
                "andarsene",
                "essere",
                "presente",
                "andatosene",
                "lui_lei",
                ("se n'è andato/a", "se n'è andato"),
            ),
            (
                "andarsene",
                "essere",
                "condizionale",
                "andatosene",
                "loro",
                ("se ne sarebbero andati/e", "se ne sarebbero andati"),
            ),
            ("andare", "essere", "presente", "andato", "io", None),
        ):
            with self.subTest(verb=verb, person=person):
                self.assertEqual(italian.pair_compound(verb, aux, mood, participle, person), shown)
        self.assertEqual(italian.pair_progressive("farcela", "facendocela", "io"), "ce la sto facendo")
        self.assertEqual(italian.pair_progressive("andarsene", "andandosene", "voi"), "ve ne state andando")
        self.assertIsNone(italian.pair_progressive("fare", "facendo", "io"))

    def test_the_english_of_noun_phrases_is_well_formed(self):
        for word, shown in (
            ("university degree", "a university degree"),
            ("uniform", "a uniform"),
            ("euro", "a euro"),
            ("uncle", "an uncle"),
            ("unusual thing", "an unusual thing"),
            ("umbrella", "an umbrella"),
            ("hour", "an hour"),
            ("house", "a house"),
            ("apple", "an apple"),
        ):
            with self.subTest(word=word):
                self.assertEqual(notes._with_a(word), shown)
        self.assertEqual(notes._first_alt("(good) timing, pace"), "timing")
        self.assertEqual(notes._first_alt("penny (British coin)"), "penny")

    def test_a_noun_phrase_can_be_reworded_or_dropped(self):
        for lid, lemma, display in (("w", "strada", "la strada"), ("m", "aprile", "aprile")):
            lexeme(self.conn, lid, lemma=lemma)
            self.conn.execute("UPDATE lexemes SET display=? WHERE id=?", (display, lid))
            overrides.save_senses(self.conn, lid, [{"prompt": "house"}], "claude:test")

        def phrases():
            with patch.object(notes, "image_exists", return_value=True):
                b = notes._Builder(self.conn)
                b.noun_phrase_notes()
            return {n["key"]: n["fields"]["English"] for n in b.notes if n["key"].split(":")[1] != "x"}

        before = phrases()
        singular, plural = sorted(before, key=lambda k: k.endswith("plural"))  # months get none
        self.assertTrue(singular.startswith("nphrase:w:") and plural.endswith(":plural"))
        kind = plural.split(":")[2].lower()
        unit = Unit(
            [
                Group(
                    "w",
                    {"lemma": "casa"},
                    [card("n1", "w", "nphrase", kind, n) for n in ("singular", "plural")],
                )
            ]
        )
        changes = [
            {"word": "w1", "change": "form_english", "tense": kind, "subject": "singular", "value": "home"},
            {"word": "w1", "change": "drop_form", "tense": kind, "subject": "plural", "value": "odd"},
        ]
        usable, refused = card_audit.usable_changes(unit, changes)
        self.assertEqual(refused, [])
        card_audit.apply_changes(self.conn, unit, usable, "audit")
        self.assertEqual(phrases(), {singular: "home"})
        stale = reconcile._StaleReasons(self.conn)
        self.assertIn("odd", stale.reason(plural))
        self.assertIn("no article", stale.reason("nphrase:m:prep-a:singular"))
        self.assertIsNone(stale.reason(singular))

    def test_corrected_verb_prompts_survive_claude_rewriting_them(self):
        lexeme(self.conn, "v", pos="verb", lemma="ridere")
        self.conn.execute(
            "INSERT INTO form_prompts(lexeme_id,tense,person,english,source_id) VALUES('v','presente','io','I am laughing','s')"
        )
        unit = Unit([Group("v", {"lemma": "ridere"}, [card("f1", "v", "form", "presente", "io")])])
        card_audit.apply_changes(
            self.conn,
            unit,
            [
                {
                    "word": "w1",
                    "change": "form_english",
                    "tense": "presente",
                    "subject": "io",
                    "value": "I laugh",
                },
                {"word": "w1", "change": "drop_form", "tense": "presente", "subject": "noi", "value": "rare"},
            ],
            "audit",
        )
        english = "SELECT english FROM form_prompts WHERE lexeme_id='v' AND tense='presente' AND person='io'"
        self.assertEqual(self.conn.execute(english).fetchone()[0], "I laugh")
        queue._store_verb_prompts(
            self.conn,
            {"source_id": "s", "forms": {"presente": ["io", "noi"]}},
            {
                "id": "v",
                "exclusions": [],
                "prompts": [{"tense": "presente", "person": "io", "english": "I'm laughing"}],
            },
            "opus",
        )
        self.assertEqual(self.conn.execute(english).fetchone()[0], "I laugh")
        self.assertEqual(
            self.conn.execute(
                "SELECT reason FROM form_exclusions WHERE lexeme_id='v' AND person='noi'"
            ).fetchone()[0],
            "audit: rare",
        )
        # Verb-form fixes are not a column of the word, so the JSONL never carries them.
        self.assertNotIn(
            "form_prompts",
            json.loads(self.conn.execute("SELECT provenance FROM lexemes WHERE id='v'").fetchone()[0]),
        )
        with self.assertRaises(ValueError):
            overrides.set_override(self.conn, "v", "form_prompts", {"presente io": "I laugh"})

    def test_a_new_gender_brings_its_article(self):
        unit = self.unit()
        unit.words["w1"].word.update(pos="noun", lemma="casa")
        changes = card_audit.with_articles(
            unit, [{"word": "w1", "change": "gender", "tense": "", "subject": "", "value": "masculine"}]
        )
        self.assertEqual(
            [(c["change"], c["value"]) for c in changes], [("gender", "masculine"), ("shown", "il casa")]
        )
        self.assertEqual(card_audit.after_changes(unit, changes)["cards"][0]["italian"], "il casa")

    def test_audit_fixes_survive_the_lexicon_file_round_trip(self):
        # ./run.sh exports overrides to lexicon/lexemes.jsonl and takes them back in.
        unit = self.unit()
        card_audit.apply_changes(
            self.conn,
            unit,
            [
                MEANING,
                {"word": "w1", "change": "hint", "tense": "", "subject": "", "value": "building"},
                {
                    "word": "w1",
                    "change": "fact",
                    "tense": "",
                    "subject": "",
                    "value": "From Latin casa, a hut.",
                },
            ],
            "audit",
        )
        self.conn.commit()
        lexicon.export_jsonl(self.conn)
        self.assertEqual(lexicon.import_human_edits(self.conn), 0)  # not mistaken for your edits
        self.assertEqual({r[0] for r in self.conn.execute("SELECT author FROM overrides")}, {"audit"})
        sense = self.conn.execute(
            "SELECT prompt, hint, source_id FROM senses WHERE lexeme_id='x' AND active=1"
        )
        self.assertEqual(tuple(sense.fetchone()), ("house", "building", "s1"))
        self.assertEqual(
            self.conn.execute("SELECT fact FROM word_facts WHERE word='casa'").fetchone()[0],
            "From Latin casa, a hut.",
        )

    def test_claude_runs_on_the_subscription_never_on_an_api_key(self):
        seen = {}

        def fake(cmd, **kwargs):
            seen.update(kwargs["env"])
            answer = {"subtype": "success", "structured_output": OK, "usage": {"output_tokens": 5}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

        paid = {"ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "CLAUDE_CODE_USE_BEDROCK": "1"}
        with patch.dict("os.environ", {**paid, "HOME": "/home/me"}), patch.object(ai, "run_process", fake):
            self.assertEqual(ai._claude_code(tasks.AUDIT_MEANING.task({})), OK)
        self.assertFalse(set(paid) & set(seen))
        self.assertEqual(seen["HOME"], "/home/me")

    def test_an_example_of_another_word_is_dropped_for_good(self):
        self.conn.execute(
            "UPDATE list_items SET context=? WHERE lexeme_id='x'", (json.dumps({"example": "Vai piano."}),)
        )
        unit = self.unit(card(italian="il piano", english="plan", example="Vai piano."))
        drop = {"word": "w1", "change": "drop_example", "tense": "", "subject": "", "value": "adverb"}
        self.assertEqual(card_audit.usable_changes(unit, [drop])[1], [])
        self.assertNotIn("example", card_audit.after_changes(unit, [drop])["cards"][0])
        self.assertEqual(lexicon.film_examples(self.conn)["x"]["example"], "Vai piano.")
        card_audit.apply_changes(self.conn, unit, [drop], "audit")
        self.assertNotIn("x", lexicon.film_examples(self.conn))
        overrides.apply(self.conn)  # every run applies every override
        self.assertTrue(card_audit.usable_changes(self.unit(), [drop])[1])  # no example, nothing to drop

    def test_the_auxiliary_is_the_one_of_the_meaning_taught(self):
        forms = json.dumps({"auxiliary": "both", "past_participle": "tornato", "forms": {}})
        lexeme(self.conn, "t", pos="verb", lemma="tornare", forms=forms)
        self.conn.execute(
            "INSERT INTO senses(lexeme_id,idx,prompt,active,source_id,features) VALUES('t',0,'to return',1,'s',?)",
            (json.dumps({"auxiliary": "avere"}),),
        )
        unit = Unit([Group("t", card_audit.word_context(self.conn, "t"), [card("t1", "t")])])
        change = {"word": "w1", "change": "auxiliary", "tense": "", "subject": "", "value": "essere"}
        self.assertTrue(card_audit.usable_changes(unit, [{**change, "value": "both"}])[1])
        card_audit.apply_changes(self.conn, unit, [change], "audit")
        lx = self.conn.execute("SELECT * FROM lexemes WHERE id='t'").fetchone()
        self.assertIn("auxiliary: essere", notes._Builder(self.conn)._details(lx)[0])

    def test_a_removed_fact_reads_back_from_the_lexicon_file(self):
        remove = {"word": "w1", "change": "fact", "tense": "", "subject": "", "value": ""}
        card_audit.apply_changes(self.conn, self.unit(), [remove], "audit")
        self.conn.commit()
        lexicon.export_jsonl(self.conn)
        self.assertEqual(lexicon.import_human_edits(self.conn), 0)
        self.assertEqual(
            self.conn.execute("SELECT has_fact FROM word_facts WHERE word='casa'").fetchone()[0], 0
        )

    def test_what_the_user_corrected_is_never_changed(self):
        overrides.set_override(self.conn, "x", "display", "la casa")
        overrides.set_override(self.conn, "x", "ipa", "/x/", author="audit")
        word = card_audit.word_context(self.conn, "x")
        self.assertEqual(word["set_by_user"], ["gender", "shown"])  # the audit's own fixes stay open
        unit = Unit([Group("x", word, [card()])])
        blank = {"word": "w1", "tense": "", "subject": ""}
        self.assertTrue(card_audit._refusal(unit, {**blank, "change": "shown", "value": "il casa"}))
        self.assertTrue(card_audit._refusal(unit, {**blank, "change": "gender", "value": "both"}))
        self.assertIsNone(card_audit._refusal(unit, {**blank, "change": "ipa", "value": "/ˈka.sa/"}))

    def test_a_change_that_could_not_be_stored_is_not_reported_as_fixed(self):
        fields = desired(self.conn)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "audit.csv"
        fake = FakeAI(
            audit_meaning=[FLAGGED],
            audit_italian=[OK],
            audit_fix=[fix(changes=[MEANING])],
            audit_check=[check([True])],
        )
        with (
            patch.object(audit, "connect", lambda: closing_guard(self.conn)),
            patch.object(audit, "AI", lambda conn: fake),
            patch.object(card_audit, "apply_changes", return_value=set()),
            patch.object(audit.notes_mod, "build"),
            patch.object(audit.lexicon, "export_jsonl"),
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(audit.run(limit=1, out=path), 0)
        self.assertIn("0 fixed, 1 unresolved", out.getvalue())
        self.assertEqual(quality.audit_outcome(self.conn, fields), "unresolved")

    def test_the_command_reviews_applies_and_keeps_the_lexicon_file_current(self):
        desired(self.conn)
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "audit.csv"
        fake = FakeAI(
            audit_meaning=[FLAGGED],
            audit_italian=[OK],
            audit_fix=[fix(changes=[MEANING])],
            audit_check=[check([True])],
        )
        with (
            patch.object(audit, "connect", lambda: closing_guard(self.conn)),
            patch.object(audit, "AI", lambda conn: fake),
            patch.object(audit.notes_mod, "build"),
            patch.object(audit.lexicon, "export_jsonl") as export,
            redirect_stdout(io.StringIO()) as out,
        ):
            self.assertEqual(audit.run(limit=1, out=path), 0)
        export.assert_called_once()
        self.assertIn("1 fixed", out.getvalue())
        self.assertIn("meaning = 'house'", path.read_text(encoding="utf-8"))

    def test_script_checks_catch_empty_sides_and_markup(self):
        unit = self.unit(
            card(italian="la casa", english=""), card("h2", italian="la casa", english="home", hint="& <b>")
        )
        found = {(p.card, p.field) for p in card_audit.script_problems(unit)}
        self.assertEqual(found, {("c1", "english"), ("c2", "hint")})


if __name__ == "__main__":
    unittest.main()
