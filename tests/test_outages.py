"""A provider that can't be reached holds up only its own work. No real waiting: the
clock moves only when the run waits or a fake provider takes its time."""

import io
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from flashcards import ai, codex, pipeline, queue
from flashcards.ai import AIUnavailable, Gate

from .support import database, lexeme
from .test_queue_performance import phrase_result, task_input

OFFLINE = "claude -p: API Error: fetch failed (ECONNRESET)"
NO_CODEX = "codex exec: stream error: connection reset by peer"
MINUTE = 60
REAL_CLOCK = time.monotonic


class OutageCase(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.waits = []  # seconds of every wait of the run
        self.interrupt = False
        self.claude, self.codex = Gate("Claude"), Gate("Codex")
        self.output = io.StringIO()
        ai._limit.clear()
        codex._stopped.clear()
        self.addCleanup(ai._limit.clear)
        self.addCleanup(codex._stopped.clear)
        self.addCleanup(setattr, codex, "logged_out", False)
        for p in (
            patch("time.monotonic", side_effect=lambda: self.now),
            patch.object(ai.STOP, "wait", side_effect=self.wait),
            patch.object(ai, "gate", self.claude),
            patch.object(queue, "gate", self.claude),
            patch.object(codex, "gate", self.codex),
            patch.object(codex, "logged_in", return_value=True),
            patch.object(queue, "plan"),
            patch.dict(queue.BATCH, {"phrase_enrich": 1}),
            redirect_stdout(self.output),
        ):
            p.__enter__()
            self.addCleanup(p.__exit__, None, None, None)

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds
        return self.interrupt

    def configure(self, **changes):
        changed = replace(ai.settings, ai=replace(ai.settings.ai, **changes))
        for module in (ai, queue):
            p = patch.object(module, "settings", changed)
            p.start()
            self.addCleanup(p.stop)

    def said(self, text):
        return self.output.getvalue().count(text)


class GateTests(OutageCase):
    def test_an_outage_is_said_once_then_every_30_minutes(self):
        self.assertEqual(self.claude.slots(4), 4)
        for _ in range(13):
            self.claude.pause(AIUnavailable(OFFLINE))
            self.claude.pause(AIUnavailable(OFFLINE))  # another worker, the same outage
            self.assertEqual((self.claude.retry_in(), self.claude.slots(4)), (5 * MINUTE, 0))
            self.now += 5 * MINUTE
            self.assertEqual(self.claude.slots(4), 1)  # one call sees if it is over
        self.assertEqual((self.said("⏸"), self.said("still waiting")), (3, 2))
        self.claude.resume()
        self.claude.resume()
        self.assertEqual((self.claude.slots(4), self.said("available again")), (4, 1))

    def test_the_longest_wait_allowed_counts_from_the_start_of_the_outage(self):
        self.configure(max_unavailable_minutes=12)
        for _ in range(3):
            self.assertLess(self.claude.retry_in() or 0, 1)
            self.claude.pause(AIUnavailable(OFFLINE))
            self.now += 5 * MINUTE
        self.assertEqual((self.claude.retry_in(), self.claude.slots(4)), (float("inf"), 0))
        self.assertEqual(self.said("■ stopped"), 1)

    def test_other_callers_such_as_the_audit_still_wait(self):
        answers = iter([AIUnavailable(OFFLINE), AIUnavailable(OFFLINE), "answer"])
        with patch.object(ai, "_claude_code", side_effect=answers):
            self.assertEqual(ai.AI().run(ai.Task("card_audit", "system", "prompt")), "answer")
        self.assertEqual(self.waits, [5 * MINUTE] * 2)
        self.assertEqual(self.claude.waited_seconds(), 10 * MINUTE)


class QueueCase(OutageCase):
    """Phrases for Claude and images for Codex; either can be offline."""

    def setUp(self):
        super().setUp()
        self.c = database(self)
        self.claude_offline = self.codex_offline = False
        self.calls = []  # what was asked, in order
        for p in (
            patch.object(ai, "_claude_code", side_effect=self.write),
            patch.object(queue, "_run_image", side_effect=self.draw),
        ):
            p.start()
            self.addCleanup(p.stop)

    def jobs(self, *, phrases=0, images=0):
        for i in range(phrases):
            lexeme(self.c, lid=f"p{i}", pos="phrase", lemma=f"p{i}")
            queue._enqueue(self.c, "phrase_enrich", f"p{i}", i, {"id": f"p{i}", "italian": f"p{i}"})
        for i in range(images):
            lexeme(self.c, lid=f"x{i}", lemma=f"x{i}")
            queue._enqueue(self.c, "image", f"x{i}", i, {"image_key": f"x{i}"})
        self.c.commit()

    def write(self, task):
        ids = [p["id"] for p in task_input(task)["phrases"]]
        self.calls += ids
        if self.claude_offline:
            raise AIUnavailable(OFFLINE)
        return phrase_result(ids)

    def draw(self, job, _conn, _lock):
        self.calls.append(job["subject"])
        if self.codex_offline:
            raise AIUnavailable(NO_CODEX)
        return True

    def left(self):
        """Unfinished jobs: (kind, status, owner, attempts)."""
        return [
            tuple(r)
            for r in self.c.execute(
                "SELECT kind, status, owner, attempts FROM ai_jobs WHERE status!='done' ORDER BY kind, subject"
            )
        ]


class DrainTests(QueueCase):
    def test_claudes_work_is_put_back_untouched_and_every_image_is_made(self):
        self.jobs(phrases=6, images=7)
        self.claude_offline = True
        result = queue.drain(self.c)
        self.assertEqual(result["image"], {"done": 7, "failed": 0})
        self.assertEqual(self.left(), [("phrase_enrich", "pending", None, 0)] * 6)
        self.assertEqual(sum(c.startswith("p") for c in self.calls), 4)  # one wave, then no more
        self.assertEqual((self.waits, self.said("⏸")), ([], 1))
        self.assertTrue(self.claude.waits and self.codex.waits)  # as before, for everyone else

    def test_codex_offline_holds_up_no_claude_work(self):
        self.jobs(phrases=6, images=5)
        self.codex_offline = True
        result = queue.drain(self.c, image_limit=3)
        self.assertEqual(result["phrase_enrich"], {"done": 6, "failed": 0})
        self.assertEqual(self.left(), [("image", "pending", None, 0)] * 5)
        self.assertIsNone(codex.stopped())

    def test_a_try_that_found_codex_offline_does_not_use_up_the_image_limit(self):
        self.jobs(phrases=1, images=5)
        made, tries = threading.Semaphore(0), []

        def write(task):  # keeps the drain going until the images are made
            self.assertTrue(made.acquire(timeout=5) and made.acquire(timeout=5))
            return self.write(task)

        def draw(job, _conn, _lock):
            tries.append(job["subject"])
            if len(tries) <= 4:
                raise AIUnavailable(NO_CODEX)
            made.release()
            return True

        with (
            patch("time.monotonic", REAL_CLOCK),
            patch.object(ai, "_outage", return_value=(0.02, "can't be reached (network)")),
            patch.object(ai, "_claude_code", side_effect=write),
            patch.object(queue, "_run_image", side_effect=draw),
        ):
            result = queue.drain(self.c, image_limit=2)
        self.assertEqual(
            result, {"image": {"done": 2, "failed": 0}, "phrase_enrich": {"done": 1, "failed": 0}}
        )

    def test_claude_is_tried_again_while_an_image_is_still_drawn(self):
        self.jobs(phrases=6, images=1)
        written = threading.Semaphore(0)

        def write(task):
            result = self.write(task)
            if len(self.calls) <= 4:  # the first wave
                raise AIUnavailable(OFFLINE)
            written.release()
            return result

        def draw(_job, _conn, _lock):
            for _ in range(6):  # drawn until Claude has written everything
                self.assertTrue(written.acquire(timeout=5))
            return True

        with (
            patch("time.monotonic", REAL_CLOCK),
            patch.object(ai, "_outage", return_value=(0.02, "can't be reached (network)")),
            patch.object(ai, "_claude_code", side_effect=write),
            patch.object(queue, "_run_image", side_effect=draw),
        ):
            result = queue.drain(self.c)
        self.assertEqual(
            result, {"image": {"done": 1, "failed": 0}, "phrase_enrich": {"done": 6, "failed": 0}}
        )
        self.assertEqual((self.said("available again"), self.waits), (1, []))

    def test_a_bad_answer_also_ends_the_outage(self):
        self.jobs(phrases=6)
        self.claude.pause(AIUnavailable(OFFLINE))
        self.now += 5 * MINUTE
        with patch.object(ai, "_claude_code", side_effect=[{"phrases": []}] + [AIUnavailable(OFFLINE)] * 4):
            result = queue.drain(self.c)
        self.assertEqual(result["phrase_enrich"], {"done": 0, "failed": 1})
        self.assertEqual((self.said("available again"), self.said("asking Claude: 4× phrases")), (1, 1))
        self.assertEqual(self.claude.retry_in(), 5 * MINUTE)  # a new outage, counted from now

    def test_an_interrupt_during_an_outage_releases_everything(self):
        self.jobs(phrases=2, images=2)
        self.addCleanup(queue.STOP.clear)
        self.claude_offline = True
        put_back = threading.Event()

        def release(drain, jobs):
            released(drain, jobs)
            put_back.set()

        def draw(job, _conn, _lock):
            self.assertTrue(put_back.wait(5))
            raise KeyboardInterrupt

        released = queue._Drain.release
        with (
            patch.object(queue._Drain, "release", release),
            patch.object(queue, "_run_image", side_effect=draw),
            self.assertRaises(KeyboardInterrupt),
        ):
            queue.drain(self.c)
        self.assertEqual({r[1:] for r in self.left()}, {("pending", None, 0)})
        self.assertTrue(self.claude.waits and self.codex.waits)


class RunTests(QueueCase):
    """Segment 4 and 5 of a run, with Anki and ElevenLabs faked."""

    def setUp(self):
        super().setUp()
        self.no_audio = 0  # cards still without audio
        self.settled = []  # for each time audio was made: only for words Claude is done with?
        for p in (
            patch.object(pipeline, "build"),
            patch.object(pipeline, "publish", side_effect=self.sync),
            patch("flashcards.lexicon.export_jsonl"),
            patch("flashcards.commands.media.generate_audio", side_effect=self.record),
            patch("flashcards.commands.media.compress", return_value={}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def write(self, task):
        result = super().write(task)
        self.no_audio += 1
        return result

    def wait(self, seconds):
        self.calls.append("wait")
        self.come_back()
        return super().wait(seconds)

    def come_back(self):
        """What changes at each wait; by default nothing."""

    def sync(self, _run, _conn, **_kw):
        self.calls.append("sync")
        return "synced"

    def record(self, *, workers, limit, settled):
        self.settled.append(settled)
        made = self.no_audio if limit is None else min(limit, self.no_audio)
        self.no_audio -= made
        self.calls.append(f"audio {made}")
        return {"generated": made, "failed": 0, "pending": self.no_audio}

    def run_it(self, **options):
        run = pipeline.Run(pipeline.RunOptions(**options), "id", None, 0, 0)
        run.summary = {"stages": {}}
        pipeline.enrich(run, self.c)
        pipeline.audio(run)
        return run

    def test_images_sync_and_audio_come_before_the_wait_for_claude(self):
        self.jobs(phrases=5, images=4)
        self.claude_offline = True
        self.no_audio = 3

        def come_back():
            self.claude_offline = len(self.waits) < 8  # nine tries: 45 minutes

        self.come_back = come_back
        run = self.run_it()
        first = self.calls.index("wait")
        before = self.calls[:first]
        self.assertEqual({c for c in before if c.startswith("x")}, {"x0", "x1", "x2", "x3"})
        self.assertEqual(before[-3:], ["sync", "audio 3", "sync"])
        # Then only tries, one call each, until Claude answers; nothing is made or synced twice.
        self.assertEqual(self.calls[first : first + 17], ["wait", "p0"] * 8 + ["wait"])
        self.assertEqual(self.left(), [])
        self.assertEqual(self.waits, [5 * MINUTE] * 9)
        self.assertEqual([c for c in self.calls if c.startswith("audio")], ["audio 3", "audio 5"])
        self.assertEqual(self.settled, [True, False])
        self.assertEqual(run.summary["stages"]["audio"]["generated"], 8)
        self.assertEqual(self.said("8 new recordings (3 of them during the wait)"), 1)
        self.assertEqual((self.said("its work is put back"), self.said("still waiting")), (1, 1))
        self.assertEqual((self.said("Leave this running"), self.said("asking")), (1, 2))
        self.assertEqual(self.claude.waited_seconds(), 45 * MINUTE)

    def test_the_audio_limit_is_for_the_whole_run(self):
        for limit, made in ((4, ["audio 3", "audio 1"]), (3, ["audio 3", "audio 0"])):
            with self.subTest(limit=limit):
                self.c = database(self)
                self.calls.clear()
                self.jobs(phrases=5)
                self.claude_offline, self.no_audio = True, 3
                self.come_back = lambda: setattr(self, "claude_offline", False)
                self.run_it(audio=limit)
                self.assertEqual([c for c in self.calls if c.startswith("audio")], made)
                self.assertEqual(self.said(f"still without audio ([run] audio_limit = {limit})"), 1)

    def test_audio_does_not_wait_for_a_cooldown_that_ends_before_the_next_try(self):
        self.jobs(phrases=1)
        queue._enqueue(self.c, "phrase_enrich", "p9", 9, {"id": "p9", "italian": "p9"})
        self.c.execute("UPDATE ai_jobs SET next_retry_at=datetime('now','+60 seconds') WHERE subject='p9'")
        self.c.commit()
        self.claude_offline, self.no_audio, self.interrupt = True, 3, True
        with self.assertRaises(KeyboardInterrupt):
            self.run_it()
        self.assertIn("audio 3", self.calls[: self.calls.index("wait")])
        self.assertLess(self.waits[0], 5 * MINUTE)  # the cooldown

    def test_the_run_waits_for_codex_only_after_claudes_work_and_audio(self):
        self.jobs(phrases=5, images=2)
        self.codex_offline = True
        self.come_back = lambda: setattr(self, "codex_offline", False)
        self.run_it()
        first = self.calls.index("wait")
        self.assertEqual(self.calls[first - 3 : first], ["sync", "audio 5", "sync"])
        self.assertEqual(self.left(), [])
        self.assertEqual(self.claude.waited_seconds(), 0)

    def test_a_logout_during_a_codex_outage_does_not_keep_the_run_going(self):
        self.jobs(images=2)
        self.codex_offline, checks = True, []

        def logged_in():
            checks.append(1)
            self.assertLess(len(checks), 20, "the run goes round and round")
            return not self.waits

        with patch.object(codex, "logged_in", side_effect=logged_in):
            self.run_it()
        self.assertEqual((self.waits, self.said("not logged in")), ([5 * MINUTE], 1))
        self.assertEqual(self.left(), [("image", "pending", None, 0)] * 2)

    def test_nothing_waits_for_images_that_are_off(self):
        self.jobs(images=2)
        self.codex.pause(AIUnavailable(NO_CODEX))
        self.run_it(images=0)
        self.assertEqual(self.waits, [])

    def test_the_run_ends_after_the_longest_wait_allowed(self):
        self.configure(max_unavailable_minutes=12)
        self.jobs(phrases=5)
        self.claude_offline = True
        self.run_it()
        self.assertEqual(self.waits, [5 * MINUTE] * 2)
        self.assertEqual(self.said("5 phrases still to write"), 1)

    def test_a_usage_limit_still_ends_claudes_work_without_a_wait(self):
        self.jobs(phrases=5, images=2)
        with patch.object(
            ai, "_claude_code", side_effect=AIUnavailable("You've hit your limit · resets 3pm")
        ):
            self.run_it()
        self.assertEqual((self.waits, len(self.left())), ([], 5))

    def test_an_interrupt_while_waiting_ends_the_run(self):
        self.jobs(phrases=5)
        self.claude_offline = self.interrupt = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_it()
        self.assertEqual(self.left(), [("phrase_enrich", "pending", None, 0)] * 5)


if __name__ == "__main__":
    unittest.main()
