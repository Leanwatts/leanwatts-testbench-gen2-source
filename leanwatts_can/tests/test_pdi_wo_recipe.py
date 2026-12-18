"""Work-order recipe from Ops: service rules, saved copy, snapshots, the station setting, and the start screen. Fakes only."""
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import theme
from leanwatts_can.dashboard_client import DashboardError
from leanwatts_can.dashboard_settings import DashboardSettings
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.pdi import wo_recipe as wr
from leanwatts_can.pdi.recipe import DEFAULTS, FIELDS, Recipe
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PdiController
from leanwatts_can.pdi_page import PdiPage
from leanwatts_can.tests.test_pdi_support import Bench, OEM, OP, SERIAL, WORKLIST, PdiTestCase
from pdi_ui_fakes import worklist_payload

WO = "WO-S00479-1"
PARAMS = {"count": 5, "band": 0.05, "timeout": 120, "start": 1.5, "hold": 5, "limit": 20, "vband": 0.15, "iband": 0.04,
          "zero": 0.03, "peak_min": 24.0, "low": 56.8, "high": 57.2, "warning": 90}
OPS_ONLY = dict(PARAMS, count=7, low=56.9, high=57.1, warning=88)   # differs from the station defaults on purpose


def payload(work_order=WO, version=3, **params):
    return {"work_order": work_order, "version": version, "uploaded_at": "2026-12-17T09:30:00Z",
            "parameters": dict(OPS_ONLY, **params)}


class Ops:
    """A fake Ops: returns a payload, or raises what gui.fetch_work_order_recipe raises."""

    def __init__(self, answer=None):
        self.answer = answer if answer is not None else payload()
        self.asked = []

    def __call__(self, work_order):
        self.asked.append(work_order)
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, dict) and self.answer.get("work_order") == WO:
            return dict(self.answer, work_order=work_order)  # Ops names the work order that was asked for
        return self.answer


def make_bench(tmp, enabled=True):
    bench = Bench(tmp)
    bench.svc.work_order_recipes = (lambda: enabled)
    return bench


class ParseTests(unittest.TestCase):
    def test_parse_uses_all_thirteen_parameters(self):
        found = wr.parse(payload(), WO, fetched_at="2026-12-17T10:00:00.000Z")
        self.assertEqual((found.version, found.source, found.work_order), (3, "ops", WO))
        self.assertEqual(found.recipe.count, 7)
        self.assertEqual(len(found.rows()), 13)
        self.assertEqual(found.label(), "Recipe from Ops")

    def test_missing_wrong_work_order_and_bad_values_are_unusable(self):
        short = payload()
        del short["parameters"]["hold"]
        for bad in (short, payload(count=99), payload(low=58.0, high=57.0), payload(work_order="WO-S00001-1"),
                    {"work_order": WO, "version": 1}, {"work_order": WO, "version": "x", "parameters": PARAMS}, []):
            with self.assertRaises(ValueError, msg=str(bad)):
                wr.parse(bad, WO)


class ResolveTests(PdiTestCase):
    def setUp(self):
        super().setUp()
        self.b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(self.b.svc.close)

    def test_recipe_is_downloaded_and_saved(self):
        ops = Ops()
        found = self.b.svc.resolve_work_order_recipe("wo-s00479-1", ops)
        self.assertEqual(ops.asked, [WO])
        self.assertEqual((found.version, found.source), (3, "ops"))
        saved = self.b.svc.store.get_meta("wo_recipe:" + WO)  # the cache key: wo_recipe:<WORK ORDER IN CAPITALS>
        self.assertIn('"version":3', saved)
        self.assertIn('"fetched_at"', saved)

    def test_no_recipe_blocks_with_the_plain_message(self):
        with self.assertRaises(wr.RecipeUnavailable) as caught:
            self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("no_recipe", "x")))
        self.assertEqual(caught.exception.code, "no_recipe")
        self.assertEqual(str(caught.exception), "No recipe is assigned to this work order yet. Ask an admin to assign one in Ops.")

    def test_no_recipe_never_falls_back_to_a_saved_copy(self):
        self.b.svc.resolve_work_order_recipe(WO, Ops())
        with self.assertRaises(wr.RecipeUnavailable):
            self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("no_recipe")))

    def test_invalid_recipe_blocks_with_the_validation_message_and_is_not_saved(self):
        with self.assertRaises(wr.RecipeUnavailable) as caught:
            self.b.svc.resolve_work_order_recipe(WO, Ops(payload(count=99)))
        self.assertEqual(caught.exception.code, "invalid")
        self.assertIn("Check Stable readings (3 to 10)", str(caught.exception))
        self.assertIsNone(self.b.svc.store.get_meta("wo_recipe:" + WO))

    def test_invalid_recipe_does_not_fall_back_to_an_older_good_copy(self):
        self.b.svc.resolve_work_order_recipe(WO, Ops())
        with self.assertRaises(wr.RecipeUnavailable) as caught:
            self.b.svc.resolve_work_order_recipe(WO, Ops(payload(count=99)))
        self.assertEqual(caught.exception.code, "invalid")

    def test_offline_with_a_saved_copy_uses_it_and_says_so(self):
        self.b.svc.resolve_work_order_recipe(WO, Ops())
        found = self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("unreachable", "no network")))
        self.assertEqual((found.source, found.version, found.recipe.count), ("ops-cached", 3, 7))
        self.assertRegex(found.label(), r"^Saved copy from \d{2}-\d{2}-\d{4}, Ops not reachable$")

    def test_offline_without_a_saved_copy_blocks(self):
        with self.assertRaises(wr.RecipeUnavailable) as caught:
            self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("unreachable", "no network")))
        self.assertEqual(caught.exception.code, "offline")
        self.assertIn("Ops cannot be reached", str(caught.exception))

    def test_ops_refusal_blocks_and_names_the_reason(self):
        with self.assertRaises(wr.RecipeUnavailable) as caught:
            self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("failed", "The dashboard did not accept this key")))
        self.assertEqual(caught.exception.code, "failed")
        self.assertIn("did not accept this key", str(caught.exception))

    def test_a_newer_download_replaces_the_saved_copy(self):
        self.b.svc.resolve_work_order_recipe(WO, Ops(payload(version=3)))
        self.b.svc.resolve_work_order_recipe(WO, Ops(payload(version=4, count=8)))
        found = self.b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("unreachable")))
        self.assertEqual((found.version, found.recipe.count), (4, 8))


class AttemptTests(PdiTestCase):
    def open(self, bench, found=None):
        found = found or bench.svc.resolve_work_order_recipe(WO, Ops())
        return bench.session(wo_recipe=found), found

    def test_attempts_run_with_exactly_the_ops_recipe_and_record_version_and_source(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        s, found = self.open(b)
        b.run(s, SERIAL, OEM)
        attempt = s.attempts()[0]
        for key, *_ in FIELDS:
            self.assertEqual(attempt["recipe"][key], getattr(found.recipe, key), key)
        self.assertNotEqual(attempt["recipe"]["count"], DEFAULTS.count)  # the station recipe was not used
        self.assertEqual((attempt["recipe"]["recipe_version"], attempt["recipe"]["recipe_source"]), (3, "ops"))
        self.assertEqual((attempt["details"]["recipe_version"], attempt["details"]["recipe_source"]), (3, "ops"))
        self.assertEqual(attempt["recipe"]["recipe_work_order"], WO)

    def test_cached_source_is_recorded(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        b.svc.resolve_work_order_recipe(WO, Ops())
        cached = b.svc.resolve_work_order_recipe(WO, Ops(wr.OpsRecipeError("unreachable")))
        s = b.session(wo_recipe=cached)
        b.run(s, SERIAL, OEM)
        self.assertEqual(s.attempts()[0]["recipe"]["recipe_source"], "ops-cached")

    def test_the_session_keeps_its_recipe_across_a_resume_and_a_backup_restore(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        s, _ = self.open(b)
        b.run(s, SERIAL, OEM)
        again = b.svc.resume_session(s.id)
        self.assertEqual(again.wo_recipe.version, 3)
        b.run(again, "", "WO-S00479-1-002")
        self.assertEqual({a["recipe"]["recipe_version"] for a in again.attempts()}, {3})
        path = b.tmp / "backup.json"
        b.svc.export_backup(s.id, path)
        other = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(other.svc.close)
        other.svc.import_backup(path)  # recipe snapshots with the extra keys still restore
        self.assertEqual(len(other.svc.store.attempts(s.id)), 2)

    def test_reports_still_export_with_the_extra_snapshot_keys(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        b.svc.reports_dir = b.tmp.parent / ("r-" + b.tmp.name)
        s, _ = self.open(b)
        b.run(s, SERIAL, OEM)
        self.assertFalse(b.svc.report_error)
        text = (b.svc.reports_dir / WO / f"{WO}_Full.csv").read_text(encoding="utf-8-sig")
        self.assertIn("recipe_version", text)

    def test_flag_on_without_a_recipe_refuses_to_open_a_session_and_to_test(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        with self.assertRaises(ValueError):
            b.session()
        b.svc.work_order_recipes = lambda: False
        s = b.session()
        b.svc.work_order_recipes = lambda: True  # switched on while the session is open, no recipe loaded for it
        with self.assertRaises(ValueError) as caught:
            b.run(s, SERIAL, OEM)
        self.assertIn("recipe from Ops is not loaded", str(caught.exception))
        self.assertEqual(s.attempts(), [])  # nothing was started

    def test_flag_off_keeps_the_station_recipe_and_the_old_snapshot(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name), enabled=False)
        self.addCleanup(b.svc.close)
        b.svc.save_recipe({"count": 6})
        s = b.session()
        b.run(s, SERIAL, OEM)
        snapshot = s.attempts()[0]["recipe"]
        self.assertEqual(snapshot["count"], 6)
        self.assertNotIn("recipe_version", snapshot)
        self.assertNotIn("recipe_source", snapshot)
        self.assertNotIn("recipe_version", s.attempts()[0]["details"])
        self.assertIsNone(s.wo_recipe)

    def test_individual_mode_keeps_the_station_recipe_even_with_the_flag_on(self):
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        b.svc.save_recipe({"count": 6})
        s = b.session(mode="individual", work_order=None, first=None, last=None, worklist=None)
        b.run(s, SERIAL, OEM)
        snapshot = s.attempts()[0]["recipe"]
        self.assertEqual(snapshot["count"], 6)
        self.assertNotIn("recipe_version", snapshot)

    def test_other_variant_is_not_affected(self):
        from leanwatts_can.pdi.variant import CanInspection
        b = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name))
        self.addCleanup(b.svc.close)
        can = CanInspection(Path(tempfile.mkdtemp(dir=self.tmpdir.name)), load_factory=lambda p: None, eic_factory=lambda p: None,
                            work_order_recipes=lambda: True)
        self.addCleanup(can.close)
        self.assertFalse(can.work_order_recipes_enabled())


class ClientAndSettingTests(unittest.TestCase):
    def test_dashboard_error_carries_the_code(self):
        self.assertEqual(DashboardError("not_found", 404, "m", "no_recipe").code, "no_recipe")
        self.assertEqual(DashboardError("network", None, "m").code, "")

    def test_client_asks_the_recipe_path_and_surfaces_no_recipe(self):
        import io
        import json
        from urllib.error import HTTPError
        from leanwatts_can.dashboard_client import DashboardClient

        calls = []

        class Opener:
            def __init__(self, outcome):
                self.outcome = outcome

            def open(self, request, timeout=None):
                calls.append((request.get_method(), request.full_url))
                if isinstance(self.outcome, Exception):
                    raise self.outcome
                return self.outcome

        class Response(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        key = "k" * 20
        ok = DashboardClient("https://ops.example.com", key, opener=Opener(Response(json.dumps(payload()).encode())))
        self.assertEqual(ok.work_order_recipe("WO-S00479")["version"], 3)
        self.assertEqual(calls[0], ("GET", "https://ops.example.com/api/v1/eol/work-orders/WO-S00479/recipe"))
        body = json.dumps({"error": {"code": "no_recipe", "message": "No recipe"}}).encode()
        missing = HTTPError("u", 404, "Not Found", {}, io.BytesIO(body))
        client = DashboardClient("https://ops.example.com", key, opener=Opener(missing))
        with self.assertRaises(DashboardError) as caught:
            client.work_order_recipe("WO-S00479")
        self.assertEqual((caught.exception.kind, caught.exception.status, caught.exception.code), ("not_found", 404, "no_recipe"))

    def test_flag_defaults_off_and_survives_saving_the_address(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = DashboardSettings(folder)
            self.assertFalse(settings.work_order_recipes())
            settings.set_work_order_recipes(True)
            self.assertTrue(settings.work_order_recipes())
            settings.save(base_url="https://ops.example.com", station_name="LW-EOL-01")
            self.assertTrue(settings.work_order_recipes())
            self.assertEqual(settings.settings()["station_name"], "LW-EOL-01")
            settings.set_work_order_recipes(False)
            self.assertFalse(settings.work_order_recipes())
            self.assertEqual(settings.settings()["base_url"], "https://ops.example.com")


class SettingsPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_checkbox_switches_the_setting_only_when_approved(self):
        from leanwatts_can.dashboard_settings_page import DashboardSettingsPage
        with tempfile.TemporaryDirectory() as folder:
            settings = DashboardSettings(folder)
            allowed = [False]
            page = DashboardSettingsPage(settings, can_configure_recipes=lambda: allowed[0])
            self.addCleanup(page.dispose)
            self.assertFalse(page.recipes_box.isChecked())
            page.recipes_box.click()  # refused: not approved
            self.assertFalse(settings.work_order_recipes())
            self.assertFalse(page.recipes_box.isChecked())
            allowed[0] = True
            page.recipes_box.click()
            self.assertTrue(settings.work_order_recipes())
            again = DashboardSettingsPage(settings)
            self.addCleanup(again.dispose)
            self.assertTrue(again.recipes_box.isChecked())


def wait_for(app, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


class StartScreenTests(PdiTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()

    def build(self, enabled=True, ops=None):
        self.bench = make_bench(tempfile.mkdtemp(dir=self.tmpdir.name), enabled)
        self.addCleanup(self.bench.svc.close)
        self.flag = [enabled]
        self.bench.svc.work_order_recipes = lambda: self.flag[0]
        self.controller = PdiController(lambda: self.bench.svc)
        self.page = PdiPage(self.controller, lambda: None)
        self.addCleanup(self.controller.dispose)
        self.addCleanup(self.page.deleteLater)
        self.ops = ops or Ops()
        self.page.work_order_recipes_enabled = lambda: self.flag[0]
        self.page.fetch_work_order_recipe = self.ops
        self.page.fetch_worklist = lambda ref: worklist_payload(ref, 5)
        self.page.signin.set_sign_in(SignIn(Operator("Asha", "LW-131", "password")))
        self.page.refresh_start()

    def pick(self, reference="WO-S00479"):
        self.page.work_order.setText(reference)
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: not self.page._wo_recipe_loading and self.page._worklist is not None))

    def test_recipe_is_shown_read_only_and_the_session_starts_with_it(self):
        self.build()
        self.pick()
        self.assertFalse(self.page.recipe_panel.isHidden())
        self.assertEqual(self.page.recipe_title.text(), "Recipe from Ops")
        self.assertIn("Version 3", self.page.recipe_status.text())
        self.assertIn("read only", self.page.recipe_status.text())
        shown = [self.page.recipe_grid.itemAt(i).widget().text() for i in range(self.page.recipe_grid.count())]
        self.assertEqual(len(shown), 26)  # 13 labels and 13 values
        self.assertIn("Stable readings", shown)
        self.assertIn("7", shown)
        self.assertTrue(self.page.recipe_button.isHidden())  # no recipe editing for a work-order run
        self.assertTrue(self.page.start_session_button.isEnabled())
        self.page._start_session()
        session = self.controller.session
        self.assertIsNotNone(session)
        self.assertEqual(session.wo_recipe.version, 3)
        self.assertTrue(self.page.recipe_button_scan.isHidden())
        self.assertIn("Recipe from Ops", self.page.scan_recipe_note.text())

    def test_no_recipe_disables_start_with_the_plain_message(self):
        self.build(ops=Ops(wr.OpsRecipeError("no_recipe", "x")))
        self.pick()
        self.assertFalse(self.page.start_session_button.isEnabled())
        self.assertEqual(self.page.recipe_status.text(), wr.NO_RECIPE)
        self.page._start_session()
        self.assertEqual(self.page.start_error.text(), wr.NO_RECIPE)
        self.assertIsNone(self.controller.session)

    def test_invalid_recipe_blocks_the_run_with_the_message(self):
        self.build(ops=Ops(payload(count=99)))
        self.pick()
        self.assertFalse(self.page.start_session_button.isEnabled())
        self.assertIn("Check Stable readings", self.page.recipe_status.text())
        self.assertIsNone(self.controller.session)

    def test_offline_with_a_saved_copy_is_labelled(self):
        self.build()
        self.bench.svc.resolve_work_order_recipe("WO-S00479", Ops())
        self.ops.answer = wr.OpsRecipeError("unreachable", "down")
        self.pick()
        self.assertRegex(self.page.recipe_title.text(), r"^Saved copy from .*, Ops not reachable$")
        self.assertTrue(self.page.start_session_button.isEnabled())

    def test_offline_without_a_saved_copy_blocks(self):
        self.build(ops=Ops(wr.OpsRecipeError("unreachable", "down")))
        self.pick()
        self.assertFalse(self.page.start_session_button.isEnabled())
        self.assertIn("Ops cannot be reached", self.page.recipe_status.text())

    def test_changing_the_work_order_clears_the_recipe_and_blocks_until_loaded(self):
        self.build()
        self.pick()
        self.page.work_order.setText("WO-S00480")
        self.assertIsNone(self.page._wo_recipe)
        self.assertFalse(self.page.start_session_button.isEnabled())

    def test_flag_off_leaves_the_start_screen_as_it_was(self):
        self.build(enabled=False)
        self.pick()
        self.assertTrue(self.page.recipe_panel.isHidden())
        self.assertEqual(self.ops.asked, [])
        self.assertFalse(self.page.recipe_button.isHidden())
        self.assertTrue(self.page.start_session_button.isEnabled())
        self.page._start_session()
        session = self.controller.session
        self.assertIsNotNone(session)
        self.assertIsNone(session.wo_recipe)
        self.assertFalse(self.page.recipe_button_scan.isHidden())

    def test_individual_test_keeps_the_station_recipe_and_hides_the_panel(self):
        self.build()
        self.page._set_mode("individual")
        self.assertTrue(self.page.recipe_panel.isHidden())
        self.assertFalse(self.page.recipe_button.isHidden())
        self.assertTrue(self.page.start_session_button.isEnabled())
        self.page._start_session()
        self.assertIsNotNone(self.controller.session)
        self.assertFalse(self.page.recipe_button_scan.isHidden())

    def test_resume_refreshes_the_recipe_or_keeps_the_pinned_one(self):
        self.build()
        self.pick()
        self.page._start_session()
        self.page._save_exit()
        self.ops.answer = payload(version=5, count=9)
        self.page.refresh_start()
        self.page._resume()
        self.assertTrue(wait_for(self.app, lambda: self.controller.session is not None and self.page.stack.currentIndex() == 1))
        self.assertEqual(self.controller.session.wo_recipe.version, 5)
        self.page._save_exit()
        self.ops.answer = wr.OpsRecipeError("unreachable", "down")
        self.page.refresh_start()
        self.page._resume()
        self.assertTrue(wait_for(self.app, lambda: self.controller.session is not None and self.page.stack.currentIndex() == 1))
        self.assertEqual(self.controller.session.wo_recipe.version, 5)  # kept; Ops could not be reached


    # ---- resume: Ops is the authority; only a connectivity failure may reuse the recipe pinned to the session
    def _resume_with(self, answer, *, saved_copy=True):
        self.build()
        self.pick()
        self.page._start_session()
        self.page._save_exit()
        if not saved_copy:
            self.page.controller.service.store.set_meta(wr.cache_key(self.ops.asked[-1]), "")  # the work order that was picked
        self.ops.answer = answer
        self.page.refresh_start()
        self.page._resume()
        self.assertTrue(wait_for(self.app, lambda: "Asking Ops" not in self.page.start_error.text()))

    def _assert_resume_blocked(self, expected_text):
        self.assertIsNone(self.controller.session)             # the session was paused, not carried on
        self.assertNotEqual(self.page.stack.currentIndex(), 1)  # not on the scan screen
        self.assertIn(expected_text, self.page.start_error.text())
        self.assertTrue(self.page.resume_button.isEnabled())

    def test_resume_is_blocked_when_ops_says_no_recipe_is_assigned(self):
        self._resume_with(wr.OpsRecipeError("no_recipe", "none"))
        self._assert_resume_blocked("No recipe is assigned to this work order")

    def test_resume_is_blocked_when_ops_sends_a_recipe_that_cannot_be_used(self):
        self._resume_with(payload(version=7, count=99))
        self._assert_resume_blocked("cannot be used")

    def test_resume_is_blocked_when_ops_refuses_the_request(self):
        self._resume_with(wr.OpsRecipeError("failed", "access refused"))
        self._assert_resume_blocked("Ops would not give the recipe")

    def test_resume_is_blocked_on_an_unexpected_error(self):
        self._resume_with(RuntimeError("boom"))
        self._assert_resume_blocked("boom")

    def test_resume_offline_without_a_saved_copy_keeps_the_pinned_recipe(self):
        self._resume_with(wr.OpsRecipeError("unreachable", "down"), saved_copy=False)
        self.assertTrue(wait_for(self.app, lambda: self.controller.session is not None and self.page.stack.currentIndex() == 1))
        self.assertEqual(self.controller.session.wo_recipe.version, 3)
        self.assertIn("Ops not reachable: using the recipe saved with this session", self.page.scan_recipe_note.text())

    def test_resume_offline_with_a_saved_copy_uses_it(self):
        self._resume_with(wr.OpsRecipeError("unreachable", "down"))
        self.assertTrue(wait_for(self.app, lambda: self.controller.session is not None and self.page.stack.currentIndex() == 1))
        self.assertEqual(self.controller.session.wo_recipe.source, wr.SOURCE_CACHED)


if __name__ == "__main__":
    unittest.main()
