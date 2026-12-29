"""Live trace for the PDI test screen: voltage over current on a shared time axis (pyqtgraph).

Display only. Points arrive on the GUI thread (the controller hands readings over through a signal), go into a
bounded buffer, and the plots redraw at most about four times a second while visible.
"""
from __future__ import annotations

import math
import time
from collections import deque

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from . import theme

MAX_POINTS = 4000          # ring buffer size
WINDOW_S = 15 * 60         # show at most the last 15 minutes
REDRAW_MS = 250            # <= 4 redraws a second
STAGE_NAMES = {"ocv": "OCV", "v53": "53 V CV", "v55": "55 V CV", "cutoff": "Cutoff"}


def _stage_colour(key):
    return {"ocv": theme.INFO_BASE, "v53": theme.ACCENT, "v55": theme.HIGHLIGHT, "cutoff": theme.WARNING}.get(key, theme.MUTED)


class TraceBuffer:
    """Bounded time series of (t, volts, amps, stage) plus the stage segments they fall in."""

    def __init__(self, max_points=MAX_POINTS, window_s=WINDOW_S):
        self.window_s = window_s
        self.points = deque(maxlen=max_points)
        self.segments = []  # [stage, t_start, t_end or None]
        self.t0 = None

    def clear(self):
        self.points.clear()
        self.segments = []
        self.t0 = None

    def __len__(self):
        return len(self.points)

    @staticmethod
    def _num(value):
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None

    def add(self, t, volts, amps, stage):
        volts, amps = self._num(volts), self._num(amps)
        if volts is None and amps is None:
            return False
        if self.t0 is None:
            self.t0 = t
        rel = t - self.t0
        self.points.append((rel, volts, amps, stage))
        self.mark_stage(stage, rel)
        # drop what has scrolled out of the window (the deque already caps the count)
        while self.points and rel - self.points[0][0] > self.window_s:
            self.points.popleft()
        return True

    def mark_stage(self, stage, rel):
        if stage is None:
            return
        if self.segments and self.segments[-1][0] == stage and self.segments[-1][2] is None:
            return
        if self.segments and self.segments[-1][2] is None:
            self.segments[-1][2] = rel
        self.segments.append([stage, rel, None])
        del self.segments[:-12]

    def end_open_segment(self, rel):
        if self.segments and self.segments[-1][2] is None:
            self.segments[-1][2] = rel


class PdiTrace(QWidget):
    def __init__(self):
        super().__init__()
        import pyqtgraph as pg
        self._pg = pg
        self.buffer = TraceBuffer()
        self.redraws = 0
        self._dirty = False
        self._stage = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(REDRAW_MS)
        self._timer.timeout.connect(self._tick)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(110)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        head = QHBoxLayout()
        self.stage_label = QLabel("Trace: waiting for a test")
        self.stage_label.setStyleSheet(f"color: {theme.TEXT2}; font-size: 13px; font-weight: 600;")
        head.addWidget(self.stage_label, 1)
        self.legend = QLabel(self._legend_html())
        self.legend.setStyleSheet("font-size: 12px;")
        head.addWidget(self.legend)
        lay.addLayout(head)

        self.v_plot = pg.PlotWidget()
        self.a_plot = pg.PlotWidget()
        for plot in (self.v_plot, self.a_plot):
            theme.style_plot(plot)
            plot.setMenuEnabled(False)
            plot.setMouseEnabled(False, False)
            plot.hideButtons()
            plot.getPlotItem().getAxis("left").setWidth(52)
            lay.addWidget(plot, 1)
        self.v_plot.getPlotItem().getAxis("bottom").setStyle(showValues=False)
        self.v_plot.setLabel("left", "V")
        self.a_plot.setLabel("left", "A")
        self.a_plot.setLabel("bottom", "s")
        self.a_plot.setXLink(self.v_plot)
        self.v_curve = self.v_plot.plot(pen=pg.mkPen(theme.INFO_BASE, width=2))
        self.a_curve = self.a_plot.plot(pen=pg.mkPen(theme.SUCCESS, width=2))
        self._bands = {}      # (plot id, index) -> LinearRegionItem
        self.threshold = None
        self.window = None
        self.limits = {}

    # ---------------------------------------------------------------- setup
    @staticmethod
    def _legend_html():
        return (f"<span style='color:{theme.INFO_BASE}'>&#9632; Load voltage</span> &nbsp; "
                f"<span style='color:{theme.SUCCESS}'>&#9632; Load current</span> &nbsp; "
                f"<span style='color:{theme.MUTED}'>- - Limit</span>")

    def set_recipe(self, recipe):
        """Reference lines from the recipe (peak current minimum, cutoff window). A missing recipe omits them."""
        self.stage_names = STAGE_NAMES
        if getattr(recipe, "model", None) and hasattr(recipe, "cv1"):
            self.stage_names = dict(STAGE_NAMES, v53=f"{recipe.cv1:g} V CV", v55=f"{recipe.cv2:g} V CV")
        pg = self._pg
        for item, plot in ((self.threshold, self.a_plot), (self.window, self.v_plot)):
            if item is not None:
                plot.removeItem(item)
        self.threshold = self.window = None
        peak_min = getattr(recipe, "peak_min", None)
        low, high = getattr(recipe, "low", None), getattr(recipe, "high", None)
        self.limits = {"peak_min": peak_min, "low": low, "high": high}
        if isinstance(peak_min, (int, float)):
            self.threshold = pg.InfiniteLine(pos=peak_min, angle=0, pen=pg.mkPen(theme.MUTED, width=1, style=Qt.PenStyle.DashLine))
            self.a_plot.addItem(self.threshold)
        if isinstance(low, (int, float)) and isinstance(high, (int, float)):
            colour = QColor(theme.SUCCESS)
            colour.setAlpha(30)
            self.window = pg.LinearRegionItem(values=(low, high), orientation="horizontal", brush=colour,
                                              pen=pg.mkPen(theme.SUCCESS, width=1, style=Qt.PenStyle.DashLine),
                                              movable=False)
            self.window.setZValue(-5)
            self.v_plot.addItem(self.window)

    def clear(self):
        self.buffer.clear()
        self._dirty = False
        self._stage = None
        self._timer.stop()
        self.v_curve.setData([], [])
        self.a_curve.setData([], [])
        for band in self._bands.values():
            band.hide()
        self.stage_label.setText("Trace: waiting for a test")

    def stop(self):
        self._timer.stop()

    # ---------------------------------------------------------------- data in (GUI thread only)
    def add_point(self, volts, amps, stage=None, t=None):
        if self.buffer.add(time.monotonic() if t is None else t, volts, amps, stage if stage else self._stage):
            self._dirty = True
            self._schedule()

    def set_stage(self, stage, running=True):
        self._stage = stage if running else self._stage
        if stage and running:
            rel = (time.monotonic() - self.buffer.t0) if self.buffer.t0 is not None else None
            if rel is not None:
                self.buffer.mark_stage(stage, rel)
            self.stage_label.setText("Stage: " + getattr(self, "stage_names", STAGE_NAMES).get(stage, str(stage)))
            self._dirty = True
            self._schedule()

    def _schedule(self):
        if not self._timer.isActive():
            self._timer.start()

    def _tick(self):
        if self._dirty and self.isVisible():
            self.redraw()
        elif self._dirty:
            self._timer.start()  # hidden: look again later without drawing

    # ---------------------------------------------------------------- drawing
    def redraw(self):
        self._dirty = False
        self.redraws += 1
        pts = list(self.buffer.points)
        ts = [p[0] for p in pts]
        vs = [(p[0], p[1]) for p in pts if p[1] is not None]
        amps = [(p[0], p[2]) for p in pts if p[2] is not None]
        self.v_curve.setData([p[0] for p in vs], [p[1] for p in vs])
        self.a_curve.setData([p[0] for p in amps], [p[1] for p in amps])
        if ts:
            lo, hi = ts[0], max(ts[-1], ts[0] + 10)
            self.v_plot.setXRange(lo, hi, padding=0.02)
        self._draw_bands(ts[-1] if ts else 0)

    def _draw_bands(self, now_rel):
        pg = self._pg
        for index, (stage, start, end) in enumerate(self.buffer.segments):
            for plot in (self.v_plot, self.a_plot):
                key = (id(plot), index)
                band = self._bands.get(key)
                if band is None:
                    band = pg.LinearRegionItem(values=(0, 1), orientation="vertical", movable=False,
                                               pen=pg.mkPen(None))
                    band.setZValue(-10)
                    plot.addItem(band)
                    self._bands[key] = band
                colour = QColor(_stage_colour(stage))
                colour.setAlpha(34)
                band.setBrush(colour)
                band.setRegion((start, end if end is not None else max(now_rel, start + 0.1)))
                band.show()
        for (pid, index), band in self._bands.items():
            if index >= len(self.buffer.segments):
                band.hide()
