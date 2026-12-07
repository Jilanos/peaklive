"""Benchmark trace opening and graph navigation on large synthetic captures.

Each subcommand prints one JSON object so results can be tabulated:

    # 1. Write a realistic capture (ASC or text TRC) and a matching DBC.
    uv run python scripts/bench_trace_navigation.py generate \
        --size-mb 100 --format asc --ids 120 --out build/perf

    # 2. Time the pure pipeline stages (parse, parse + DBC decode), no Qt.
    uv run python scripts/bench_trace_navigation.py stages \
        build/perf/trace-100mb.asc build/perf/trace-120ids.dbc

    # 3. Open the capture through the real MainWindow (offscreen Qt), then
    #    drive zoom, pan, fit, add signal and remove signal and time each.
    QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app \
        build/perf/trace-100mb.asc build/perf/trace-120ids.dbc --signals 4

    # 4. Compare translucent and opaque grid repaints per lane.
    QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py paint

    # 5. Isolate synchronous zoom/pan calls on a reusable SQLite history.
    QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py metadata

Generated files belong under `build/` (gitignored). Each `app` run should be
its own process so `peak_rss_mb` (ru_maxrss) describes that case only.
"""

from __future__ import annotations

import argparse
import json
import math
import resource
import sys
import time
from pathlib import Path

BASE_ID = 0x100
SIGNALS_PER_MESSAGE = 4
#: Operator-measured density (see peaklive.analysis.benchmark): ~1858 frames/s.
FRAMES_PER_SECOND = 1858.0
#: Distinct payloads cycled per message; the waveform period in frames.
PAYLOAD_PERIOD = 4096


def _peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


# ---------------------------------------------------------------- generate


def _dbc_text(ids: int) -> str:
    lines = ['VERSION ""', "", "NS_ :", "", "BS_:", "", "BU_: ECU", ""]
    for index in range(ids):
        lines.append(f"BO_ {BASE_ID + index} Msg{index:03d}: 8 ECU")
        for slot in range(SIGNALS_PER_MESSAGE):
            lines.append(
                f' SG_ Sig{index:03d}_{slot} : {slot * 16}|16@1+ (0.01,-100) '
                f'[-100|555.35] "u" ECU'
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def _payload_table(index: int) -> list[str]:
    """Deterministic, non-trivial waveforms: sine, ramp, square, noise-ish."""
    table = []
    for step in range(PAYLOAD_PERIOD):
        phase = 2 * math.pi * step / PAYLOAD_PERIOD
        words = (
            int(32768 + 30000 * math.sin(phase + index)),
            (step * 16 + index * 97) % 65536,
            40000 if (step // 512) % 2 else 20000,
            (step * 2654435761 + index) % 65536,
        )
        payload = b"".join(word.to_bytes(2, "little") for word in words)
        table.append(" ".join(f"{byte:02X}" for byte in payload))
    return table


def generate(size_mb: float, fmt: str, ids: int, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    dbc = out / f"trace-{ids}ids.dbc"
    dbc.write_text(_dbc_text(ids), encoding="utf-8")
    capture = out / f"trace-{size_mb:g}mb-{ids}ids.{fmt}"
    tables = [_payload_table(index) for index in range(ids)]
    target = int(size_mb * 1_000_000)
    interval = 1.0 / FRAMES_PER_SECOND
    started = time.perf_counter()
    written = 0
    frame = 0
    with capture.open("w", encoding="ascii", newline="\n") as handle:
        if fmt == "asc":
            header = "date Mon Dec 7 09:00:00.000 am 2026\nbase hex  timestamps absolute\n"
            header += "internal events logged\nBegin Triggerblock Mon Dec 7 09:00:00.000 am 2026\n"
        else:
            header = (
                ";$FILEVERSION=1.1\n;$STARTTIME=46000.375\n;\n"
                ";   Message Number\n;   |         Time Offset (ms)\n"
                ";   |         |        Type\n;   |         |        |        ID (hex)\n"
                ";   |         |        |        |     Data Length\n"
                ";   |         |        |        |     |   Data Bytes (hex) ...\n"
                ";---+--   ----+----  --+--  ----+---  +  -+ -- -- -- -- -- -- --\n"
            )
        handle.write(header)
        written += len(header)
        chunk: list[str] = []
        while written < target:
            index = frame % ids
            identifier = BASE_ID + index
            data = tables[index][(frame // ids) % PAYLOAD_PERIOD]
            timestamp = frame * interval
            if fmt == "asc":
                line = f"{timestamp:11.6f} 1  {identifier:X}             Rx   d 8 {data}\n"
            else:
                line = (
                    f"{frame + 1:7d}) {timestamp * 1000:12.1f}  Rx     "
                    f"{identifier:04X}  8  {data}\n"
                )
            chunk.append(line)
            written += len(line)
            frame += 1
            if len(chunk) >= 50_000:
                handle.write("".join(chunk))
                chunk.clear()
        if fmt == "asc":
            chunk.append("End TriggerBlock\n")
        handle.write("".join(chunk))
    return {
        "mode": "generate",
        "capture": str(capture),
        "dbc": str(dbc),
        "bytes": capture.stat().st_size,
        "frames": frame,
        "ids": ids,
        "signals_in_dbc": ids * SIGNALS_PER_MESSAGE,
        "duration_s": round(frame * interval, 1),
        "generate_s": round(time.perf_counter() - started, 2),
    }


# ------------------------------------------------------------------ stages


def stages(capture: Path, dbc: Path) -> dict:
    from peaklive.analysis.dbc import DbcCatalog
    from peaklive.analysis.replay import iter_trace
    from peaklive.domain.models import CanFrame

    result: dict = {"mode": "stages", "capture": capture.name, "bytes": capture.stat().st_size}
    started = time.perf_counter()
    frames = 0
    for record in iter_trace(capture):
        if isinstance(record, CanFrame):
            frames += 1
    parse_s = time.perf_counter() - started
    result.update(frames=frames, parse_s=round(parse_s, 2),
                  parse_us_per_frame=round(parse_s / frames * 1e6, 2),
                  parse_mb_per_s=round(result["bytes"] / 1e6 / parse_s, 1))

    catalog = DbcCatalog()
    catalog.load(dbc)
    started = time.perf_counter()
    decoded_signals = 0
    for record in iter_trace(capture):
        if isinstance(record, CanFrame):
            decoded_signals += len(catalog.decode(record))
    both_s = time.perf_counter() - started
    result.update(parse_decode_s=round(both_s, 2),
                  decode_us_per_frame=round((both_s - parse_s) / frames * 1e6, 2),
                  decoded_signals=decoded_signals,
                  peak_rss_mb=round(_peak_rss_mb(), 1))
    return result


# --------------------------------------------------------------------- app


class _Clock:
    """Event-loop pump that records wall time and the slowest single pass."""

    def __init__(self) -> None:
        from PySide6.QtCore import QCoreApplication

        self._process = QCoreApplication.processEvents

    def pump_until(self, done, deadline_s: float) -> tuple[float, float, bool]:
        started = time.perf_counter()
        slowest = 0.0
        while not done():
            if time.perf_counter() - started > deadline_s:
                return time.perf_counter() - started, slowest, False
            tick = time.perf_counter()
            self._process()
            slowest = max(slowest, time.perf_counter() - tick)
            time.sleep(0.0005)
        return time.perf_counter() - started, slowest, True


class _MainThreadSampler:
    """Sample the GUI thread's Python stack every few ms (cProfile in 3.12+
    sees every thread through sys.monitoring, which hides who blocked Qt)."""

    def __init__(self, interval_s: float = 0.002) -> None:
        import threading

        self._interval = interval_s
        self._target = threading.main_thread().ident
        self._stop = threading.Event()
        self._inclusive: dict[str, int] = {}
        self._leaf: dict[str, int] = {}
        self.samples = 0
        self.busy = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):  # type: ignore[no-untyped-def]
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            frame = sys._current_frames().get(self._target)
            seen = set()
            leaf = None
            while frame is not None:
                code = frame.f_code
                name = code.co_filename
                if "site-packages" in name or "/src/peaklive/" in name:
                    short = name.split("site-packages/")[-1].split("/src/")[-1]
                    key = f"{short}:{code.co_firstlineno}({code.co_name})"
                    leaf = leaf or key
                    if key not in seen:
                        seen.add(key)
                        self._inclusive[key] = self._inclusive.get(key, 0) + 1
                frame = frame.f_back
            if leaf:
                self._leaf[leaf] = self._leaf.get(leaf, 0) + 1
                self.busy += 1
            self.samples += 1

    def top(self, count: int = 8) -> dict:
        def ms(table: dict[str, int]) -> list[str]:
            ranked = sorted(table.items(), key=lambda item: -item[1])[:count]
            return [f"{hits * self._interval * 1000:.0f}ms {key}" for key, hits in ranked]

        return {
            # Share of samples where the GUI thread was running app/library
            # Python; the rest is Qt C++ work, idle waits, or waiting for the GIL.
            "python_busy_pct": round(100 * self.busy / max(1, self.samples), 1),
            "inclusive": ms(self._inclusive),
            "leaf": ms(self._leaf),
        }


def _graph_settled(window) -> bool:  # type: ignore[no-untyped-def]
    panel = window.graph_panel
    worker = panel._history_worker
    return (
        not panel._viewport_refresh_timer.isActive()
        and (worker is None or not worker.isRunning())
        and window._signal_decode_worker is None
        and not panel._measurement_refresh_timer.isActive()
    )


def _points_later(window, clock) -> int:  # type: ignore[no-untyped-def]
    """Points shown once two more idle seconds have passed (late-data check)."""
    ends = time.perf_counter() + 2.0
    clock.pump_until(lambda: time.perf_counter() > ends, 5.0)
    return _points(window)


def _points(window) -> int:  # type: ignore[no-untyped-def]
    total = 0
    for curve in window.graph_panel.curves.values():
        x_data = curve.getData()[0]
        total += 0 if x_data is None else len(x_data)
    return total


def app(
    capture: Path, dbc: Path, signal_count: int, deadline_s: float, sample: bool,
    open_only: bool = False,
) -> dict:
    import tempfile

    from PySide6.QtWidgets import QApplication

    from peaklive.adapters import FakeCanAdapter
    from peaklive.services.profiles import ProfileStore
    from peaklive.ui import MainWindow

    QApplication.instance() or QApplication([])
    clock = _Clock()
    settings = Path(tempfile.mkdtemp(prefix="peaklive-bench-"))
    window = MainWindow(ProfileStore(settings), FakeCanAdapter)
    window.resize(1600, 900)
    window.show()
    window._load_dbc_path(dbc)
    names = list(window._catalog.signal_names())
    # Spread the chosen signals over different messages (4 signals/message).
    chosen = [names[i * SIGNALS_PER_MESSAGE * 7 % len(names)] for i in range(signal_count)]
    window._selected_signal_names = set(chosen)
    window._sync_graphs()
    result: dict = {
        "mode": "app", "capture": capture.name, "bytes": capture.stat().st_size,
        "dbc_signals": len(names), "selected": signal_count,
    }

    # ---- Scenario 1: open the capture until the historical view is ready.
    open_sampler = _MainThreadSampler(0.005) if sample else None
    if open_sampler:
        open_sampler.__enter__()
    started = time.perf_counter()
    window._open_trace(capture)
    open_call_s = time.perf_counter() - started
    parsed_s, slowest_parse, ok = clock.pump_until(
        lambda: window._replay_worker is None, deadline_s
    )
    ready_s, slowest_ready, ok2 = clock.pump_until(
        lambda: window._historical_view_ready, deadline_s
    )
    settle_s, slowest_settle, _ = clock.pump_until(lambda: _graph_settled(window), 60)
    result["open"] = {
        "ok": ok and ok2,
        "open_call_ms": round(open_call_s * 1000, 1),
        "parsed_s": round(open_call_s + parsed_s, 2),
        "ready_s": round(open_call_s + parsed_s + ready_s, 2),
        "first_paint_s": round(open_call_s + parsed_s + ready_s + settle_s, 2),
        "slowest_tick_ms": round(max(slowest_parse, slowest_ready, slowest_settle) * 1000, 1),
        "accepted_frames": window._facts._frames,
        "peak_rss_mb_after_open": round(_peak_rss_mb(), 1),
    }
    if open_sampler:
        open_sampler.__exit__()
        result["open"]["gui_thread_hotspots"] = open_sampler.top(12)
    history = window._history
    if history is not None and history.path.exists():
        index = history.path.with_suffix(".frames.sqlite3")
        result["open"]["frame_index_bytes"] = index.stat().st_size if index.exists() else 0
        result["open"]["history_db_mb"] = round(history.path.stat().st_size / 1e6, 1)
    if not (ok and ok2):
        window.close()
        return result

    # Measure a user leaving the tail and scrolling back, including viewport paint.
    table = window.trace_panel.table
    window.trace_panel.set_follow_tail(False)
    table.scrollToTop()
    table.grab()
    clock._process()
    tick = time.perf_counter()
    table.scrollToBottom()
    table.grab()
    result["trace_scroll"] = {
        "bottom_paint_ms": round((time.perf_counter() - tick) * 1000, 3),
        "rows": table.model().rowCount(),
        "at_bottom": table.verticalScrollBar().value() == table.verticalScrollBar().maximum(),
    }
    window.trace_panel.set_follow_tail(True)
    if open_only:
        window.close()
        return result

    # ---- Synchronous GUI-thread SQL that every navigation step runs.
    sql = {}
    for label, call in (
        ("history.bounds", history.bounds),
        ("history.data_revision", history.data_revision),
        ("history.signal_bounds", lambda: history.signal_bounds(chosen[0]) if chosen else None),
    ):
        samples = []
        for _ in range(5):
            tick = time.perf_counter()
            call()
            samples.append(time.perf_counter() - tick)
        sql[label] = round(sorted(samples)[2] * 1000, 2)
    result["gui_thread_sql_median_ms"] = sql

    panel = window.graph_panel

    def step(label: str, action) -> dict:  # type: ignore[no-untyped-def]
        sampler = _MainThreadSampler() if sample else None
        if sampler:
            sampler.__enter__()
        counters.update(refresh_data=0, viewport_reads=0)
        landed.clear()
        before = curve_identity()
        tick = tick0 = time.perf_counter()
        action()
        sync_ms = (time.perf_counter() - tick) * 1000

        def settled_now() -> bool:
            if not landed and curve_identity() != before:
                landed.append(time.perf_counter())
            return time.perf_counter() - tick0 > 0.15 and _graph_settled(window)

        # The viewport read is debounced (75 ms) and range signals can land a
        # tick late, so never declare "settled" before 150 ms have passed.
        settle, slowest, settled = clock.pump_until(
            settled_now, deadline_s
        )
        tick = time.perf_counter()
        panel.grab()  # force a real paint of every lane at this viewport
        paint_ms = (time.perf_counter() - tick) * 1000
        if sampler:
            sampler.__exit__()
            hot[label] = sampler.top()
        low, high = panel.visible_window() or (0.0, 0.0)
        return {
            "step": label,
            "sync_ms": round(sync_ms, 1),
            "until_data_ms": round(settle * 1000, 1),
            "slowest_tick_ms": round(slowest * 1000, 1),
            "paint_ms": round(paint_ms, 1),
            "total_ms": round(sync_ms + settle * 1000 + paint_ms, 1),
            "settled": settled,
            "window_s": round(high - low, 2),
            "points": _points(window),
            "lanes": len(panel.curves),
            # First moment any curve received new data after the action.
            "data_landed_ms": round((landed[0] - tick0) * 1000, 1) if landed else None,
            "refresh_data_calls": counters["refresh_data"],
            "viewport_reads_started": counters["viewport_reads"],
            "note": panel.note.level,
            "points_after_2s": _points_later(window, clock),
        }

    def pan(fraction: float):  # type: ignore[no-untyped-def]
        def run() -> None:
            view = panel.anchor_plot.getViewBox()
            low, high = view.viewRange()[0]
            view.translateBy(x=(high - low) * fraction)
        return run

    hot: dict = {}
    counters = {"refresh_data": 0, "viewport_reads": 0}
    landed: list[float] = []
    import peaklive.ui.panels.graph_stack as graph_stack_module

    original_viewport = graph_stack_module.viewport
    original_worker = graph_stack_module.HistoryViewportWorker

    def counting_viewport(*args, **kwargs):  # type: ignore[no-untyped-def]
        counters["refresh_data"] += 1  # refresh_data() calls viewport() exactly once
        return original_viewport(*args, **kwargs)

    class CountingWorker(original_worker):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            counters["viewport_reads"] += 1
            super().__init__(*args, **kwargs)

    graph_stack_module.viewport = counting_viewport
    graph_stack_module.HistoryViewportWorker = CountingWorker

    def curve_identity() -> tuple:
        return tuple(id(curve.xData) for curve in panel.curves.values())

    nav = []
    nav.append(step("fit", panel.fit))
    nav.append(step("zoom_in_x2", lambda: panel.zoom(0.5)))
    nav.append(step("zoom_in_x2_b", lambda: panel.zoom(0.5)))
    nav.append(step("zoom_in_x10_exact", lambda: panel.zoom(0.1)))
    nav.append(step("pan_right_25pct", pan(0.25)))
    nav.append(step("pan_left_25pct", pan(-0.25)))
    nav.append(step("zoom_out_x10", lambda: panel.zoom(10.0)))
    nav.append(step("zoom_out_x4", lambda: panel.zoom(4.0)))
    nav.append(step("pan_right_10pct_overview", pan(0.10)))
    nav.append(step("fit_again_cached", panel.fit))
    result["navigation"] = nav

    # ---- Add then remove a signal that was never decoded.
    extra = names[len(names) // 2]
    edits = []
    edits.append(step("add_signal_new", lambda: window._signal_shown_changed(extra, True)))
    edits.append(step("remove_signal", lambda: window._signal_shown_changed(extra, False)))
    edits.append(step("add_signal_again", lambda: window._signal_shown_changed(extra, True)))
    edits.append(step("zoom_in_x2_after_add", lambda: panel.zoom(0.5)))
    result["signal_edits"] = edits
    result["peak_rss_mb"] = round(_peak_rss_mb(), 1)
    if sample:
        result["gui_thread_hotspots"] = hot
    window.close()
    return result


def metadata_navigation(path: Path, samples: int, signals: int, repeats: int) -> dict:
    """Isolate range-change calls and metadata reads, without event-loop paint.

    Reuse a real SQLite history across runs. The default sample count models
    four selected signals in the audit's 500 MB / 120-identifier capture.
    This does not measure asynchronous viewport reads or time to correct data.
    """
    import statistics

    from PySide6.QtWidgets import QApplication

    from peaklive.analysis import HistoricalSignalStore, SeriesStore
    from peaklive.ui.panels.graph_stack import GraphStackPanel

    if samples <= 0 or signals <= 0 or repeats <= 0:
        raise ValueError("samples, signals and repeats must be positive")
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists()
    QApplication.instance() or QApplication([])
    with HistoricalSignalStore(path) as history:
        if not exists:
            for offset in range(0, samples, 4096):
                history.append_many(
                    (f"signal{i % signals}", i // signals * 120 / 1858, i % 101, None)
                    for i in range(offset, min(offset + 4096, samples))
                )
        if history.data_revision()[0] != samples:
            raise ValueError("Existing history has a different sample count; use a new path")
        panel = GraphStackPanel()
        panel.begin_session(live=False)
        panel.sync(SeriesStore(), {f"signal{i}" for i in range(signals)})
        panel._history = history
        panel.zoom(0.5)
        result = {"mode": "metadata", "samples": samples, "signals": signals,
                  "repeats": repeats}
        try:
            for name, action in (
                ("bounds", history.bounds),
                ("revision", history.data_revision),
                ("zoom", lambda: panel.zoom(0.999)),
                ("pan", lambda: panel.anchor_plot.getViewBox().translateBy(x=0.01)),
                ("refresh_metadata", lambda: (
                    history.bounds(), history.bounds(), history.bounds(), history.data_revision()
                )),
            ):
                timings = []
                for _ in range(repeats):
                    start = time.perf_counter()
                    action()
                    timings.append((time.perf_counter() - start) * 1000)
                result[name + "_median_ms"] = round(statistics.median(timings), 4)
        finally:
            panel._history = None
            panel.close()
        return result


def paint(points: int, repeats: int) -> dict:
    """Cost of repainting one lane like GraphStackPanel builds it, by variant."""
    import numpy as np
    import pyqtgraph as pg
    from PySide6.QtWidgets import QApplication

    from peaklive.ui import theme
    from peaklive.ui.panels.graph_axis import GraphAxis

    QApplication.instance() or QApplication([])
    x = np.linspace(0.0, 4000.0, points)
    y = np.sin(x / 50.0) * 100 + np.random.default_rng(1).normal(0, 5, points)
    variants = {
        "as_shipped_pen2_axes": dict(width=2, axes=True),
        "opaque_grid_pen2_axes": dict(width=2, axes=True, opaque=True),
        "pen1_axes": dict(width=1, axes=True),
        "pen2_axes_no_grid": dict(width=2, axes=True, grid=False),
        "pen2_no_axes": dict(width=2, axes=False),
        "pen1_no_axes": dict(width=1, axes=False),
    }
    result: dict = {"mode": "paint", "points": points, "lane_px": "1600x220"}
    for label, variant in variants.items():
        axes = (
            {side: GraphAxis(side) for side in ("left", "bottom")}
            if variant.get("opaque") else None
        )
        plot = pg.PlotWidget(axisItems=axes)
        plot.setBackground(theme.PLOT_BACKGROUND)
        plot.resize(1600, 220)
        if variant.get("grid", True):
            plot.showGrid(x=True, y=True, alpha=0.25)
        if not variant["axes"]:
            plot.hideAxis("left")
            plot.hideAxis("bottom")
        curve = plot.plot(pen=pg.mkPen("#4aa3ff", width=variant["width"]))
        curve.setClipToView(True)
        curve.setDownsampling(auto=True, method="peak")
        curve.setData(x, y)
        plot.grab()
        samples = []
        view = plot.getViewBox()
        for index in range(repeats):
            low = 100.0 + index
            view.setXRange(low, low + 2000.0, padding=0)  # a pan, like a drag step
            tick = time.perf_counter()
            plot.grab()
            samples.append(time.perf_counter() - tick)
        result[label + "_median_ms"] = round(sorted(samples)[len(samples) // 2] * 1000, 2)
        plot.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate")
    gen.add_argument("--size-mb", type=float, required=True)
    gen.add_argument("--format", choices=("asc", "trc"), default="asc")
    gen.add_argument("--ids", type=int, default=120)
    gen.add_argument("--out", type=Path, default=Path("build/perf"))
    st = sub.add_parser("stages")
    st.add_argument("capture", type=Path)
    st.add_argument("dbc", type=Path)
    ap = sub.add_parser("app")
    ap.add_argument("capture", type=Path)
    ap.add_argument("dbc", type=Path)
    ap.add_argument("--signals", type=int, default=4)
    ap.add_argument("--deadline-s", type=float, default=1800.0)
    ap.add_argument("--sample", action="store_true",
                    help="sample the GUI thread's stack during every step and report hotspots")
    ap.add_argument("--open-only", action="store_true",
                    help="measure opening and trace scrolling, then skip graph navigation")
    pt = sub.add_parser("paint")
    pt.add_argument("--points", type=int, default=4000)
    pt.add_argument("--repeats", type=int, default=30)
    md = sub.add_parser("metadata", help="isolate synchronous navigation on a SQLite history")
    md.add_argument("--history", type=Path, default=Path("build/perf/navigation.sqlite3"))
    md.add_argument("--samples", type=int, default=260416)
    md.add_argument("--signals", type=int, default=4)
    md.add_argument("--repeats", type=int, default=30)
    arguments = parser.parse_args(argv)
    if arguments.command == "paint":
        output = paint(arguments.points, arguments.repeats)
    elif arguments.command == "metadata":
        output = metadata_navigation(
            arguments.history, arguments.samples, arguments.signals, arguments.repeats
        )
    elif arguments.command == "generate":
        output = generate(arguments.size_mb, arguments.format, arguments.ids, arguments.out)
    elif arguments.command == "stages":
        output = stages(arguments.capture, arguments.dbc)
    else:
        output = app(arguments.capture, arguments.dbc, arguments.signals,
                     arguments.deadline_s, arguments.sample, arguments.open_only)
    print(json.dumps(output, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
