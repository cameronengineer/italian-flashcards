"""Regression coverage for the stalled overnight run; no external providers."""

import json
import threading
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from flashcards import job_planning
from flashcards import ai, cli, codex, db, overrides, queue
from .support import database, lexeme


def phrase_result(ids):
    return {
        "phrases": [
            {"id": lid, "prompt": "hello", "hint": "", "note": "", "verified": True, "issues": []}
            for lid in ids
        ]
    }


def task_input(task):
    return json.loads(task.prompt.split("Input:\n", 1)[1])


class CacheValidationTests(unittest.TestCase):
    def job(self, c):
        lexeme(c, pos="phrase")
        queue._enqueue(c, "phrase_enrich", "x", 0, {"id": "x", "italian": "ciao"})
        c.commit()
        return c.execute("SELECT * FROM ai_jobs").fetchone()

    def test_wrong_ids_in_old_cache_are_refetched(self):
        c = database(self)
        job = self.job(c)
        task = queue.PHRASE_ENRICH.task({"phrases": [json.loads(job["payload"])]})
        client = ai.AI(c)
        client._cache_put(task.cache_key(), phrase_result(["foreign"]))
        with patch.object(ai, "_call", return_value=phrase_result(["x"])) as provider:
            self.assertEqual(queue._run_text_batch(client, "phrase_enrich", [job], c, threading.Lock()), 1)
        provider.assert_called_once()
        self.assertEqual(client._cache_get(task.cache_key())["phrases"][0]["id"], "x")
        self.assertEqual(c.execute("SELECT status FROM ai_jobs").fetchone()[0], "done")

    def test_bad_fresh_response_is_not_cached_or_applied(self):
        c = database(self)
        job = self.job(c)
        client = ai.AI(c)
        with patch.object(ai, "_call", return_value=phrase_result(["foreign"])):
            with self.assertRaises(ai.AIError):
                queue._run_text_batch(client, "phrase_enrich", [job], c, threading.Lock())
        self.assertEqual(c.execute("SELECT count(*) FROM ai_cache").fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT count(*) FROM senses").fetchone()[0], 0)

    def test_corrupt_json_cache_is_a_miss(self):
        c = database(self)
        client = ai.AI(c)
        task = ai.Task("test", "system", "prompt", schema={"type": "object"})
        for value in ("{broken", "null"):
            c.execute(
                "INSERT OR REPLACE INTO ai_cache(cache_key,response_json) VALUES(?,?)",
                (task.cache_key(), value),
            )
            c.commit()
            with patch.object(ai, "_call", return_value={}) as provider:
                self.assertEqual(client.run(task), {})
                provider.assert_called_once()

    def test_successful_cache_avoids_provider(self):
        c = database(self)
        job = self.job(c)
        task = queue.PHRASE_ENRICH.task({"phrases": [json.loads(job["payload"])]})
        client = ai.AI(c)
        client._cache_put(task.cache_key(), phrase_result(["x"]))
        with patch.object(ai, "_call") as provider:
            queue._run_text_batch(client, "phrase_enrich", [job], c, threading.Lock())
        provider.assert_not_called()

    def test_missing_payload_fails_before_provider(self):
        c = database(self)
        job = self.job(c)
        c.execute("UPDATE ai_jobs SET payload=NULL")
        job = c.execute("SELECT * FROM ai_jobs").fetchone()
        with patch.object(ai, "_call") as provider:
            with self.assertRaisesRegex(ValueError, "has no input"):
                queue._run_text_batch(ai.AI(c), "phrase_enrich", [job], c, threading.Lock())
        provider.assert_not_called()


class QueueRecoveryTests(unittest.TestCase):
    def test_status_does_not_take_writer_lock_or_mutate_database(self):
        c = database(self)
        c.execute("INSERT INTO ai_jobs(kind,subject,status) VALUES('phrase_enrich','x','running')")
        c.commit()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "status.sqlite"
            target = db.connect(path)
            c.backup(target)
            target.close()
            before = path.read_bytes()
            with (
                patch("flashcards.paths.DB_PATH", path),
                patch("flashcards.runtime.writer_lock") as lock,
                patch.object(queue, "plan") as plan,
                patch.object(cli, "_conn") as mutable,
            ):
                self.assertEqual(cli.main(["jobs"]), 0)
                lock.assert_not_called()
                plan.assert_not_called()
                mutable.assert_not_called()
            self.assertEqual(before, path.read_bytes())

    def test_plan_repairs_ready_verb_and_cancels_unready_verb(self):
        c = database(self)
        lexeme(c, lid="ready", pos="verb", lemma="andare")
        overrides.save_senses(c, "ready", [{"prompt": "to go"}], "claude:test")  # written: settled
        lexeme(c, lid="new", pos="verb", lemma="venire", status="new")
        for lid in ("ready", "new"):
            c.execute("INSERT INTO ai_jobs(kind,subject) VALUES('verb_prompts',?)", (lid,))
        c.commit()
        with (
            patch.object(job_planning, "verb_forms", return_value={"presente": {"io": ("vado", "vado")}}),
            patch.object(queue, "full_form_verbs", return_value={"ready", "new"}),
            patch.object(job_planning, "image_exists", return_value=True),
        ):
            queue.plan(c)
        rows = {r["subject"]: r for r in c.execute("SELECT * FROM ai_jobs WHERE kind='verb_prompts'")}
        self.assertEqual(rows["new"]["status"], "cancelled")
        self.assertEqual(json.loads(rows["ready"]["payload"])["forms"], {"presente": {"io": "vado"}})
        self.assertEqual(rows["ready"]["status"], "pending")


class ConcurrentQueueTests(unittest.TestCase):
    def jobs(self, c, n):
        for i in range(n):
            lid = f"x{i}"
            lexeme(c, lid=lid, pos="phrase", lemma=lid)
            queue._enqueue(c, "phrase_enrich", lid, i, {"id": lid, "italian": lid})
        c.commit()

    def test_calls_overlap_and_batch_limit_is_exact(self):
        c = database(self)
        self.jobs(c, 4)
        barrier = threading.Barrier(3, timeout=3)
        threads = set()

        def provider(task):
            threads.add(threading.get_ident())
            barrier.wait()  # fails if the queue accidentally becomes sequential
            return phrase_result([p["id"] for p in task_input(task)["phrases"]])

        config = replace(queue.settings, ai=replace(queue.settings.ai, concurrency=3))
        with (
            patch.object(queue, "settings", config),
            patch.object(queue, "plan") as plan,
            patch.dict(queue.BATCH, {"phrase_enrich": 1}),
            patch.object(ai, "_call", side_effect=provider),
        ):
            result = queue.drain(c, kinds=["phrase_enrich"], max_batches=3)
        self.assertEqual(result, {"phrase_enrich": {"done": 3, "failed": 0}})
        self.assertEqual(len(threads), 3)
        self.assertEqual(plan.call_count, 2)  # startup + once per wave, not once per batch
        self.assertEqual(
            [r[0] for r in c.execute("SELECT status FROM ai_jobs ORDER BY subject")],
            ["done", "done", "done", "pending"],
        )
        self.assertEqual(c.execute("SELECT count(*) FROM ai_jobs WHERE owner IS NOT NULL").fetchone()[0], 0)

    def test_failed_jobs_retry_individually(self):
        c = database(self)
        self.jobs(c, 3)
        c.execute("UPDATE ai_jobs SET attempts=1")
        c.commit()
        sizes = []

        def provider(task):
            ids = [p["id"] for p in task_input(task)["phrases"]]
            sizes.append(len(ids))
            return phrase_result(ids)

        with patch.object(queue, "plan"), patch.object(ai, "_call", side_effect=provider):
            result = queue.drain(c, kinds=["phrase_enrich"], max_batches=2)
        self.assertEqual(sizes, [1, 1])
        self.assertEqual(result["phrase_enrich"]["done"], 2)

    def test_one_failed_call_keeps_other_committed_results(self):
        c = database(self)
        self.jobs(c, 2)

        def provider(task):
            ids = [p["id"] for p in task_input(task)["phrases"]]
            if "x0" in ids:
                raise ai.AIError("bad response")
            return phrase_result(ids)

        with (
            patch.object(queue, "plan"),
            patch.dict(queue.BATCH, {"phrase_enrich": 1}),
            patch.object(ai, "_call", side_effect=provider),
        ):
            result = queue.drain(c, kinds=["phrase_enrich"], max_batches=2)
        self.assertEqual(result["phrase_enrich"], {"done": 1, "failed": 1})
        self.assertEqual(
            [r[0] for r in c.execute("SELECT status FROM ai_jobs ORDER BY subject")], ["pending", "done"]
        )
        self.assertEqual(c.execute("SELECT count(*) FROM senses").fetchone()[0], 1)

    def test_interrupt_joins_workers_before_releasing_jobs(self):
        c = database(self)
        self.jobs(c, 2)
        barrier = threading.Barrier(2, timeout=3)
        stopped = threading.Event()
        self.addCleanup(queue.STOP.clear)

        def provider(task):
            lid = task_input(task)["phrases"][0]["id"]
            barrier.wait()
            if lid == "x0":
                raise KeyboardInterrupt
            if not queue.STOP.wait(3):
                raise RuntimeError("cancellation was not propagated")
            stopped.set()
            raise ai.AIError("interrupted")

        with (
            patch.object(queue, "plan"),
            patch.dict(queue.BATCH, {"phrase_enrich": 1}),
            patch.object(ai, "_call", side_effect=provider),
        ):
            with self.assertRaises(KeyboardInterrupt):
                queue.drain(c, kinds=["phrase_enrich"], max_batches=2)
        self.assertTrue(stopped.is_set())
        rows = [tuple(r) for r in c.execute("SELECT status,owner,attempts FROM ai_jobs")]
        self.assertEqual(rows, [("pending", None, 0), ("pending", None, 0)])
        self.assertEqual(c.execute("SELECT count(*) FROM senses").fetchone()[0], 0)


class ImageSlotTests(unittest.TestCase):
    """Images don't wait for each other, nor for Claude."""

    def setUp(self):
        self.c = database(self)
        self.made = []
        self.one_made = threading.Semaphore(0)
        self.addCleanup(queue.STOP.clear)
        for p in (
            patch.object(codex, "logged_in", return_value=True),
            patch.dict(queue.BATCH, {"phrase_enrich": 1}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def image(self, lid, priority, key=None):
        lexeme(self.c, lid=lid, lemma=lid)
        queue._enqueue(self.c, "image", lid, priority, {"image_key": key or lid, "subject": lid})
        self.c.commit()

    def phrase(self, lid, priority=0, status="ready"):
        lexeme(self.c, lid=lid, pos="phrase", lemma=lid, status=status)
        queue._enqueue(self.c, "phrase_enrich", lid, priority, {"id": lid, "italian": lid})
        self.c.commit()

    def status(self):
        return dict(self.c.execute("SELECT subject, status FROM ai_jobs ORDER BY subject"))

    def drain(self, draw, provider=None, **options):
        def run_image(job, _conn, _lock):
            draw(job["subject"])
            self.made.append(job["subject"])
            self.one_made.release()
            return True

        with (
            patch.object(queue, "_run_image", side_effect=run_image),
            patch.object(ai, "_call", side_effect=provider),
        ):
            return queue.drain(self.c, **options)

    def wait_for_images(self, n):
        for _ in range(n):
            self.assertTrue(self.one_made.acquire(timeout=5))

    def test_a_free_slot_is_filled_while_a_slow_image_is_still_drawn(self):
        for i in range(6):
            self.image(f"x{i}", i)

        def draw(subject):
            if subject == "x0":
                self.wait_for_images(5)  # all the others

        with patch.object(queue, "plan"):
            result = self.drain(draw, kinds=["image"])
        self.assertEqual(result["image"], {"done": 6, "failed": 0})
        self.assertEqual(self.made[-1], "x0")

    def test_images_go_on_while_claude_writes_and_the_batch_limit_counts_both(self):
        self.phrase("p")
        for i in range(8):
            self.image(f"x{i}", i)

        def provider(_task):
            self.wait_for_images(5)  # more than there are slots
            return phrase_result(["p"])

        with patch.object(queue, "plan"):
            result = self.drain(lambda _s: None, provider, max_batches=7)
        self.assertEqual(
            result, {"phrase_enrich": {"done": 1, "failed": 0}, "image": {"done": 6, "failed": 0}}
        )
        self.assertEqual(sorted(self.status().values()), ["done"] * 7 + ["pending"] * 2)

    def test_claude_starts_a_new_wave_only_when_the_last_one_is_finished(self):
        for i in range(9):
            self.phrase(f"p{i}", i)
        for i in range(4):
            self.image(f"x{i}", i)
        in_flight = []
        real_claim = queue._Drain.claim

        def claim(drain, running):
            claimed = real_claim(drain, running)
            in_flight.append(sum(kind != "image" for kind, *_ in [*running, *claimed]))
            return claimed

        def provider(task):
            (item,) = task_input(task)["phrases"]
            if item["id"] == "p0":
                self.wait_for_images(4)  # the fourth is claimed while p0 is still written
            return phrase_result([item["id"]])

        with patch.object(queue, "plan"), patch.object(queue._Drain, "claim", claim):
            result = self.drain(lambda _subject: None, provider)
        self.assertEqual(result["phrase_enrich"], {"done": 9, "failed": 0})
        self.assertEqual(max(in_flight), 4)

    def test_an_interrupted_plan_leaves_nothing_behind_for_an_image_to_save(self):
        self.phrase("p")
        self.image("x", 0)
        drawing, interrupted, held = threading.Event(), threading.Event(), []

        def draw(_subject):
            drawing.set()
            self.assertTrue(interrupted.wait(5))

        def answer(_t):
            self.assertTrue(drawing.wait(5))  # an image not yet started would rightly stay pending
            return phrase_result(["p"])

        def plan(conn):
            if not self.status()["p"] == "done":
                return
            held.append(locks[0].locked())  # images may be running: nobody else writes now
            conn.execute("UPDATE ai_jobs SET priority=999 WHERE subject='p'")
            interrupted.set()
            raise KeyboardInterrupt

        def client(conn, lock):
            locks.append(lock)
            return ai.AI(conn, lock)

        locks = []
        with (
            patch.object(queue, "AI", side_effect=client),
            patch.object(queue, "plan", side_effect=plan),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.drain(draw, answer)
        self.assertEqual((held, self.status()["x"]), ([True], "done"))
        self.assertEqual(self.c.execute("SELECT priority FROM ai_jobs WHERE subject='p'").fetchone()[0], 0)

    def test_two_words_with_one_picture_are_never_drawn_at_once(self):
        self.image("first", 0, key="same")
        self.image("second", 1, key="same")
        for i in range(4):
            self.image(f"x{i}", 200_000 + i)  # a later deck: still not held up

        def draw(subject):
            if subject == "first":
                self.wait_for_images(4)

        with patch.object(queue, "plan"):
            self.drain(draw, kinds=["image"])
        self.assertEqual(self.made[-2:], ["first", "second"])

    def test_a_picture_made_for_another_word_is_not_asked_for_or_counted(self):
        self.image("first", 0, key="same")
        self.image("second", 1, key="same")
        self.image("third", 2)
        one_at_a_time = replace(queue.settings, images=replace(queue.settings.images, concurrency=1))
        with (
            patch.object(queue, "settings", one_at_a_time),
            patch.object(queue, "plan"),
            patch.object(queue, "image_exists", side_effect=lambda key: key == "same" and bool(self.made)),
        ):
            result = self.drain(lambda _s: None, kinds=["image"], image_limit=2)
        self.assertEqual(self.made, ["first", "third"])
        self.assertEqual(result["image"]["done"], 2)
        self.assertEqual(self.status()["second"], "cancelled")

    def test_planning_beside_a_running_image_leaves_it_alone_and_finds_new_work(self):
        self.phrase("new", status="new")
        self.image("x0", 5)
        planned, plans, plan = threading.Event(), [], queue.plan
        during = {}

        def planning(conn):
            plan(conn)
            plans.append(True)
            if len(plans) == 2:  # Claude's wave is finished, x0 is still being drawn
                during.update(self.status_and_owner("x0"))
                planned.set()

        def draw(subject):
            if subject == "x0":
                self.assertTrue(planned.wait(5))

        with (
            patch.object(queue, "plan", side_effect=planning),
            patch.object(queue, "full_form_verbs", return_value=set()),
            patch.object(queue, "image_exists", return_value=False),
        ):
            result = self.drain(
                draw, lambda _task: phrase_result(["new"]), kinds=["phrase_enrich", "image"], max_batches=3
            )
        self.assertEqual((during["status"], during["attempts"]), ("running", 0))
        self.assertIsNotNone(during["owner"])
        self.assertCountEqual(self.made, ["x0", "new"])  # each once; the new word's picture too
        self.assertEqual(result["image"]["done"], 2)

    def status_and_owner(self, subject):
        return dict(
            self.c.execute(
                "SELECT status, owner, attempts FROM ai_jobs WHERE kind='image' AND subject=?", (subject,)
            ).fetchone()
        )

    def test_a_running_job_is_reopened_only_once_it_is_finished(self):
        self.phrase("p")
        self.c.execute("UPDATE ai_jobs SET status='running', owner='me'")
        before = tuple(self.c.execute("SELECT * FROM ai_jobs").fetchone())
        changed = {"id": "other", "italian": "p"}
        self.assertFalse(queue._enqueue(self.c, "phrase_enrich", "p", 7, changed))
        self.assertEqual(tuple(self.c.execute("SELECT * FROM ai_jobs").fetchone()), before)
        self.c.execute("UPDATE ai_jobs SET status='done', owner=NULL")
        self.assertTrue(queue._enqueue(self.c, "phrase_enrich", "p", 7, changed))
        self.assertEqual(self.status(), {"p": "pending"})

    def test_an_interrupt_keeps_finished_images_and_releases_every_running_job(self):
        self.phrase("p")
        for i in range(5):
            self.image(f"x{i}", i)
        all_running, stopped = threading.Barrier(4), []  # p, x1, x2 and x3

        def draw(subject):
            if subject == "x0":
                return
            all_running.wait(5)
            if subject == "x3":  # in the slot x0 left
                raise KeyboardInterrupt
            self.assertTrue(queue.STOP.wait(5))
            stopped.append(subject)
            raise ai.AIError("interrupted")

        def provider(_task):
            all_running.wait(5)
            self.assertTrue(queue.STOP.wait(5))
            stopped.append("p")
            raise ai.AIError("interrupted")

        with patch.object(queue, "plan"), self.assertRaises(KeyboardInterrupt):
            self.drain(draw, provider)
        self.assertCountEqual(stopped, ["p", "x1", "x2"])  # joined before their claims were released
        self.assertEqual(self.made, ["x0"])
        rows = {
            r["subject"]: tuple(r)[1:]
            for r in self.c.execute("SELECT subject,status,owner,attempts FROM ai_jobs")
        }
        self.assertEqual(rows.pop("x0"), ("done", None, 1))
        self.assertEqual(set(rows.values()), {("pending", None, 0)})
