"""A run makes as many images as Codex allows, then stops asking."""

import io
import json
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from flashcards import codex, pipeline, queue
from flashcards.ai import AIError, AIUnavailable

from .support import database, lexeme

PROMPT = codex.image_prompt("il credito", "credit; a usage quota", "noun")


def codex_said(text, code=0):
    return patch.object(
        codex,
        "run_process",
        return_value=subprocess.CompletedProcess([], code, f"user\n{PROMPT}\n{text}", ""),
    )


class StopMessageTests(unittest.TestCase):
    def run_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            codex._run(PROMPT, Path(tmp) / "x.png", 60)

    def test_usage_limit_stops_with_or_without_an_exit_code(self):
        for code in (1, 0):
            with (
                self.subTest(code=code),
                codex_said(
                    "You've hit your usage limit. Upgrade to Plus, or try again in 4 days 2 hours.", code
                ),
            ):
                with self.assertRaisesRegex(codex.ImagesStopped, "usage limit"):
                    self.run_codex()

    def test_image_rate_limit_and_logout_stop(self):
        for text in ("Image generation failed: rate limit reached for gpt-image", "Error: not logged in"):
            with self.subTest(text=text), codex_said(text, 1), self.assertRaises(codex.ImagesStopped):
                self.run_codex()

    def test_the_word_itself_never_reads_as_a_limit(self):
        # The echoed prompt says "credit" and "quota": only Codex's own words count.
        with codex_said("Done, but I could not save the file."), self.assertRaises(AIError) as caught:
            self.run_codex()
        self.assertNotIsInstance(caught.exception, codex.ImagesStopped)

    def test_network_trouble_is_still_waited_out(self):
        with codex_said("stream error: connection reset by peer", 1), self.assertRaises(AIUnavailable):
            self.run_codex()


class RunStateTests(unittest.TestCase):
    def setUp(self):
        codex._stopped.clear()
        self.addCleanup(codex._stopped.clear)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = patch.object(codex, "IMAGE_DIR", Path(tmp.name))
        folder.start()
        self.addCleanup(folder.stop)

    def test_after_a_stop_codex_is_not_asked_again_and_nothing_waits(self):
        with patch.object(
            codex, "_run", side_effect=codex.ImagesStopped("You've hit your usage limit")
        ) as run:
            with self.assertRaises(codex.ImagesStopped):
                codex.generate("casa", "la casa", "house", "noun")
            with self.assertRaises(codex.ImagesStopped):
                codex.generate("cane", "il cane", "dog", "noun")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(codex.stopped(), "You've hit your usage limit")
        self.assertTrue(codex.gate.open.is_set())  # no outage wait was started


class DrainTests(unittest.TestCase):
    def setUp(self):
        codex._stopped.clear()
        self.addCleanup(codex._stopped.clear)
        self.c = database(self)
        for i in range(5):
            lexeme(self.c, lid=f"x{i}", lemma=f"casa{i}")
            queue._enqueue(self.c, "image", f"x{i}", i, {"image_key": f"casa{i}"})
        self.c.commit()

    def drain(self, run_image):
        with (
            patch.object(codex, "logged_in", return_value=True),
            patch.object(queue, "_run_image", side_effect=run_image) as run,
            patch.object(queue, "plan"),
        ):
            result = queue.drain(self.c, kinds=["image"], image_limit=None)
        return run, result

    def jobs(self):
        return [tuple(r) for r in self.c.execute("SELECT status, attempts FROM ai_jobs ORDER BY subject")]

    def test_out_of_credit_puts_jobs_back_untouched_and_stops_for_the_run(self):
        made = []
        lock = threading.Lock()

        def run_image(job, conn, _lock):
            with lock:
                if len(made) < 2:
                    made.append(job["subject"])
                    return True
            codex.stop("You've hit your usage limit")
            raise codex.ImagesStopped("You've hit your usage limit")

        run, result = self.drain(run_image)
        self.assertEqual(result["image"], {"done": 2, "failed": 0})
        self.assertEqual(sorted(self.jobs()), [("done", 1)] * 2 + [("pending", 0)] * 3)
        calls = run.call_count
        run, _ = self.drain(run_image)  # a later round in the same run
        run.assert_not_called()
        self.assertLessEqual(calls, 5)

    def test_unrecognised_repeated_failures_also_stop(self):
        run, result = self.drain(lambda *a: (_ for _ in ()).throw(AIError("codex exec produced no image")))
        self.assertEqual(run.call_count, 3)  # one wave of three, then stop
        self.assertTrue(codex.stopped().startswith("3 images failed in a row"))
        self.assertEqual(sorted(self.jobs()), [("pending", 0)] * 2 + [("pending", 1)] * 3)

    def test_a_success_resets_the_count(self):
        outcomes = iter([AIError("no image"), AIError("no image"), True, AIError("no image"), True])

        def run_image(*_a):
            value = next(outcomes)
            if isinstance(value, Exception):
                raise value
            return value

        one_at_a_time = replace(queue.settings, images=replace(queue.settings.images, concurrency=1))
        with patch.object(queue, "settings", one_at_a_time):
            run, _ = self.drain(run_image)
        self.assertEqual(run.call_count, 5)
        self.assertIsNone(codex.stopped())


#: Codex's own words, from audit_reports/runs (24 December 2026).
LIMIT = (
    "ERROR: You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
    "https://chatgpt.com/settings/usage to purchase more credits or try again at {}."
)


def clock(year, month, day, hour, minute):
    """Patch ``datetime.now`` in codex and queue to this local time."""
    moment = datetime(year, month, day, hour, minute, 40)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(moment.isoformat())

    return patch.multiple(codex, datetime=Clock), patch.multiple(queue, datetime=Clock)


class ResetTimeTests(unittest.TestCase):
    def reset(self, when, now=(2026, 12, 24, 22, 31)):
        in_codex, _ = clock(*now)
        with in_codex:
            until = codex.reset_time(when if "try again" in when else LIMIT.format(when))
        return until and until.replace(tzinfo=None)

    def test_the_times_codex_gives(self):
        self.assertEqual(self.reset("11:46 PM"), datetime(2026, 12, 24, 23, 46))
        self.assertEqual(self.reset("Dec 25th, 2026 3:10 AM"), datetime(2026, 12, 25, 3, 10))
        self.assertEqual(self.reset("Dec 25th, 2026 12:21 AM"), datetime(2026, 12, 25, 0, 21))
        self.assertEqual(self.reset("Dec 26th, 2026 12:06 PM"), datetime(2026, 12, 26, 12, 6))
        self.assertEqual(
            self.reset("Jan 1st, 2027 1:17 PM", (2026, 12, 30, 9, 0)), datetime(2027, 1, 1, 13, 17)
        )
        self.assertEqual(
            self.reset("Upgrade to Plus, or try again in 4 days 2 hours."), datetime(2026, 12, 29, 0, 31, 40)
        )

    def test_a_time_that_is_over_missing_or_misread_never_holds_images_back(self):
        for when in (
            "10:31 PM",  # this very minute: not tomorrow's
            "Dec 24th, 2026 3:10 AM",
            "Dec 25th, 2027 3:10 AM",  # further away than any limit
            "Feb 30th, 2026 3:10 AM",
            "13:10 PM",
            "3:10",
            "Rate limit reached: please try again in 20s",
            "You've hit your usage limit, try again later",
        ):
            with self.subTest(when=when):
                self.assertIsNone(self.reset(when))


class RememberedResetTests(unittest.TestCase):
    """What the limit message of one run means for the runs after it."""

    def setUp(self):
        codex._stopped.clear()
        self.addCleanup(codex._stopped.clear)
        self.addCleanup(setattr, codex, "logged_out", False)
        self.c = database(self)
        for i in range(4):
            lexeme(self.c, lid=f"x{i}", lemma=f"casa{i}")
            queue._enqueue(self.c, "image", f"x{i}", i, {"image_key": f"casa{i}"})
        self.c.commit()

    def drain(self, now, run_image=lambda *_a: True):
        codex._stopped.clear()  # another run
        in_codex, in_queue = clock(*now)
        with (
            in_codex,
            in_queue,
            patch.object(codex, "logged_in", return_value=True),
            patch.object(queue, "_run_image", side_effect=run_image) as run,
            patch.object(queue, "plan"),
        ):
            self.wait = queue.images_wait(self.c)
            queue.drain(self.c, kinds=["image"])
            return run.call_count

    def note(self):
        row = self.c.execute("SELECT value FROM metadata WHERE key='images_wait'").fetchone()
        return row and json.loads(row[0])

    def limit(self, when):
        reason = LIMIT.format(when)

        def run_image(*_a):
            codex.stop(reason)
            raise codex.ImagesStopped(reason)

        return run_image

    def jobs(self):
        return [tuple(r) for r in self.c.execute("SELECT status, attempts FROM ai_jobs ORDER BY subject")]

    def test_before_the_time_codex_gave_each_run_tries_only_one_image(self):
        self.drain((2026, 12, 24, 22, 31), self.limit("Dec 25th, 2026 3:10 AM"))
        self.assertIn("usage limit", self.note()["reason"])
        for now, wait in (
            ((2026, 12, 24, 23, 50), "wait until Fri 25 Dec, 03:10 (ChatGPT's usage limit)"),
            ((2026, 12, 25, 3, 9), "wait until 03:10 (ChatGPT's usage limit)"),
        ):
            # Refused without a time: the one it gave before still counts.
            self.assertEqual(self.drain(now, self.limit("a later time")), 1)
            self.assertEqual(self.wait, wait)
            self.assertIn("T03:10", self.note()["until"])
        self.assertEqual(self.jobs(), [("pending", 0)] * 4)  # not the images' fault
        self.assertEqual(self.drain((2026, 12, 25, 3, 10)), 4)
        self.assertIsNone(self.wait)
        self.assertIsNone(self.note())

    def test_a_limit_lifted_early_lets_the_rest_be_made_in_the_same_run(self):
        self.drain((2026, 12, 24, 22, 31), self.limit("Dec 30th, 2026 3:10 AM"))
        running = []

        def run_image(_job, conn, lock):
            with lock:  # jobs are claimed together, before any of them starts
                running.append(
                    conn.execute("SELECT count(*) FROM ai_jobs WHERE status='running'").fetchone()[0]
                )
            return True

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.drain((2026, 12, 25, 9, 0), run_image), 4)
        self.assertEqual((running[0], max(running)), (1, 3))
        self.assertIsNone(self.note())
        self.assertEqual(out.getvalue().count("makes images again"), 1)

    def test_a_try_that_only_went_wrong_does_not_end_the_wait(self):
        self.drain((2026, 12, 24, 22, 31), self.limit("Dec 25th, 2026 3:10 AM"))
        outcomes = iter([AIError("no image within 600s"), AIError("no image within 600s")])

        def run_image(*_a):
            for error in outcomes:
                raise error
            self.limit("Dec 25th, 2026 4:20 AM")()

        self.assertEqual(self.drain((2026, 12, 24, 23, 0), run_image), 3)
        self.assertIn("T04:20", self.note()["until"])  # the newer answer counts
        self.assertEqual(sorted(self.jobs()), [("pending", 0)] * 2 + [("pending", 1)] * 2)

    def test_without_a_time_the_next_run_asks_again(self):
        self.drain((2026, 12, 24, 22, 31), self.limit("a later time"))
        self.assertIsNone(self.note())
        self.assertEqual(self.drain((2026, 12, 24, 22, 40)), 4)

    def test_an_image_already_under_way_does_not_end_the_wait(self):
        stopped = threading.Event()
        limit = self.limit("11:46 PM")

        def run_image(job, *_a):
            if job["subject"] == "x0":
                self.assertTrue(stopped.wait(5))
                return True
            limit()

        remember = queue._Drain.remember_reset

        def remembered(drain, reason):
            remember(drain, reason)
            stopped.set()

        with patch.object(queue._Drain, "remember_reset", remembered):
            self.drain((2026, 12, 24, 22, 31), run_image)
        self.assertEqual(self.c.execute("SELECT count(*) FROM ai_jobs WHERE status='done'").fetchone()[0], 1)
        self.assertIsNotNone(self.note())

    def test_logged_out_is_said_once_and_checked_again_every_round(self):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            patch.object(codex, "logged_in", side_effect=[False, False, True]),
            patch.object(queue, "_run_image", return_value=True),
            patch.object(queue, "plan"),
        ):
            rounds = [queue.drain(self.c, kinds=["image"]) for _ in range(3)]
        self.assertEqual(rounds, [{}, {}, {"image": {"done": 4, "failed": 0}}])
        self.assertEqual(out.getvalue().count("not logged in"), 1)
        self.assertFalse(codex.logged_out)

    def test_the_run_says_once_until_when_images_wait(self):
        until = (datetime.now().astimezone() + timedelta(minutes=1)).replace(microsecond=0)
        limit = self.limit("a later time")
        self.c.execute(
            "INSERT INTO metadata VALUES('images_wait',?)", (json.dumps({"until": until.isoformat()}),)
        )
        self.c.commit()
        run = pipeline.Run(
            pipeline.RunOptions(skip=frozenset({"build", "publish", "export"})), "id", None, 0, 0
        )
        run.summary = {"stages": {}}
        out = io.StringIO()
        with (
            redirect_stdout(out),
            patch.object(pipeline.report, "VERBOSE", False),
            patch.object(queue, "plan"),
            patch.object(queue, "_run_image", side_effect=limit) as draw,
            patch.object(codex, "logged_in", return_value=True),
        ):
            pipeline.enrich(run, self.c)
        draw.assert_called_once()
        self.assertEqual(out.getvalue().count("wait until"), 1)
        self.assertIn("one is tried now", out.getvalue())
        run.options = pipeline.RunOptions(skip=frozenset({"enrich", "build", "publish", "export"}))
        with redirect_stdout(io.StringIO()) as skipped, patch.object(pipeline.report, "VERBOSE", False):
            pipeline.enrich(run, self.c)
        self.assertIn("wait until", skipped.getvalue())
        self.assertNotIn("tried now", skipped.getvalue())
        self.assertNotIn("as many as Codex allows", out.getvalue())


if __name__ == "__main__":
    unittest.main()
