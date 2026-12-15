"""Bundled recipe seeding: adds missing recipes, never changes saved ones. Fakes only, no hardware."""
import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QComboBox, QPushButton

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
from leanwatts_can.core import Recipe
from leanwatts_can.recipe_defaults import apply_automatic_settings
from leanwatts_can.recipe_page import RecipePage
from leanwatts_can.recipe_preset import load_preset
from leanwatts_can.recipe_seed import BUNDLED_DIR, seed_bundled_recipes
from leanwatts_can.session_page import SessionPage
from leanwatts_can.session_store import SessionStore

ROOT = Path(__file__).resolve().parents[2]
BUNDLED_FILE = BUNDLED_DIR / "Ruchira-48V-20A-1200W-noncan-variant.json"
NAME = "Ruchira 48V 20A 1.2kW non-CAN"


def bundled_recipe():
    return json.loads(BUNDLED_FILE.read_text(encoding="utf-8"))[0]["recipe"]


def stub_legacy():
    return SimpleNamespace(
        device_index=QComboBox(), bitrate=QComboBox(),
        buttons={key: QPushButton(key) for key in
                 ("open_device", "start_can", "reset_can", "shutdown", "send_settings")},
        close_adapter_button=QPushButton(), live_mode="simulation", device_open=False,
        can_started=False, _live_observed={}, _live_observed_at={}, event_log=[])


def existing_record(name, cc_current=15.0):
    recipe = Recipe.from_dict(dict(bundled_recipe(), name=name, cc_current=cc_current))
    return dict(revision=3, recipe=recipe.to_dict(), production_ready=True, validation_error="")


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.path = self.data / "profiles.json"

    def tearDown(self):
        os.chmod(self.data, stat.S_IRWXU)
        self.temp.cleanup()

    def stored(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_adds_the_bundled_recipe_when_profiles_json_is_missing(self):
        self.assertEqual(seed_bundled_recipes(self.data), [NAME])
        (record,) = self.stored()
        self.assertEqual(record["revision"], 1)
        self.assertEqual(record["recipe"], Recipe.from_dict(bundled_recipe()).to_dict())

    def test_record_carries_the_production_flag_and_error_the_recipe_page_writes(self):
        seed_bundled_recipes(self.data)
        (record,) = self.stored()
        expected = RecipePage._readiness_problem(Recipe.from_dict(record["recipe"]))
        self.assertTrue(expected)  # see ProductionGateTests: this recipe is not production ready
        self.assertIs(record["production_ready"], False)
        self.assertEqual(record["validation_error"], expected)

    def test_appends_to_existing_recipes_without_touching_them(self):
        other = existing_record("Other variant")
        self.path.write_text(json.dumps([other]), encoding="utf-8")
        self.assertEqual(seed_bundled_recipes(self.data), [NAME])
        records = self.stored()
        self.assertEqual([r["recipe"]["name"] for r in records], ["Other variant", NAME])
        self.assertEqual(records[0], other)

    def test_empty_list_gets_the_recipe(self):
        self.path.write_text("[]", encoding="utf-8")
        self.assertEqual(seed_bundled_recipes(self.data), [NAME])

    def test_never_overwrites_a_saved_recipe_with_the_same_name_even_if_different(self):
        for name in (NAME, NAME.upper(), NAME.lower()):
            with self.subTest(name=name):
                saved = [existing_record(name, cc_current=11.0)]
                self.path.write_text(json.dumps(saved), encoding="utf-8")
                before = self.path.read_bytes()
                self.assertEqual(seed_bundled_recipes(self.data), [])
                self.assertEqual(self.path.read_bytes(), before)

    def test_is_idempotent(self):
        seed_bundled_recipes(self.data)
        first = self.path.read_bytes()
        self.assertEqual(seed_bundled_recipes(self.data), [])
        self.assertEqual(self.path.read_bytes(), first)
        self.assertEqual(len(self.stored()), 1)

    def test_a_recipe_edited_after_seeding_keeps_the_stations_edit(self):
        seed_bundled_recipes(self.data)
        records = self.stored()
        records[0]["recipe"]["cc_current"] = 12.5
        records[0]["revision"] = 2
        self.path.write_text(json.dumps(records), encoding="utf-8")
        seed_bundled_recipes(self.data)
        self.assertEqual(self.stored(), records)

    def test_corrupt_profiles_json_is_left_untouched(self):
        bad = {
            "not json": b"{ this is not json",
            "empty file": b"",
            "not a list": b'{"recipe": {}}',
            "no name": json.dumps([{"recipe": {"name": " "}, "revision": 1}]).encode(),
            "bad revision": json.dumps([{"recipe": bundled_recipe() | {"name": "X"}, "revision": 0}]).encode(),
            "non-finite number": b'[{"recipe": {"name": "X", "cc_current": NaN}, "revision": 1}]',
            "record without recipe": b"[{}]",
        }
        for label, content in bad.items():
            with self.subTest(label):
                self.path.write_bytes(content)
                self.assertEqual(seed_bundled_recipes(self.data), [])
                self.assertEqual(self.path.read_bytes(), content)
                self.assertEqual(os.listdir(self.data), ["profiles.json"])

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "directory permissions are not enforced here")
    def test_unwritable_data_dir_seeds_nothing_and_does_not_raise(self):
        os.chmod(self.data, stat.S_IRUSR | stat.S_IXUSR)
        self.assertEqual(seed_bundled_recipes(self.data), [])
        self.assertFalse(self.path.exists())

    def test_data_dir_path_that_is_a_file_does_not_raise(self):
        blocker = self.data / "blocked"
        blocker.write_text("x", encoding="utf-8")
        self.assertEqual(seed_bundled_recipes(blocker), [])

    def test_missing_or_broken_bundled_folder_is_harmless(self):
        self.assertEqual(seed_bundled_recipes(self.data, self.data / "nope"), [])
        broken = self.data / "bundled"
        broken.mkdir()
        (broken / "a.json").write_text("{nope", encoding="utf-8")
        (broken / "b.json").write_text('[{"recipe": {"name": ""}}]', encoding="utf-8")
        self.assertEqual(seed_bundled_recipes(self.data, broken), [])
        self.assertFalse(self.path.exists())

    def test_every_bundled_file_is_considered_and_duplicates_in_it_add_once(self):
        folder = self.data / "bundled"
        folder.mkdir()
        for stem, name in (("a", "Alpha"), ("b", "alpha"), ("c", "Beta")):
            (folder / f"{stem}.json").write_text(
                json.dumps([{"recipe": dict(bundled_recipe(), name=name), "revision": 7}]), encoding="utf-8")
        self.assertEqual(seed_bundled_recipes(self.data, folder), ["Alpha", "Beta"])
        self.assertEqual([r["revision"] for r in self.stored()], [1, 1])


class BundledFileTests(unittest.TestCase):
    def test_file_is_in_the_package_folder(self):
        self.assertTrue(BUNDLED_FILE.is_file())
        self.assertEqual(BUNDLED_FILE.parent, ROOT / "leanwatts_can" / "bundled_recipes")

    def test_loads_through_the_preset_loader(self):
        recipe, ignored = load_preset(BUNDLED_FILE)
        self.assertEqual(recipe.name, NAME)
        self.assertEqual((recipe.cc_current, recipe.end_voltage, recipe.end_current), (20.0, 58.4, 1.0))
        self.assertEqual((recipe.max_voltage, recipe.max_current), (60.0, 22.0))
        # The loader only reads targets and limits; the recipe page then derives tolerances and
        # test points, after which the draft is valid (same step as RecipePage.draft).
        derived = apply_automatic_settings(recipe)
        self.assertEqual(derived.validate(), "")
        self.assertEqual(derived.validate_calibration(), "")

    def test_recipe_as_stored_passes_validate_and_validate_calibration(self):
        recipe = Recipe.from_dict(bundled_recipe())
        self.assertEqual(recipe.validate(), "")
        self.assertEqual(recipe.validate_calibration(), "")


class ProductionGateTests(unittest.TestCase):
    """The bundled recipe has no CAN charger parameters. These tests stop anyone making it pass by
    weakening the gates; it must be completed with real values instead."""

    def test_validate_production_still_rejects_the_bundled_recipe(self):
        recipe = Recipe.from_dict(bundled_recipe())
        error = recipe.validate_production()
        self.assertIn("Complete all charger parameter values", error)
        self.assertIn("ratedVoltage", error)

    def test_parameter_calibration_gate_still_rejects_it(self):
        error = Recipe.from_dict(bundled_recipe()).validate_parameter_calibration()
        self.assertIn("Complete all charger parameter values", error)

    def test_bundled_recipe_has_no_invented_charger_values(self):
        recipe = bundled_recipe()
        self.assertEqual(recipe["device_settings"], {})
        for key in ("programmed_cc_current", "programmed_end_voltage", "programmed_end_current"):
            self.assertIsNone(recipe[key])


class PackagingTests(unittest.TestCase):
    def test_file_enumeration_used_for_packages_includes_the_bundled_file(self):
        # Full and delta packages are built from every file under leanwatts_can/ (the delta is a
        # manifest difference), so the data file must be found by that walk.
        walked = {p.relative_to(ROOT).as_posix() for p in (ROOT / "leanwatts_can").rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts}
        self.assertIn("leanwatts_can/bundled_recipes/Ruchira-48V-20A-1200W-noncan-variant.json", walked)

    def test_release_builder_overlay_derivation_includes_it_when_present(self):
        script = ROOT / "tools" / "build_gen2_1117_release.py"
        if not script.is_file():
            self.skipTest("1.1.17 release builder is not in this tree")
        spec = importlib.util.spec_from_file_location("build_gen2_1117_release_under_test", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        files = {p.relative_to(ROOT).as_posix(): p.read_bytes() for p in (ROOT / "leanwatts_can").rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo")
                 and "bundled_recipes" not in p.parts}
        overlay = module.derive_overlay(files)
        self.assertIn("leanwatts_can/bundled_recipes/Ruchira-48V-20A-1200W-noncan-variant.json", overlay)


class StartupSelectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.pages = []

    def tearDown(self):
        for page in self.pages:
            page.dispose() if hasattr(page, "dispose") else None
            page.close()
            page.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()

    def start(self, existing=()):
        """Mirror CalibrationWindow start-up: seed, load recipes, feed the operator screen."""
        if existing:
            (self.data / "profiles.json").write_text(json.dumps(list(existing)), encoding="utf-8")
        recipes = RecipePage(self.data, stub_legacy())
        recipes.dispose()
        operator = SessionPage(self.data, stub_legacy(), SessionStore(self.data))
        operator.timer.stop()
        self.pages += [recipes, operator]
        recipes.profiles_changed.connect(operator.set_profiles)
        recipes.load(preselect=seed_bundled_recipes(self.data))
        self.app.processEvents()
        return recipes, operator

    def test_fresh_station_shows_and_selects_the_bundled_recipe_marked_draft(self):
        _, operator = self.start()
        self.assertEqual(operator.variant.count(), 1)
        self.assertEqual(operator.variant.currentText(), f"{NAME} · r1 · Draft")
        self.assertTrue(operator.targets.text().startswith("Draft — complete Variant Recipes."))

    def test_operator_screen_blocks_calibration_but_not_tests_for_the_draft_record(self):
        _, operator = self.start()
        person = {"id": "OP", "name": "Test operator", "role": "admin"}
        operator._authenticated_operator = person
        operator._session = {"operator": person}
        operator.serial.setText("TEST-UNIT")
        with patch.object(operator.store, "process_readiness", return_value=""):
            calibration_reason = operator._compute_stored_readiness("calibration")
            test_reason = operator._compute_stored_readiness("test_only")
        self.assertEqual(calibration_reason,
                         "Variant is saved as Draft. Complete and save it in Variant Recipes before calibration.")
        self.assertNotIn("Draft", test_reason)
        self.assertNotIn("Complete Variant Recipes", test_reason)

    def test_existing_station_gets_the_recipe_listed_and_selected_once(self):
        other = existing_record("Other variant")
        _, operator = self.start([other])
        items = [operator.variant.itemText(i) for i in range(operator.variant.count())]
        self.assertEqual(items, ["Other variant · r3", f"{NAME} · r1 · Draft"])
        self.assertEqual(operator.variant.currentIndex(), 1)

    def test_next_start_does_not_override_the_default_choice(self):
        other = existing_record("Other variant")
        self.start([other])  # seeds
        self.pages.clear()
        _, operator = self.start()  # second start: profiles.json already holds both
        self.assertEqual(operator.variant.count(), 2)
        self.assertEqual(operator.variant.currentIndex(), 0)
        self.assertEqual(operator.variant.currentText(), "Other variant · r3")

    def test_corrupt_file_is_not_seeded_and_the_page_reports_it(self):
        path = self.data / "profiles.json"
        path.write_text("{broken", encoding="utf-8")
        recipes = RecipePage(self.data, stub_legacy())
        recipes.dispose()
        self.pages.append(recipes)
        recipes.load(preselect=seed_bundled_recipes(self.data))
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")
        self.assertIn("could not be read", recipes._load_error)


class WindowStartupTests(unittest.TestCase):
    """Only the real start-up (gui.main passes seed_bundled=True) adds bundled recipes."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def open_window(self, data, **kwargs):
        from leanwatts_can.gui import CalibrationWindow
        with patch("leanwatts_can.maynuo.MaynuoLoad.open", side_effect=AssertionError("Hardware forbidden")), \
                patch("leanwatts_can.can_monitor.MonitorClient.open", side_effect=AssertionError("Hardware forbidden")):
            window = CalibrationWindow(Path(data), **kwargs)
        self.addCleanup(lambda: (window.close(), self.app.processEvents()))
        return window

    def test_start_up_seeds_and_preselects_on_the_operator_screen(self):
        with tempfile.TemporaryDirectory() as data:
            other = existing_record("Other variant")
            (Path(data) / "profiles.json").write_text(json.dumps([other]), encoding="utf-8")
            window = self.open_window(data, seed_bundled=True)
            variant = window.operator_page.variant
            self.assertEqual([variant.itemText(i) for i in range(variant.count())],
                             ["Other variant · r3", f"{NAME} · r1 · Draft"])
            self.assertEqual(variant.currentIndex(), 1)
            self.assertEqual(len(json.loads((Path(data) / "profiles.json").read_text(encoding="utf-8"))), 2)

    def test_a_window_built_without_the_flag_does_not_touch_profiles(self):
        with tempfile.TemporaryDirectory() as data:
            self.open_window(data)
            self.assertFalse((Path(data) / "profiles.json").exists())


if __name__ == "__main__":
    unittest.main()
