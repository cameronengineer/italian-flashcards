"""tools/build_site.py publishes current decks only, under the names the site links to."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "build_site", Path(__file__).resolve().parents[1] / "tools" / "build_site.py"
)
site = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(site)


class BuildSiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.decks = Path(tmp.name)
        patcher = patch.object(site, "DECKS_DIR", self.decks)
        patcher.start()
        self.addCleanup(patcher.stop)

    def packages(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return [p.name for p in site.current_packages()]

    def test_only_the_decks_of_the_last_run_are_published(self):
        for name in ("italian_cils_a1", "italian_verbs_dormant_condizionale_presente"):
            (self.decks / f"{name}.apkg").write_bytes(b"x")
        (self.decks / ".exports.json").write_text(json.dumps({"A1": {"filename": "italian_cils_a1.apkg"}}))
        self.assertEqual(self.packages(), ["italian_cils_a1.apkg"])

    def test_a_missing_deck_or_list_of_decks_stops_the_export(self):
        self.assertRaises(SystemExit, self.packages)
        (self.decks / ".exports.json").write_text(json.dumps({"A1": {"filename": "italian_cils_a1.apkg"}}))
        self.assertRaises(SystemExit, self.packages)

    def test_incomplete_generation_and_failed_promotion(self):
        (self.decks / ".exports.json").write_text("{}")
        self.assertRaises(ValueError, site.current_packages, expected={"A1"})
        live = self.decks / "current"
        live.mkdir()
        (live / "content").write_text("old")
        proposed = self.decks / "new"
        proposed.mkdir()
        with self.assertRaises(OSError):
            site.promote([(proposed, live), (self.decks / "missing", self.decks / "website")])
        self.assertEqual((live / "content").read_text(), "old")
        self.assertEqual(site._plain("<span>Check</span><b>canne</b><br>cane"), "Check canne · cane")

    def test_a_tense_keeps_its_public_name_when_it_is_learnt(self):
        for mode in ("dormant", "learning"):
            self.assertEqual(
                site.public_stem(f"italian_verbs_{mode}_condizionale_presente"),
                "italian_verbs_more_tenses_condizionale_presente",
            )
        for stem in ("italian_verbs_learning_presente", "italian_cils_a1"):
            self.assertEqual(site.public_stem(stem), stem)

    def test_the_plural_you_comes_before_they(self):
        prompts = ["they see", "y'all see", "we see", "he/she sees", "you see", "I see"]
        self.assertEqual(sorted(prompts, key=site._person), prompts[::-1])

    def test_the_decks_for_one_part_of_speech_have_english_names_on_the_site(self):
        listed = {stem for _id, _title, _blurb, items in site.GROUPS for stem, _name, _desc in items}
        self.assertEqual(site.public_stem("italian_sostantivi"), "italian_common_nouns")
        self.assertLessEqual(set(site.PUBLIC_NAMES.values()), listed)
        self.assertLessEqual({stem for stem, _italian in site.SAMPLES}, listed)


if __name__ == "__main__":
    unittest.main()
