"""Production session shell. Construction never opens instruments."""
from __future__ import annotations
import argparse
import copy
import sys
from datetime import datetime
from pathlib import Path
from PySide6.QtCore import QLockFile, QStandardPaths, QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel,
    QMainWindow, QMessageBox, QPushButton, QTabWidget, QVBoxLayout, QWidget)
from . import theme
from .automation import AutomationSettings
from .bench_session import BenchSession
from .core import Recipe
from .legacy_page import LegacyChargerPage
from .load_setup import LoadSetupPage
from .maynuo import MaynuoLoad, SerialSettings
from .recipe_page import RecipePage
from .recipe_seed import seed_bundled_recipes
from .session_store import SessionStore
from .session_page import SessionPage
from .test_program_page import TestProgramPage
from .test_program_controller import TestProgramController
from .firmware_page import FirmwareProgrammingPage
from .firmware_controller import FirmwareController
from .production_flow import validate_test_recipe
from .session_history import SessionHistoryPage
from .station_identity import close_foreign_session
from . import current_operator
from .operator_signin import SignIn
from .startup_gate import run_startup_gate
from .update_settings import UpdateSettingsPage
from .dashboard_client import DashboardError
from .pdi.wo_recipe import OpsRecipeError
from .auto_report import maybe_queue_report
from .dashboard_settings import DashboardSettings
from .dashboard_settings_page import DashboardSettingsPage
from .outbox import Outbox
from .outbox_service import ArchiveOutboxService, OutboxService, PdiOutboxService
from .report_archive import ArchiveOutbox, ReportArchiver
from .pdi_controller import PdiController
from .pdi_page import PdiPage, PdiRecipesPage, PdiReportsPage
from .test_reports_page import TestReportsPage
from .appearance_settings import AppearanceSettings
from .about_page import AboutPage
from .branding import app_icon, logo_label, footer_widget
from .version import VERSION, PRODUCT
from . import applog, debug_report


class CalibrationWindow(QMainWindow):
    def __init__(self, data_dir: Path, seed_bundled: bool = False):
        super().__init__()
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        theme.load_saved_theme(self.data_dir)
        self._closing = False
        self.setWindowTitle(f"{PRODUCT} {VERSION}")
        self.setWindowIcon(app_icon())
        self.setMinimumSize(1040, 680)
        self.resize(1400, 900)
        self.session_store = SessionStore(self.data_dir)
        self.dashboard_settings = DashboardSettings(self.data_dir)
        self.outbox = Outbox(self.data_dir / "outbox")
        self.outbox_service = OutboxService(self.outbox, self.dashboard_settings.client,
                                            busy_check=self._update_busy)
        self.pdi_outbox = Outbox(self.data_dir / "outbox_pdi")
        self.pdi_outbox_service = PdiOutboxService(self.pdi_outbox, self.dashboard_settings.client,
                                                   busy_check=self._update_busy)
        self.archive_outbox = ArchiveOutbox(self.data_dir / "outbox_archive")
        self.archive_service = ArchiveOutboxService(self.archive_outbox, self.dashboard_settings.client,
            ReportArchiver(self._reports_root(), self.data_dir / "report_archive.json", self.archive_outbox,
                           station_name=lambda: self.dashboard_settings.settings()["station_name"], tool_version=VERSION),
            busy_check=self._update_busy)
        self._build()
        self.outbox_service.start()
        self.pdi_outbox_service.start()
        if seed_bundled:    # the real start-up: a window built by a test never reads this PC's own reports
            self.archive_service.start()
        # Only the real start-up (main) adds the bundled recipes; windows built by tests do not.
        self.recipes.load(preselect=seed_bundled_recipes(self.data_dir) if seed_bundled else ())
        self.history_page.refresh()
        QShortcut(QKeySequence("F5"), self, activated=self._start_shortcut)
        QShortcut(QKeySequence("Escape"), self, activated=self._stop_shortcut)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._scan_shortcut)
        self._close_timer = QTimer(self)
        self._close_timer.setInterval(200)
        self._close_timer.timeout.connect(self._finish_pending_close)

    def _build(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(16, 12, 16, 10)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.addWidget(logo_label(height=34))
        header.addSpacing(10)
        self.subtitle = subtitle = QLabel("TESTBENCH")
        subtitle.setObjectName("Caption")
        header.addWidget(subtitle)
        header.addStretch()
        self.mode_badge = theme.pill("LIVE BENCH", theme.ACCENT)
        header.addWidget(self.mode_badge)
        self.run_stop = QPushButton("Stop")
        self.run_stop.setObjectName("AbortButton")
        self.run_stop.clicked.connect(self._stop_shortcut)
        self.run_stop.hide()
        header.addWidget(self.run_stop)
        header.addWidget(theme.pill(VERSION, theme.MUTED))
        self.user_label = QLabel("Not signed in")
        self.user_label.setObjectName("Caption")
        header.addWidget(self.user_label)
        self.sign_out_button = QPushButton("Sign out")
        self.sign_out_button.setToolTip("Return to the sign-in screen. Not possible while a session, test, firmware job or PDI run is active.")
        self.sign_out_button.clicked.connect(self.sign_out)
        self.sign_out_button.setVisible(False)
        header.addWidget(self.sign_out_button)
        layout.addLayout(header)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        layout.addWidget(footer_widget())
        self.legacy_page = LegacyChargerPage()
        self.load_setup = LoadSetupPage(self.data_dir)
        self.recipes = RecipePage(self.data_dir, self.legacy_page)
        self.recipe_page = self.recipes
        self.operator_page = SessionPage(self.data_dir, self.legacy_page, self.session_store)
        self.test_page = TestProgramPage(self.data_dir / "test_programs")
        self.firmware_page = FirmwareProgrammingPage()
        self.pdi_controller = PdiController(self._make_pdi_service, outbox=self.pdi_outbox,
            station_name=lambda: self.dashboard_settings.settings()["station_name"],
            guard=lambda: self._workspace_busy_reason("pdi"), parent=self)
        self.pdi_page = PdiPage(self.pdi_controller, self.dashboard_settings.client, data_dir=self.data_dir)
        debug_report.register(debug_report.DebugSources(data_dir=self.data_dir,
            dashboard_settings=self.dashboard_settings, client=self.dashboard_settings.client))
        self.pdi_page.fetch_worklist = self.fetch_worklist
        self.pdi_page.fetch_work_orders = self.fetch_work_orders
        self.pdi_page.fetch_pdi_results = self.fetch_pdi_results
        self.pdi_page.fetch_work_order_recipe = self.fetch_work_order_recipe
        self.pdi_page.work_order_recipes_enabled = self.dashboard_settings.work_order_recipes
        self.pdi_controller.retry_requested.connect(self.pdi_outbox_service.poll_now)
        self.pdi_outbox_service.retry_message.connect(self.pdi_page.show_sync_note)
        self.pdi_page.signin.changed.connect(self._pdi_signin_changed)
        self.history_page = SessionHistoryPage(self.data_dir, self.session_store, outbox=self.outbox,
            station_name=lambda: self.dashboard_settings.settings()["station_name"])
        self.update_page = UpdateSettingsPage(self.data_dir, busy_check=self._update_busy,
            current_version=VERSION)
        # The API key is issued by an administrator every 90 days under a separate manual
        # process, so saving, testing or removing it needs no second administrator login.
        self.dashboard_page = DashboardSettingsPage(self.dashboard_settings, on_saved=self._dashboard_saved)
        self.outbox_service.changed.connect(self.history_page.refresh_status)
        self.settings_page = QTabWidget()
        self.settings_page.addTab(self.update_page, "Software updates")
        self.settings_page.addTab(self.dashboard_page, "Dashboard")
        self.appearance_page = AppearanceSettings(self.data_dir)
        self.about_page = AboutPage(self.data_dir, version=VERSION)
        self.settings_page.addTab(self.appearance_page, "Appearance")
        self.settings_page.addTab(self.about_page, "About")
        self.about_page.updates_requested.connect(lambda: self.settings_page.setCurrentWidget(self.update_page))
        self.home_page = self._make_home()
        self.pdi_recipes = PdiRecipesPage(self.pdi_page)
        self.pdi_reports = PdiReportsPage(self.pdi_page)
        self.test_reports = self._make_test_reports()
        self.workspace = "home"
        for name, page in (("Home", self.home_page),
                          ("Auto Calibration Session", self.operator_page),
                          ("Test", self.test_page),
                          ("PDI", self.pdi_page), ("Recipes", self.pdi_recipes), ("All Sessions Reports", self.pdi_reports),
                          ("Firmware Programming", self.firmware_page),
                          ("Variant Recipes", self.recipes), ("History && Reports", self.history_page),
                          ("Test reports", self.test_reports),
                          ("Load Setup", self.load_setup), ("Manual Calibration", self.legacy_page),
                          ("Settings", self.settings_page)):
            self.tabs.addTab(page, name)
        self.recipes.profiles_changed.connect(self.operator_page.set_profiles)
        self.recipes.profiles_changed.connect(self.test_page.set_profiles)
        self.recipes.profiles_changed.connect(self.firmware_page.set_profiles)
        self.operator_page.station_name = lambda: self.dashboard_settings.settings()["station_name"]
        self.operator_page.auto_report = self._auto_report
        self.operator_page.fetch_worklist = self.fetch_worklist
        self.operator_page.fetch_work_orders = self.fetch_work_orders
        self.operator_page.sign_off_work_order = self.sign_off_work_order
        self.operator_page.live_readiness = self._operator_live_reason
        self.operator_page.live_run_factory = self._operator_live_factory
        self.test_controller = TestProgramController(self, self.test_page)
        self.test_controller.active_changed.connect(self._test_active)
        self.firmware_controller = FirmwareController(self, self.firmware_page)
        self.firmware_controller.active_changed.connect(self._firmware_active)
        self.pdi_controller.active_changed.connect(self._pdi_active)
        self.pdi_outbox_service.changed.connect(self.pdi_page.refresh_session)
        self.operator_page.start_guard = lambda: ("Wait for firmware programming to finish." if self.firmware_controller.busy else
            "Wait for the test program to finish." if self.test_controller.busy else
            "Wait for the PDI test to finish." if self.pdi_controller.busy else "")
        self.operator_page.run_active_changed.connect(self._operator_active)
        self.operator_page.report_saved.connect(self.history_page.refresh)
        self.operator_page.connections_requested.connect(lambda: self.tabs.setCurrentWidget(self.load_setup))
        self.operator_page.recipes_requested.connect(lambda: self.tabs.setCurrentWidget(self.recipes))
        self.operator_page.settings_requested.connect(lambda: self.tabs.setCurrentWidget(self.settings_page))
        self.legacy_page.mode_changed.connect(self._mode_changed)
        self.load_setup.configured_changed.connect(lambda _: self.operator_page.refresh())
        self.update_page.install_started.connect(self.close)
        self.tabs.currentChanged.connect(self._tab_changed)
        self._select_workspace("home")

    def _make_test_reports(self):
        """The Test reports tab (asked by the owner, 2026-12-22). It only reads: Ops, the outbox counts and the PDI
        records of this bench. It shares the work-order list and its cache with the session pages."""
        page = TestReportsPage(self.dashboard_settings.client, data_dir=self.data_dir)
        page.fetch_work_orders = self.fetch_work_orders
        page.session_work_order = self._session_work_order
        page.unsent_counts = lambda: tuple(sum(len(items(box)) for box in (self.outbox, self.pdi_outbox))
                                           for items in (lambda box: box.pending_items(), lambda box: box.dead_items()))
        page.unsent_files = lambda: (len(self.archive_outbox.pending_items()),
                                     len(self.archive_outbox.dead_items()) + self.archive_service.archiver.too_large())
        self.archive_service.changed.connect(page.update_unsent)
        self.pdi_controller.session_ended.connect(self.archive_service.request)
        page.bench_service = lambda: self.pdi_controller.service
        page.is_busy = self._run_active
        page.stop_run = self._stop_shortcut
        page.local_only = lambda: self.workspace == "pdi" and self.pdi_page.variant in ("baxy", "standard")
        page.serial_report_requested.connect(self.pdi_page.serial_report_requested)
        self.pdi_page.work_order_report_requested.connect(self._open_work_order_report)
        for service in (self.outbox_service, self.pdi_outbox_service):
            service.changed.connect(page.results_changed)
        self.pdi_controller.queue_changed.connect(page.results_changed)
        return page

    def _session_work_order(self):
        """The work order of the session that is open in this workspace, or ''."""
        if self.workspace == "pdi":
            session = self.pdi_controller.session
            return (session.work_order or "") if session is not None and session.mode == "wo" else ""
        return self.operator_page.work_order.text() if self.session_store.is_open() else ""

    def _open_work_order_report(self, work_order):
        self.test_reports.open_work_order(work_order)
        self.tabs.setCurrentWidget(self.test_reports)

    def _run_active(self):
        return any(owner is not None and owner.busy for owner in (self.operator_page, getattr(self, "test_controller", None),
                                                                 getattr(self, "firmware_controller", None), self.pdi_controller))

    def _make_home(self):
        home = QWidget()
        body = QVBoxLayout(home)
        body.setContentsMargins(48, 24, 48, 24)
        body.addStretch()
        heading = QLabel("Choose a workflow")
        heading.setStyleSheet("font-size: 28px; font-weight: 600;")
        body.addWidget(heading)
        body.addSpacing(20)
        row = QHBoxLayout()
        row.setSpacing(22)
        body.addLayout(row)
        body.addStretch()

        def card(key, title, description, action):
            button = QPushButton()
            button.setAccessibleName(title)
            button.setMinimumHeight(215)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            content = QVBoxLayout(button)
            content.setContentsMargins(26, 24, 26, 24)
            for text, size in ((title, 23), (description, 15), (action + "   →", 16)):
                label = QLabel(text)
                label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                label.setWordWrap(True)
                label.setStyleSheet(f"background: transparent; font-size: {size}px; font-weight: {400 if size == 15 else 600};")
                content.addWidget(label)
                if size == 15:
                    content.addStretch()
            row.addWidget(button, 1)
            button.clicked.connect(lambda: self._select_workspace(key))
            return button

        self.gen1_card = card("pdi", "SKD/ SF chargers PDI", "Select the PDI recipe", "Open PDI")
        self.pdi_variant = QComboBox(self.gen1_card)
        self.pdi_variant.setAccessibleName("Customer and charger")
        self.pdi_variant.addItem("AKASA · 57 V / 25 A", "akasa")
        self.pdi_variant.addItem("BAXY/CE 16S · 4855 LCD + EIC", "baxy")
        from .pdi.standard import Profile
        self.atf_root = self.data_dir / "standard_atf"
        for model in Profile.models(self.atf_root):
            self.pdi_variant.addItem("Standard ATF · " + model, "standard:" + model)
        self.pdi_variant.addItem("Standard ATF · Add model…", "new_atf")
        self.gen1_card.layout().insertWidget(2, self.pdi_variant)
        self.gen2_card = card("eol", "Gen-2 EoL Calibration", "Calibrate chargers, run tests, program firmware and review reports.", "Open calibration")
        return home

    def _select_workspace(self, key):
        if key != self.workspace and (self._workspace_busy_reason("navigation") or self.legacy_page.device_open):
            if self.legacy_page.device_open:
                self.tabs.setCurrentWidget(self.legacy_page)
            elif self.load_setup.busy:
                self.tabs.setCurrentWidget(self.load_setup)
            else:
                self.tabs.setCurrentWidget(self.pdi_page if self.workspace == "pdi" else self.operator_page)
            QMessageBox.information(self, "Workflow in use", "Finish the active operation and close any open CAN device before switching.")
            return
        if key == "pdi":
            variant = self.pdi_variant.currentData()
            model = None
            if variant == "new_atf":
                from .pdi.standard import Profile, RUCHIRA
                from .pdi_page import RecipeDialog
                if self.pdi_controller.busy or self.pdi_page.refresh_pending:
                    QMessageBox.information(self, "Inspection in progress", "Finish the current operation first.")
                    return
                try:
                    dialog = RecipeDialog(Profile(self.atf_root, RUCHIRA), self, new_model=True)
                except (ValueError, OSError) as exc:
                    QMessageBox.warning(self, "Standard ATF", str(exc))
                    return
                if not dialog.exec():
                    return
                variant = "standard:" + dialog.saved.model
                self.pdi_variant.insertItem(self.pdi_variant.count() - 1, "Standard ATF · " + dialog.saved.model, variant)
                self.pdi_variant.setCurrentIndex(self.pdi_variant.findData(variant))
            if variant.startswith("standard:"):
                variant, model = variant.split(":", 1)
            if variant != self.pdi_page.variant or model != getattr(self.pdi_page, "atf_model", None):
                if self.pdi_controller.busy or self.pdi_page.refresh_pending:
                    QMessageBox.information(self, "Inspection in progress", "Wait until the current operation finishes.")
                    return
                if self.pdi_controller.session is not None:
                    self.pdi_page._save_exit()
                self.pdi_controller.switch_service(self._make_pdi_service)
                self.pdi_page.atf_model = model
                self.pdi_page.fetch_pdi_results = self.fetch_pdi_results if variant == "akasa" else None
                self.pdi_page.select_variant(variant)
        self.workspace = key
        self.subtitle.setText({"home": "TESTBENCH", "pdi": self.pdi_variant.currentText(), "eol": "GEN-2 EOL CALIBRATION"}[key])
        target = {"home": self.home_page, "pdi": self.pdi_page, "eol": self.operator_page}[key]
        self.tabs.setTabVisible(self.tabs.indexOf(target), True)
        self.tabs.setCurrentWidget(target)
        for index in range(self.tabs.count()):
            page = self.tabs.widget(index)
            common = page in (self.home_page, self.settings_page)
            pdi = page in (self.pdi_page, self.pdi_recipes, self.pdi_reports)
            if page is self.test_reports:
                self.tabs.setTabVisible(index, key != "home")
                continue
            self.tabs.setTabVisible(index, common or (pdi and key == "pdi") or (not pdi and key == "eol"))

    def _close_foreign_session(self, person):
        """After sign-in: keep an open calibration session only if this person started it; close any other
        person's (see station_identity). Returns a notice or ''."""
        try:
            closed = close_foreign_session(self.session_store, person.employee_id or person.name)
        except Exception as exc:
            return "A session left open by someone else could not be closed: " + str(exc)
        if not closed:
            return ""
        owner = (closed.get("operator") or {}).get("name") or (closed.get("operator") or {}).get("id", "")
        return (f"An open session was closed because it was started by another person ({owner}). "
                "Its attempts keep their recorded results; the report is in History reports.")

    def _reset_person_state(self):
        """After sign-out nothing of the last person stays on screen: scan fields, report text, PDI work order."""
        page = self.operator_page
        page.serial.clear()
        page._last_report = None
        page.report_status.setText("")
        page.stage.setText("Signed out")
        page.detail.setText("")
        self.pdi_page.reset_person_state()
        self.test_reports.reset()
        self._select_workspace("home")

    # ---- who is signed in (Ops sign-in at start-up; see startup_gate.py and current_operator.py)
    def run_gate(self):
        """Ask for the Ops sign-in. True when a verified person is now signed in, False when they chose Quit."""
        ok = run_startup_gate(self)
        self._signed_in_changed()
        return ok

    def _signed_in_changed(self):
        person = current_operator.current_person()
        self.user_label.setText("Signed in: " + (f"{person.name} ({person.employee_id})" if person and person.employee_id
                                                  else person.name) if person else "Not signed in")
        self.sign_out_button.setVisible(person is not None)
        notice = self._close_foreign_session(person) if person else ""
        if person:
            self.operator_page._session = self.session_store.active()
            self.operator_page.refresh()
            if notice:
                self.operator_page.stage.setText("Earlier session closed")
                self.operator_page.detail.setText(notice)
        self._syncing_bar = True
        try:
            self.pdi_page.signin.set_sign_in(SignIn(person) if person else None)
        finally:
            self._syncing_bar = False
        self.test_page.identity.set_operator(None)
        self.firmware_page.identity.set_operator(None)

    def _sign_out_blocked_reason(self):
        if self.operator_page.busy or self.session_store.is_open():
            return "Save and exit or end the calibration session before signing out."
        if self.test_controller.busy:
            return "Wait for the test program to finish before signing out."
        if self.firmware_controller.busy:
            return "Wait for firmware programming to finish before signing out."
        if self.pdi_controller.busy or self.pdi_page.signin.locked:
            return "Save and exit or end the PDI session before signing out."
        return ""

    def _pdi_signin_changed(self):
        if getattr(self, "_syncing_bar", False) or self.pdi_page.signin.sign_in is not None:
            return
        if current_operator.is_signed_in():  # Sign out was pressed on the PDI bar
            QTimer.singleShot(0, self.sign_out)

    def sign_out(self):
        """Back to the sign-in gate (the window is hidden until someone signs in). Blocked while anything is running."""
        reason = self._sign_out_blocked_reason()
        if reason:
            self._signed_in_changed()
            QMessageBox.information(self, "Sign out", reason)
            return False
        current_operator.clear()
        self._signed_in_changed()
        self._reset_person_state()
        self.hide()
        try:
            ok = self.run_gate()
        except Exception:
            ok = False  # whatever went wrong, nobody gets back in: the app exits cleanly
        if ok:
            self.show()
            return True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()
        return False

    def _tab_changed(self, index):
        if self.tabs.widget(index) is self.home_page and self.workspace != "home":
            self._select_workspace("home")
        if self.tabs.widget(index) is self.history_page:
            self.history_page.refresh()

    def _dashboard_saved(self):
        self.outbox_service.resume()
        self.pdi_outbox_service.resume()
        self.archive_service.resume()

    @staticmethod
    def _reports_root():
        docs = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        return (Path(docs) if docs else Path.home() / "Documents") / "Leanwatts" / "Gen-1 PDI" / "Reports"

    def _make_pdi_service(self):
        """Built on first use of the PDI tab. Instruments open only when a check or a test is started."""
        from .pdi.eic import EicAnalyzer
        from .pdi.load import MaynuoPdiLoad
        from .pdi.service import PdiService
        reports = self._reports_root()
        if self.pdi_page.variant == "standard":
            from .pdi.standard import StandardInspection
            return StandardInspection(self.atf_root, model=self.pdi_page.atf_model,
                                      reports_dir=reports / "Standard ATF", eic_factory=EicAnalyzer,
                                      tool_version=VERSION)
        if self.pdi_page.variant == "baxy":
            from .pdi.variant import CanInspection
            return CanInspection(self.data_dir / "pdi_baxy_4855", reports_dir=reports / "BAXY-CE-4855",
                                 eic_factory=EicAnalyzer,
                                 tool_version=VERSION, monitor_factory=self.legacy_page._monitor_factory)
        return PdiService(self.data_dir / "pdi", load_factory=MaynuoPdiLoad.for_port, reports_dir=reports,
                          eic_factory=EicAnalyzer, tool_version=VERSION,
                          work_order_recipes=self.dashboard_settings.work_order_recipes)

    def _auto_report(self, session, serial):
        """Queue a finished unit's PASS/FAIL report for the dashboard (never raises; see auto_report.py)."""
        result = maybe_queue_report(session, serial, self.dashboard_settings.settings()["station_name"],
                                    datetime.now().astimezone(), self.outbox, self.dashboard_settings)
        if result.queued:
            self.outbox_service.changed.emit()
        return result.message

    def fetch_worklist(self, wo_ref):
        """Download one work order's serial list. Called only on an explicit operator request, never on the instrument thread.
        Raises ValueError with an operator-facing message."""
        try:
            return self.dashboard_settings.client().work_order_serials(wo_ref)
        except DashboardError as exc:
            raise ValueError(exc.message) from None

    def fetch_pdi_results(self, wo_ref):
        """Ops's latest PDI result per serial for one work order (for the already-tested count). Background job."""
        try:
            return self.dashboard_settings.client().pdi_results(wo_ref)
        except DashboardError as exc:
            raise ValueError(exc.message) from None

    def fetch_work_order_recipe(self, wo_ref):
        """Ops's PDI recipe for one work order (background job). Raises OpsRecipeError: no_recipe (none assigned),
        unreachable (network, server error or Ops not set up), failed (Ops refused)."""
        try:
            client = self.dashboard_settings.client()
        except ValueError as exc:
            raise OpsRecipeError("unreachable", str(exc)) from None
        try:
            return client.work_order_recipe(wo_ref)
        except DashboardError as exc:
            if exc.code == "no_recipe":
                raise OpsRecipeError("no_recipe", exc.message) from None
            raise OpsRecipeError("unreachable" if exc.kind in ("network", "server") else "failed", exc.message) from None

    def fetch_work_orders(self):
        """The EoL work-order list for the dropdown. Runs on a background job; raises ValueError with a plain message."""
        try:
            return self.dashboard_settings.client().work_orders()
        except DashboardError as exc:
            raise ValueError(exc.message) from None

    def sign_off_work_order(self, wo_ref, operator, note, station):
        """Post one sign-off. Online only; nothing is queued. Raises ValueError with a plain message."""
        try:
            return self.dashboard_settings.client().sign_off(wo_ref, operator, note, station)
        except DashboardError as exc:
            raise ValueError(exc.message) from None

    def _update_busy(self):
        return bool(self.operator_page.busy or (getattr(self, "test_controller", None) and self.test_controller.busy) or self.session_store.is_open() or self.load_setup.busy
                    or (getattr(self, "firmware_controller", None) and self.firmware_controller.busy)
                    or (getattr(self, "pdi_controller", None) and self.pdi_controller.busy)
                    or self.legacy_page.device_open or self.legacy_page._live_future is not None)

    def _operator_active(self, active):
        firmware_busy = bool(getattr(self, "firmware_controller", None) and self.firmware_controller.busy)
        pdi_busy = bool(getattr(self, "pdi_controller", None) and self.pdi_controller.busy)
        active = active or self.test_controller.busy or firmware_busy or pdi_busy
        self.run_stop.setVisible(active)
        for index in range(self.settings_page.count()):
            self.settings_page.widget(index).setEnabled(not active)
        for page in (self.recipes, self.load_setup, self.legacy_page, self.home_page, self.pdi_recipes, self.pdi_reports):
            self.tabs.setTabEnabled(self.tabs.indexOf(page), not active)
        self.recipes.set_busy(active)
        self.mode_badge.setText("RUNNING" if active else
            "SIMULATION" if self.legacy_page.live_mode == "simulation" else "LIVE BENCH")
        self.tabs.setTabEnabled(self.tabs.indexOf(self.test_page), not self.operator_page.busy and not firmware_busy and not pdi_busy)
        self.tabs.setTabEnabled(self.tabs.indexOf(self.firmware_page), not self.operator_page.busy and not self.test_controller.busy and not pdi_busy)
        self.tabs.setTabEnabled(self.tabs.indexOf(self.operator_page), not self.test_controller.busy and not firmware_busy and not pdi_busy)
        self.tabs.setTabEnabled(self.tabs.indexOf(self.pdi_page),
                                not self.operator_page.busy and not self.test_controller.busy and not firmware_busy)

    def _test_active(self, active):
        self._operator_active(active)

    def _firmware_active(self, active):
        self._operator_active(active)

    def _pdi_active(self, active):
        self._operator_active(active)

    def _mode_changed(self, mode):
        self.operator_page.set_mode(mode)
        self.mode_badge.setText("SIMULATION" if mode == "simulation" else "LIVE BENCH")

    def _workspace_busy_reason(self, owner):
        """One instrument owner across independent workspaces and connection tools."""
        if self.operator_page.busy:
            return "Wait for Auto Calibration to finish."
        if owner != "test" and getattr(self, "test_controller", None) and self.test_controller.busy:
            return "Wait for the test program to finish."
        if owner != "firmware" and getattr(self, "firmware_controller", None) and self.firmware_controller.busy:
            return "Wait for firmware programming to finish."
        if owner != "pdi" and getattr(self, "pdi_controller", None) and self.pdi_controller.busy:
            return "Wait for the PDI test to finish."
        if owner == "pdi" and self.legacy_page.device_open:
            return "Close the CAN device on Manual Calibration before the PDI test."
        if self.load_setup.busy:
            return "Wait for the load connection operation to finish."
        page = self.legacy_page
        if page._live_closing or page._live_pending_operator is not None or page._live_shutdown_pending:
            return "Wait for the active Manual Calibration operation to finish."
        if owner == "firmware" and (page.device_open or page._live_future is not None):
            return "Close the CAN device on Manual Calibration before firmware programming."
        if page._live_future is not None and page._live_operation not in ("receive", "readback_poll"):
            return "Wait for the current CAN command to finish."
        return ""

    def _operator_live_reason(self, process, *, record=None):
        if getattr(self, "firmware_controller", None) and self.firmware_controller.busy:
            return "Wait for firmware programming to finish."
        if getattr(self, "pdi_controller", None) and self.pdi_controller.busy:
            return "Wait for the PDI test to finish."
        page = self.legacy_page
        if page.live_mode != "manual":
            return "Select Live manual control on Manual Calibration to run the charger."
        if page._live_closing:
            return "Waiting for the manual CAN connection to close."
        if page._live_pending_operator is not None or page._live_shutdown_pending:
            return "Wait for the queued CAN command to finish."
        if page._live_future is not None and page._live_operation not in ("receive", "readback_poll"):
            return "Wait for the current CAN command to finish."
        if self.load_setup.busy:
            return "Wait for the load connection check to finish."
        try:
            config = (self.load_setup.calibration_profile(for_calibration=False) if process == "test_only"
                      else self.load_setup.calibration_profile())
            error = AutomationSettings(**config["automation_settings"]).validate(calibration=process != "test_only")
            if error:
                return error
            if record is None:
                index = self.operator_page.variant.currentIndex()
                records = self.operator_page.records
                record = records[index] if 0 <= index < len(records) else None
            if record is not None:
                if record.get("simulation_only"):
                    return "Save an actual variant in Variant Recipes before running chargers."
                recipe = Recipe.from_dict(record["recipe"])
                error = (validate_test_recipe(recipe) if process == "test_only" else
                         recipe.validate_parameter_calibration() if process == "calibration" else recipe.validate_production())
                if error:
                    return "Variant recipe: " + error
                if recipe.max_voltage > 500 or recipe.max_current > 120 or recipe.max_power > 3700:
                    return "Variant limits exceed this M8437B's 500 V / 120 A / 3700 W ratings."
        except (ValueError, TypeError, KeyError) as exc:
            return str(exc)
        return ""

    def _operator_live_factory(self, recipe, process, cancel, *, test_start_method="external_restart", trace_sink=None):
        # Called on Qt's thread. Workers only use the frozen values below.
        config = copy.deepcopy(self.load_setup.calibration_profile(for_calibration=False) if process == "test_only"
                               else self.load_setup.calibration_profile())
        page = self.legacy_page
        can_index = int(page.device_index.currentText())
        bitrate = int(page.bitrate.currentText().lower().replace("kbps", "").strip()) * 1000
        settings = AutomationSettings(**config["automation_settings"])
        serial_settings = SerialSettings(config["port"], config["baudrate"], config["address"], config["parity"])
        monitor_factory = page._monitor_factory
        is_test = process in ("test", "post_test", "test_only")
        handoff = None if process in ("test", "post_test") else page.close_for_automatic_run()
        parameters = dict(recipe.device_settings)
        parameters.update(recipe.charger_values())

        def prepare():
            if handoff is not None:
                closed = handoff.result(timeout=15)
                if not isinstance(closed, dict) or closed.get("error") or closed.get("state") != "closed":
                    raise RuntimeError("Manual CAN did not confirm closing; the run was not started.")
            if cancel.is_set():
                raise RuntimeError("Start cancelled before opening the instruments.")
            bench = BenchSession(
                lambda: MaynuoLoad(serial_settings, recipe.max_voltage, recipe.max_current, recipe.max_power),
                monitor_factory=monitor_factory, can_index=can_index, bitrate=bitrate, settings=settings,
                protocol_approved=config["protocol_approved"], cc_mode_code=config["cc_mode_code"],
                cv_mode_code=config["cv_mode_code"], exclusive_confirmed=True,
                termination_ramp_approved=True, post_test_can_start=False, standalone_ready=is_test,
                test_start_method=test_start_method, trace_sink=trace_sink,
                charger_parameters=None if is_test else copy.deepcopy(parameters), cancellation_event=cancel)
            probe = bench.probe()
            if probe["identity"] != {"model_code": config["model_code"], "firmware_code": config["firmware_code"]}:
                raise RuntimeError("The load does not match this M8437B station profile.")
            return bench, settings
        return prepare

    def _start_shortcut(self):
        if self.tabs.currentWidget() is self.operator_page:
            self.operator_page.start("calibration")

    def _scan_shortcut(self):
        if self.workspace != "eol" or not self.operator_page.isEnabled():
            return
        self.tabs.setCurrentWidget(self.operator_page)
        self.operator_page.serial.setFocus()
        self.operator_page.serial.selectAll()

    def _stop_shortcut(self):
        if self.firmware_controller.busy:
            self.firmware_controller.stop()
        elif self.test_controller.busy:
            self.test_controller.stop()
        elif self.pdi_controller.busy:
            self.pdi_controller.stop()
        else:
            self.operator_page.stop()

    def _finish_pending_close(self):
        if not (self.operator_page.busy or self.test_controller.busy or self.firmware_controller.busy or self.pdi_controller.busy):
            self._close_timer.stop()
            self.close()

    def closeEvent(self, event):
        if self._closing:
            event.accept()
            return
        if self.operator_page.busy or self.test_controller.busy or self.firmware_controller.busy or self.pdi_controller.busy:
            self.operator_page.stop()
            self.test_controller.stop()
            self.firmware_controller.stop()
            self.pdi_controller.stop()
            self._close_timer.start()
            event.ignore()
            return
        self._closing = True
        self.outbox_service.stop()
        self.pdi_outbox_service.stop()
        self.archive_service.stop()
        self.test_reports.dispose()
        self.pdi_page.dispose()
        self.dashboard_page.dispose()
        self.operator_page.dispose()
        self.test_controller.dispose()
        self.firmware_controller.dispose()
        self.recipes.dispose()
        self.load_setup.dispose()
        self.update_page.dispose()
        self.legacy_page.dispose()
        event.accept()


def _station_locks(root, data):
    """Acquire both locks or release both before offering a retry."""
    while True:
        held = []
        for label, path in (("Application", root / ".app-running.lock"),
                            ("Station data", data / ".station-running.lock")):
            lock = QLockFile(str(path))
            lock.setStaleLockTime(0)  # never evict a running test because of elapsed time
            if lock.tryLock(750):
                held.append(lock)
                continue
            for previous in reversed(held):
                previous.unlock()
            if lock.error() == QLockFile.LockError.LockFailedError:
                title = "Testbench in use"
                message = f"{label} is locked. Check for an existing Testbench window or a station still closing."
                info = lock.getLockInfo()
                if info and len(info) >= 3:
                    pid, host, app_name = info[-3:]
                    if isinstance(pid, int) and pid > 0:
                        message += f"\nRecorded owner: {app_name} on {host} (PID {pid})."
            else:
                title = "Cannot lock station"
                message = f"Cannot create the {label.lower()} lock. Check folder permissions and available disk space."
            buttons = QMessageBox.StandardButton
            choice = QMessageBox.warning(None, title, message + f"\n{path}\n\nRetry after resolving the issue. Do not delete station files.",
                                         buttons.Retry | buttons.Cancel, buttons.Cancel)
            if choice != buttons.Retry:
                return []
            break
        else:
            return held


def _station_name(data_dir):
    try:
        return DashboardSettings(data_dir).settings()["station_name"]
    except Exception:
        return ""


def main(argv=None):
    parser = argparse.ArgumentParser()
    root = Path(__file__).resolve().parent.parent
    parser.add_argument("--data", type=Path, default=root / "calibration_data")
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--original-ui", action="store_true")
    parser.add_argument("--simulation", action="store_true")
    args = parser.parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(f"{PRODUCT} {VERSION}")
    app.setWindowIcon(app_icon())
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Leanwatts.Testbench.Gen2")
    theme.load_fonts()
    app.setFont(theme.ui_font(14))
    app.setStyleSheet(theme.STYLESHEET)
    try:
        args.data.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        QMessageBox.critical(None, "Cannot open station folder", str(exc))
        return 1
    applog.setup(args.data, lambda: _station_name(args.data))
    locks = _station_locks(root, args.data)
    if not locks:
        return 1
    try:
        window = CalibrationWindow(args.data, seed_bundled=True)
    except Exception as exc:
        for lock in reversed(locks):
            lock.unlock()
        QMessageBox.critical(None, "Could not open station", str(exc))
        return 1
    # Only the real start-up asks for the Ops sign-in; windows built by tests do not. (--preview is a
    # screenshot that closes itself and has no one to sign in.)
    if not args.preview and not window.run_gate():
        window.close()
        for lock in reversed(locks):
            lock.unlock()
        return 0
    if not args.simulation:
        window.legacy_page.mode_select.setCurrentIndex(2)
    else:
        window.operator_page.set_mode("simulation")
    if args.original_ui:
        window._select_workspace("eol")
        window.tabs.setCurrentWidget(window.legacy_page)
    size = app.primaryScreen().availableGeometry().size()
    window.resize(min(1400, size.width() - 16), min(900, size.height() - 36))
    window.show()
    if args.preview:
        def capture():
            args.preview.parent.mkdir(parents=True, exist_ok=True)
            window.grab().save(str(args.preview))
            window.close()
            app.quit()
        QTimer.singleShot(600, capture)
    result = app.exec()
    for lock in reversed(locks):
        lock.unlock()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
