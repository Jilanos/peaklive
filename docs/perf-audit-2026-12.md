# Performance audit: trace opening and graph navigation (2026-12)

## Scope

This audit covers two scenarios on application revision `a73cdb4`:

1. Opening an ASCII capture (`.asc`, text `.trc`) until the graphs are usable.
2. Navigating the graphs: zoom in, zoom out, pan, fit, and adding or removing a
   signal after the capture is loaded.

The original audit only measures. Applied fixes are recorded below. Acquisition and
PCAN hardware are out of scope. The earlier audits
(`docs/trace-performance-audit.md`, `docs/audit-2026-09-13-trace-loading.md`)
used captures of up to 200k frames. This audit goes up to 7.8 M frames
(500 MB), the scale the operator workload estimate calls for.

## Method

### Machine

- Intel Core i7-12700H (20 logical CPUs), 7.6 GB RAM visible to WSL2.
- Linux 6.18 (WSL2), local ext4 disk.
- Python 3.13.15, PySide6 6.11.2, pyqtgraph 0.14.0, cantools 43.0.0.
- Qt `offscreen` platform. The main window was shown at 1600x900.

This is not a Windows measurement. Qt's raster paint engine is shared, but
font rendering and the event dispatcher differ, so treat absolute paint times
as indicative. See the open questions.

### Workload

`scripts/bench_trace_navigation.py generate` writes deterministic captures:

- 120 CAN identifiers, round-robin, 8-byte payloads.
- 1,858 frames/s, the operator density recorded in `peaklive.analysis.benchmark`.
- A DBC with 120 messages × 4 signals = **480 signals**.
- Waveforms per message: sine, ramp, square and pseudo-noise. These give the
  overview and summary pyramid realistic extrema.

| Capture | Bytes | Frames | Capture duration |
| --- | ---: | ---: | ---: |
| 10 MB ASC | 10,000,028 | 156,248 | 84 s |
| 10 MB TRC | 10,000,014 | 158,725 | 85 s |
| 100 MB ASC | 100,000,028 | 1,562,498 | 841 s |
| 100 MB TRC | 100,000,050 | 1,587,297 | 854 s |
| 500 MB ASC | 500,000,028 | 7,812,498 | 4,205 s (70 min) |

Generated files live under `build/perf/`, which is gitignored.

### What is measured

- **`stages`**: pure pipeline, no Qt. One pass of `iter_trace`, then one pass
  of `iter_trace` plus `DbcCatalog.decode`. Reports wall time and peak RSS.
- **`app`**: the real `MainWindow` in a fresh process. The bench loads the DBC,
  selects 4 or 16 signals from different messages, calls `_open_trace`, then
  pumps the event loop. It records:
  - the time until parsing finishes (`parsed`) and until
    `_historical_view_ready` (`ready`);
  - the slowest single event-loop pass (`slowest tick`), a proxy for UI freeze;
  - peak RSS (`ru_maxrss`) and the size of the SQLite history file.

  It then drives this navigation sequence through the same entry points the
  toolbar and mouse use (`zoom()`, `ViewBox.translateBy`, `fit()`,
  `_signal_shown_changed`):

  `fit`, `zoom ×2`, `zoom ×2`, `zoom ×10`, `pan ±25 %`, `zoom out ×10`,
  `zoom out ×4`, `pan 10 %`, `fit`, then add a never-decoded signal, remove it,
  and add it again.

  Each step records the following:

  | Field | Meaning |
  | --- | --- |
  | `sync` | Time the triggering call takes on the GUI thread |
  | `settle` | Time until the debounce timer, viewport reader, backfill worker and measurement timer are all idle |
  | `slowest tick` | Longest single event-loop pass during the step |
  | `paint` | `GraphStackPanel.grab()`, a forced full repaint of every lane |
  | Counters | Calls to `refresh_data` and background viewport reads started |

- **GUI-thread sampler**: with `--sample`, a thread samples the main thread's
  Python stack every 2–5 ms. In Python 3.12+, `cProfile` sees every thread
  through `sys.monitoring`, so it cannot show what blocked Qt. The sampler can.
  `python_busy_pct` is the share of samples in which the GUI thread was
  executing app or library Python. The remainder is Qt C++ work, idle waits,
  or waiting for the GIL.
- **`paint`**: one lane built like `GraphStackPanel.sync` builds it
  (1600×220 px), with 30 pan repaints. Each variant changes one factor.

Reproduce with:

```sh
uv run python scripts/bench_trace_navigation.py generate --size-mb 100 --format asc
uv run python scripts/bench_trace_navigation.py stages build/perf/trace-100mb-120ids.asc build/perf/trace-120ids.dbc
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app \
    build/perf/trace-100mb-120ids.asc build/perf/trace-120ids.dbc --signals 4 --sample
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py paint --points 4000
```

### Limits of the evidence

- Every case ran once, with no repetitions. A 10 MB/4-signal case repeated
  four times on this machine opened in 8.4 s, 8.9 s, 12.0 s and 17.8 s; the
  slow runs coincided with other load (load average about 3). Read the
  numbers below as orders of magnitude, not as statistics. The 10 MB TRC case
  ran while the large captures were being generated, and with an earlier
  version of the bench (no refresh counters).
- `settle` is time to idle, not time to correct data. In several steps, at
  every size, the curves still showed the previous viewport at `settle` and
  only changed during the 2 s check that follows (`points_after_2s` in the
  JSON). The true time to correct data is therefore at least `settle`, and at
  most `settle` + 2 s.
- The GIL-starvation and SQLite-lock explanations below are inferences from
  the sampler (GUI thread idle in C while a Python worker runs). They have not
  been isolated by an experiment that removes the suspected cause.

## Call chains

### Scenario 1: open

```
MainWindow._open_trace
  -> ReplayWorker.run (QThread)                    services/replay_worker.py:127
       iter_trace -> _parse_asc_line/_parse_trc_line -> _frame   analysis/replay.py:38,76,101,123
       batches of BATCH_SIZE=256, at most MAX_PENDING_BATCHES=4 un-acked   replay_worker.py:19,33
  -> records_received (queued) -> replay_admission._drain_replay_batch     ui/replay_admission.py:51
       -> _ingest_replay_records -> WorkspaceIngest._ingest_frames (GUI thread)  ui/ingest_controller.py:156
            per frame: _decode -> DbcCatalog.decode (cantools)   ingest_controller.py:354, analysis/dbc.py:355
                       TraceBuffer.add_frame, SessionFacts.record_frame, SeriesStore.append
            FrameCache.extend (per-frame Python loop)                analysis/frames.py:63
            HistoryWriter.submit -> HistoricalSignalStore.append_many (QThread, SQLite)
       -> _flush_presentation -> TraceView.append_records -> _write_row  ui/panels/trace_view.py:216,252
       -> graph refresh coalesced on a 50 ms timer
  -> replay_completed -> history drained -> _set_historical_view_ready(True) -> _sync_graphs
```

### Scenario 2: navigation

```
zoom()/pan/wheel -> ViewBox.setXRange -> sigXRangeChanged
  -> GraphNavigation._x_range_changed (GUI)                    ui/panels/graph_navigation.py:285
       -> _clamp_manual_range -> global_extent -> history.bounds()   graph_navigation.py:308,86
       -> view_changed -> request_view_refresh (75 ms single-shot)    graph_stack.py:182
  -> GraphStackPanel.refresh_data (GUI)                        ui/panels/graph_stack.py:194
       viewport() -> history.bounds(); global_extent() -> history.bounds(); history.data_revision()
       LRU result cache hit -> _historical_refresh_completed, else
       HistoryViewportWorker (QThread, read-only SQLite)       services/history_worker.py:31
         historical_points: visible/extent <= 8 % -> exact(limit 20k) else overview(4000 pts)
  -> _historical_refresh_completed: per-lane list comprehensions + curve.setData   graph_stack.py:250
  -> _mark_measurements_dirty -> 250 ms timer -> refresh_measurements
       -> history.exact(signal, cursor_a, cursor_b, 20k) per lane, on the GUI thread  graph_stack.py:356

add/remove signal -> _signal_shown_changed                      ui/catalog_controller.py:316
  -> _sync_graphs -> GraphStackPanel.sync: destroys and recreates every PlotWidget   graph_stack.py:102
  -> add: _request_signal_backfill                              ui/signal_backfill_controller.py:24
       signal already in history -> exact() on GUI, else
       SourceSignalDecodeWorker: re-parses and re-decodes the whole source file    services/signal_decode_worker.py:181
         and appends that signal to SQLite; on completion -> _sync_graphs again
```

### What is already sound (ruled out)

- **Level of detail exists.** Viewport reads are bounded: at most 4,000
  overview points or 20,000 exact points per lane, served from a 7-level
  summary pyramid. Curves use `clipToView` and peak downsampling. Zooming
  never reloads the full capture. Plotted points per lane stayed between 100
  and 7,000 at every size.
- **Parsing is streaming.** `stages` peak RSS is 76 MB at 10, 100 and 500 MB.
  App peak RSS is bounded: 300 MB at 10 MB, 317 MB at 100 MB and 304 MB at
  500 MB, with 4 signals.
- **Results are cached.** A repeated `fit` started no new viewport read.
- **Parsing is not the bottleneck.** Parsing costs 7 µs per frame (about
  9 MB/s); DBC decoding adds 9.4 µs per frame.

## Results

### Scenario 1: open

| Capture | Parse only s | Parse + decode s | App parsed s | App ready s | Slowest tick ms | Peak RSS MB | History DB MB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 MB ASC, 4 sig | 1.13 | 2.56 | 8.35 | 8.65 | 476 | 300 | 6.9 |
| 10 MB TRC, 4 sig | 1.11 | 2.58 | 12.60 | 12.90 | 579 | 299 | 7.0 |
| 10 MB ASC, 16 sig | | | 12.60 | 13.20 | 2,815 | 431 | 27.1 |
| 100 MB ASC, 4 sig | 11.42 | 26.17 | 77.66 | 78.31 | 646 | 317 | 68.3 |
| 100 MB TRC, 4 sig | 10.33 | 25.32 | 79.28 | 79.99 | 716 | 317 | 69.4 |
| 100 MB ASC, 16 sig | | | 110.34 | 111.18 | 2,785 | 455 | 272.1 |
| 500 MB ASC, 4 sig | 55.81 | 129.28 | 421.53 | 422.46 | 926 | 304 | 342.6 |

- The app opens captures about **3× slower than the pure parse + decode
  floor**: 78 s against 26 s at 100 MB, 422 s against 129 s at 500 MB. Cost
  is linear in frames, about 54 µs per frame end to end.
- During the 500 MB open, the GUI thread was executing Python in 48 % of
  samples (about 200 s).
- Leaf hotspots on the GUI thread during the 500 MB open:

  | Function | Time |
  | --- | ---: |
  | `TraceView._write_row` | 30.7 s |
  | `TraceView.append_records` | 19.8 s |
  | `DbcCatalog.decode` | 11.2 s |
  | `TraceView._scroll_to_tail` | 8.9 s |
  | `FrameCache.extend` | 8.2 s |
  | `TraceBuffer.add_frame` | 6.6 s |
  | `ReplayWorker.batch_rendered` | 4.0 s |
  | `DecodedSignal.display_name` | 3.6 s |

  Inclusive, `_flush_presentation` took 63 s, of which `_write_row` took 34 s.
  `_ingest_frames` took 56 s, of which `_decode` took 22.7 s.
- With 16 selected signals, the history store is 4× larger and single
  event-loop passes reach **2.8 s**. The writer thread competes for the GIL
  with the GUI thread.

### Scenario 2: navigation (zoom, pan, fit)

Values are medians over the nine navigation steps after `fit`. Paint is a full
`grab()` of all lanes.

| Case | GUI `bounds` / `data_revision` ms | Sync ms | Settle ms | Slowest tick ms | Paint ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 10 MB ASC, 4 sig | 0.32 / 0.19 | 3.0 | 196 | 140 | 61 |
| 10 MB TRC, 4 sig | 0.29 / 0.19 | 2.3 | 479 | 147 | 67 |
| 10 MB ASC, 16 sig | 1.65 / 1.13 | 9.4 | 329 | 209 | 83 |
| 100 MB ASC, 4 sig | 4.16 / 3.01 | 10.4 | 199 | 166 | 71 |
| 100 MB TRC, 4 sig | 5.06 / 3.29 | 7.9 | 182 | 158 | 69 |
| 100 MB ASC, 16 sig | 19.38 / 14.71 | 32.5 | 419 | 254 | 84 |
| 500 MB ASC, 4 sig | 27.34 / 19.22 | 31.8 | 243 | 218 | 70 |

- Every navigation step costs **140–250 ms of event-loop time** in its slowest
  pass. That pass is the repaint of every lane.
- **The GUI-thread SQL cost grows with history size.** `bounds()`
  (`MIN/MAX(timestamp)` over all samples) and `data_revision()` (`COUNT(*)`)
  are full scans: 27 ms and 19 ms at 500 MB. A single pan step calls
  `bounds()` three times (clamp, `viewport`, `global_extent`) and
  `data_revision()` once. That is 30–45 ms of synchronous GUI work per range
  change. `_clamp_manual_range` runs on every `sigXRangeChanged`, so a mouse
  drag pays it on every mouse move.

Per-lane paint micro-benchmark (`paint`, 1600×220 px, median of 30 pans):

| Variant | 1,356 pts ms | 4,000 pts ms | 20,000 pts ms |
| --- | ---: | ---: | ---: |
| As shipped: pen width 2, axes, grid alpha 0.25 | 28.2 | 29.5 | 35.0 |
| Pen width 1, axes, grid | 28.2 | 28.0 | 29.0 |
| Pen width 2, axes, **no grid** | | 3.7 | |
| Pen width 2, no axes | 1.3 | 2.2 | 6.9 |
| Pen width 1, no axes | 0.7 | 0.7 | 1.3 |

The semi-transparent grid accounts for about 26 ms of a 29.5 ms lane repaint
(**88 %**). The curve itself costs 1–7 ms. Pen width matters only at
20,000 points.

### Scenario 2: adding and removing a signal

Each cell gives sync ms / total ms / slowest tick ms. "Remove: points" is the
number of plotted points on all lanes when the step settles.

| Case | Add a never-decoded signal | Remove it | Remove: points | Re-add (already in history) | `refresh_data` calls, add/remove |
| --- | --- | --- | ---: | --- | --- |
| 10 MB ASC, 4 sig | 77 / 5,100 / 4,022 | 62 / 591 / 398 | 0 | 154 / 994 / 582 | 4 / 2 |
| 10 MB TRC, 4 sig | 64 / 6,213 / 4,311 | 76 / 876 / 590 | 0 | 226 / 1,506 / 866 | n/a |
| 10 MB ASC, 16 sig | 225 / 10,421 / 9,844 | 198 / 3,215 / 2,658 | 0 | 685 / 4,592 / 3,109 | 3 / 2 |
| 100 MB ASC, 4 sig | 92 / 34,031 / 18,909 | 71 / 593 / 415 | 0 | 228 / 1,197 / 728 | 4 / 2 |
| 100 MB TRC, 4 sig | 82 / 33,020 / 19,096 | 73 / 612 / 392 | 0 | 256 / 1,208 / 714 | 4 / 2 |
| 100 MB ASC, 16 sig | 281 / 41,005 / 14,140 | 242 / 3,266 / 2,662 | 0 | 658 / 3,931 / 2,506 | 4 / 2 |
| 500 MB ASC, 4 sig | 136 / 171,855 / 12,873 | 197 / 765 / 484 | 0 | 276 / 1,188 / 792 | 4 / 2 |

- **Adding a signal re-reads the whole capture.** It takes 34 s at 100 MB and
  172 s at 500 MB. During that time the UI freezes for single passes of
  **13–19 s**.
- **Removing a signal blanks every lane.** All lanes show 0 points when the
  step settles. The data returns only after the background re-read, between
  0.6 and 3.3 s later.
- **Adding a signal triggers 3–4 `refresh_data` calls.** Each call cancels
  the previous viewport read and starts a new one.

## Hotspots

| # | Hotspot | Evidence | Location |
| --- | --- | --- | --- |
| H1 | Adding a signal re-parses and re-decodes the entire source in a Python `QThread`. The time is proportional to file size, not to the signal's frame count (1/120 of frames here). While this pure-Python loop runs, the GUI thread is starved: 13–19 s single passes, with the GUI thread executing Python in only 10 % of samples during the 500 MB add (inference: GIL starvation). The GUI thread also runs `refresh_measurements` → `history.exact`, which took 1.8 s (100 MB) and 2.9 s (500 MB) in the sampler while the worker held write transactions (inference: SQLite rollback-journal lock wait). | Signal-edit table; sampler output `add_signal_new` | `services/signal_decode_worker.py:181-220`, `ui/signal_backfill_controller.py:61`, `analysis/history.py:73` (no WAL), `ui/panels/graph_stack.py:356` |
| H2 | The trace table materializes a `QTableWidgetItem` for every visible column of every frame. `append_records` writes all matched records and then trims back to the 5,000-row capacity, so most items are created only to be deleted. Each flush also calls `_scroll_to_tail`. | 500 MB open: `_write_row` 30.7 s leaf (34 s inclusive), `append_records` 19.8 s, `_scroll_to_tail` 8.9 s | `ui/panels/trace_view.py:216-249,252-258,302` |
| H3 | Decode, trace projection, session facts and the frame cache all run per frame in Python on the GUI thread. The replay worker sends 256-frame batches with at most 4 un-acknowledged, so the parser waits on the GUI thread, and the GUI thread waits on the parser and the GIL. | Open is 3.2× the parse + decode floor; GUI thread executes Python in only 36–48 % of samples; `_decode` 22.7 s, `FrameCache.extend` 8.2 s, `add_frame` 6.6 s, `display_name` 3.6 s at 500 MB | `ui/ingest_controller.py:156-205`, `services/replay_worker.py:19,33`, `analysis/frames.py:63`, `analysis/dbc.py:355-387` |
| H4 | A lane repaint is dominated by the alpha-blended grid drawn by `AxisItem`, not by the curve. Every range change repaints every lane. | `paint` bench: 29.5 ms with grid, 3.7 ms without; slowest navigation tick 140–250 ms | `ui/panels/graph_stack.py:130` |
| H5 | Synchronous full-scan SQL on the GUI thread on every range change: `bounds()` three times and `data_revision()` once. The cost grows linearly with history size and selected-signal count. | 27 ms + 19 ms per call at 500 MB/4 signals, 19 ms + 15 ms at 100 MB/16 signals; navigation sync 30–45 ms at those sizes | `analysis/history.py:336,352`, `ui/panels/graph_navigation.py:86,308`, `ui/panels/graph_history.py:9`, `ui/panels/graph_stack.py:203` |
| H6 | `sync()` destroys and recreates every `PlotWidget` on every add or remove. It drops all curve data and re-reads every lane from SQLite. | Remove leaves 0 points at settle; 60–240 ms sync; up to 3.3 s total with 16 lanes | `ui/panels/graph_stack.py:102-178` |
| H7 | Measurements re-query `exact()` per lane on the GUI thread after every viewport refresh. The cursors are seeded at the full extent, so the query covers the whole capture: up to 20,001 rows per lane, which are discarded when over the limit. | Sampler: `refresh_measurements` 1.8–2.9 s during adds | `ui/panels/graph_stack.py:302-311,356-368` |
| H8 | Redundant viewport refreshes: 3–4 per add and 2 per remove. Each one cancels the previous read. | Counters | `ui/catalog_controller.py:341`, `ui/signal_backfill_controller.py:113`, `ui/panels/graph_stack.py:178` |

## Prioritized fixes

Each gain is estimated from the measurements above. None has been prototyped.

| Priority | Fix | Addresses | Expected gain | Effort | Risk |
| --- | --- | --- | --- | --- | --- |
| 1 | **Make the grid cheap.** Use an opaque, pre-blended grid colour instead of `alpha=0.25`, or draw the grid once per lane on a cached layer. Measure on Windows first. | H4 | About 26 ms less per lane repaint. The slowest navigation pass would drop from 140–250 ms to roughly 40–110 ms with 4 lanes. | S | Low: visual only; check the theme contrast. |
| 2 | **Stop full-scan SQL on the GUI thread.** Keep `bounds()` and the data revision in memory: the writer already knows every appended timestamp and count. Clamp against that cached extent. | H5 | Navigation sync from 30–45 ms to under 2 ms at 500 MB, independent of history size. This also removes per-mouse-move cost while dragging. | S | Low: invalidate on append, reset and drop. |
| 3 | **Make adding a signal proportional to its message.** During the first load, keep a compact per-identifier index of the source: timestamps and raw payloads in arrays or a SQLite blob table, about 16 B/frame, or about 125 MB on disk for 500 MB. Add-signal then decodes only that identifier's frames, ideally with vectorised bit extraction. As an interim step, run reconstruction in a subprocess so it cannot starve the GUI of the GIL. | H1 | Add-signal at 500 MB from 172 s to an estimated few seconds (1/120 of the frames, no text parsing). The subprocess alone should remove the 13–19 s freezes without making the add faster. | M (index) / S (subprocess) | Medium: the index adds disk usage and must honour cancel, source change and DBC change. |
| 4 | **Virtualize the trace table.** Replace `QTableWidget` row writes with a `QAbstractTableModel` over `TraceBuffer`, or at least write only the last `capacity` rows of a flush and scroll once per settle. | H2 | Removes most of the 34 s of `_write_row`, 8.9 s of `_scroll_to_tail` and part of the 19.8 s in `append_records` from a 500 MB open, about 15 % of the 422 s wall time if overlap with the parser holds. | M | Medium: selection, filters, context menu and inspector all rely on table items today. |
| 5 | **Move decode and projection off the GUI thread, with larger batches.** Decode in the replay worker, or in a process pool keyed by identifier, and hand the GUI pre-built records in batches of thousands, not 256. Replace the per-frame `FrameCache.extend` loop with `deque.extend`. Cache `display_name` and `_message_is_extended` per message. | H3 | Open time approaching the 26 s (100 MB) / 129 s (500 MB) single-thread floor, against 78 s / 422 s today, and below it with parallel decode. To be confirmed by prototype; the GIL limits threads. | L | Medium to high: frame/event ordering and back-pressure invariants (req_033/req_034) must hold. |
| 6 | **Update lanes incrementally on add and remove.** Add or remove only the affected lane and keep the others' curve data. Coalesce the 3–4 refreshes into one. | H6, H8 | Remove from 0.6–3.3 s (blank) to about one lane build (about 50 ms), with no blank graph; add saves 2–3 redundant reads. | M | Low to medium: the anchor/X-link and the bottom-axis owner change when the first or last lane is removed. |
| 7 | **Bound the measurement query.** Compute cursor statistics in the viewport worker, or from the summary pyramid when the cursor span exceeds the exact limit, never on the GUI thread. Enable SQLite WAL so readers never wait on the writer. | H7, H1 lock waits | Removes the 1.8–2.9 s GUI stalls seen during adds and the per-refresh exact scan. | S to M | Low: WAL adds `-wal`/`-shm` side files; the cleanup path must remove them. |

## Open questions

1. **Windows grid cost.** Does the grid cost (H4) reproduce on the Windows
   reference machine with native fonts and the `windows` platform plugin? The
   fix is cheap either way, but its gain is measured here only on Linux
   offscreen.
2. **Interactive drag pan.** A real mouse drag emits many `sigXRangeChanged`
   per second; this bench drove discrete steps. A drag-pan measurement needs a
   GUI that can be driven interactively (Windows, or `QTest` mouse events),
   which this audit did not do.
3. **Disk budget for a per-identifier index.** Is about 16 B/frame on disk
   (about 125 MB for a 500 MB ASC) acceptable for fix 3, given that the history
   store is already 343 MB for 4 signals?
4. **Trace table scope.** Should the trace view keep projecting every frame
   during replay, or only the tail once ingestion settles? This product
   decision bounds the gain of fix 4.
5. **Variance.** The 10 MB opens varied from 8.4 to 17.8 s with machine load.
   A quiet reference machine and three repetitions per case would make these
   numbers a regression baseline.


## Fixes applied

### 2026-12-07: opaque grid (H4, priority 1)

`GraphAxis` retains the standard tick positions, labels and density-dependent
alpha calculation. It blends each grid pen with `theme.PLOT_BACKGROUND` and
paints the resulting opaque strokes behind curves and cursors. Curve width,
downsampling and navigation behaviour are unchanged. Grid intersections can
differ slightly because two translucent strokes previously accumulated alpha.

The `paint` bench now includes the production axis and uses the application
background for both variants. Linux Qt offscreen, 1600 x 220 px, 4,000 points,
30 pan repaints per process, three fresh processes:

| Full repaint per graph | Run 1 ms | Run 2 ms | Run 3 ms | Median ms |
| --- | ---: | ---: | ---: | ---: |
| Original translucent grid | 28.97 | 29.12 | 29.80 | 29.12 |
| Opaque blended grid | 4.19 | 4.54 | 4.52 | 4.52 |

Median reduction: 24.60 ms per graph (84.5%). Reproduce three times:

```sh
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py paint --points 4000 --repeats 30
```

Validation: full Linux suite 851 passed, 1 skipped; 57 focused tests passed
including the new axis and metadata tests. Ruff passed. Before/after renders
were inspected. The axis test checks unchanged tick geometry and labels,
opaque blended colours and placement behind the ViewBox. Windows paint and
interactive mouse behaviour remain unverified.


### 2026-12-07: in-memory history extent and revision (H5, priority 2)

History connections for the same resolved session path share an immutable
metadata snapshot through a weak registry. `bounds()` and `data_revision()`
perform no SQL and acquire no writer lock. Appends extend the cached bounds
and count after a successful commit. The largest sample ID is read through
the primary key on the writer connection. Clear publishes empty metadata;
signal deletion rebuilds it on the deleting thread. Failed writes roll back
without publishing partial metadata. Existing files are scanned once when
first attached. This cache covers the current in-process store API writers.

The new `metadata` mode in the baseline bench isolates real
`GraphStackPanel.zoom` and `ViewBox.translateBy` calls without event-loop
painting or asynchronous viewport reads. It reuses 260,416 SQLite samples
across four signals, matching the decoded sample count of the audit workload
at 500 MB. The timestamps follow the same 120-identifier / 1,858-frame/s
density. Both sides used 30 operations per case in three fresh processes on
the same database. The baseline ran the equivalent loop before the cache
change. Values below are medians within each process, then across processes.

| GUI operation | Before runs ms | After runs ms | Before median ms | After median ms |
| --- | --- | --- | ---: | ---: |
| `bounds()` | 15.5420 / 15.6568 / 15.6816 | 0.0001 / 0.0001 / 0.0001 | 15.6568 | 0.0001 |
| `data_revision()` | 9.9792 / 10.2614 / 10.0997 | 0.0001 / 0.0001 / 0.0001 | 10.0997 | 0.0001 |
| Zoom step | 17.5338 / 16.6249 / 16.9658 | 0.5318 / 0.5031 / 0.5218 | 16.9658 | 0.5218 |
| Pan step | 16.5720 / 16.8923 / 17.4208 | 0.5745 / 0.5455 / 0.5421 | 16.8923 | 0.5455 |
| Three bounds + revision | 57.8272 / 59.0896 / 57.5550 | 0.0002 / 0.0002 / 0.0002 | 57.8272 | 0.0002 |

Both measured synchronous navigation steps are below the 2 ms target.
Sub-microsecond metadata timings indicate loop/timer overhead; they are not
precise latency estimates. Reproduce three times:

```sh
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py metadata --samples 260416 --signals 4 --repeats 30
```

Validation: full Linux suite 856 passed, 1 skipped; Ruff and diff checks passed.
Tests cover shared owner/writer/read-only connections, out-of-order appends,
clear, signal deletion, reopening, write rollback, and nonblocking metadata
reads during a pending writer operation. SQL tracing verifies that owner
metadata reads issue no queries. Windows and the complete 500 MB application
navigation sequence were not rerun. H1/H2/H3/H6/H7/H8 remain outside this fix.

### 2026-12-07: per-identifier raw frame index (H1, priority 3)

Replay now writes a session-local `.frames.sqlite3` sidecar next to the
history database during its existing first parse. Bounded blocks contain
source frame positions, timestamps, raw classic-CAN payloads, channel dictionary
entries, DLC and direction/remote flags. Each record occupies 28 bytes before
SQLite page and identifier-index overhead. Standard and extended identifiers
have distinct keys. Bus events are excluded. The builder buffers at most
8,192 frames and publishes the index atomically after reaching EOF and checking
the source signature. Cancellation or failure removes the partial index.
Closing the owning history store removes the sidecar.

Adding a signal resolves its identifier from the current DBC snapshot and reads
only that identifier's blocks through a SQLite index. The existing decoder and
history API still decode and store the signal values. Source positions preserve the
original order, including for legacy display names matching multiple IDs.
The raw index is independent of the DBC and remains usable after a DBC change.
Source path, size, modification time and file identity must still match;
changed or incomplete indexes fail reconstruction and partial signal history
is removed. Legacy callers without a sidecar retain streaming reconstruction.

The comparison uses baseline `bbb88f3`, the same deterministic ASC captures,
four initially selected signals and the complete `app` navigation/edit
sequence. Each size and revision runs in three fresh processes. Measurements
use Linux Qt offscreen. The machine was shared with other workloads; medians
reduce variation but do not establish an exclusive-machine latency bound.


| Capture | Metric | Before runs | After runs | Before median | After median |
| --- | --- | --- | --- | ---: | ---: |
| 100 MB | Open ready s | 73.38 / 72.16 / 77.96 | 71.85 / 71.05 / 71.19 | 73.38 | 71.19 |
| 100 MB | First paint s | 74.05 / 72.78 / 78.61 | 72.46 / 71.62 / 71.75 | 74.05 | 71.75 |
| 100 MB | Add total ms | 31441.7 / 32754.1 / 33018.5 | 1852.4 / 1957.2 / 1950.1 | 32754.1 | 1950.1 |
| 100 MB | Add slowest tick ms | 5565.7 / 13191.5 / 2802.1 | 394.1 / 554.2 / 442.6 | 5565.7 | 442.6 |
| 500 MB | Open ready s | 407.89 / 370.87 / 398.01 | 378.02 / 378.39 / 383.38 | 398.01 | 378.39 |
| 500 MB | First paint s | 408.31 / 371.5 / 398.76 | 378.77 / 378.77 / 383.83 | 398.76 | 378.77 |
| 500 MB | Add total ms | 155750.5 / 161357.3 / 161159.5 | 4516.2 / 4335.2 / 4440.3 | 161159.5 | 4440.3 |
| 500 MB | Add slowest tick ms | 11102.0 / 12526.1 / 10108.2 | 1139.1 / 1129.9 / 1370.3 | 11102.0 | 1139.1 |

100 MB: median ready time changed by -2.98%; first paint changed by -3.11%. The index occupied 47,321,088 bytes (47.32 MB) in all three runs.

500 MB: median ready time changed by -4.93%; first paint changed by -5.01%. The index occupied 236,331,008 bytes (236.33 MB) in all three runs.

Both median opening measures satisfy the +10% limit at both sizes.
The lower measured opening times do not establish an opening speedup under
shared machine load. Some baseline runs overlapped test-suite execution;
corrected runs followed the green suite. The sidecar adds about 47% of the
source size. This exceeds the audit's approximate 125 MB estimate at 500 MB;
the record also retains source order, channels and frame flags.

Every run accepted the same source frame count. The add step showed 8,455
points at 100 MB and 4,371 points at 500 MB after the additional two-second
check, on both revisions. As in the original bench, `total` measures time to
idle plus paint. All lanes still report zero points at the immediate add
settle, before the late refresh. H6/H8 remain, and synchronous measurements
and write contention (H7) can still freeze the UI. This fix reduces the
reconstruction work; it does not eliminate those remaining graph costs.

Reproduce each command three times per revision, after generating the two
captures with the existing `generate` command:

```sh
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app build/perf/trace-100mb-120ids.asc build/perf/trace-120ids.dbc
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app build/perf/trace-500mb-120ids.asc build/perf/trace-120ids.dbc
```

Validation: full Linux suite 864 passed, 1 skipped; eight new index tests
passed; Ruff and diff checks passed. Tests compare ASC/TRC parser output with
indexed frames, preserve source order across blocks and identifiers, verify
standard/extended IDs, remote/Tx flags, channels and DLC, reject changed
sources, discard cancelled builds and partial signal history, and reuse raw
frames with a changed DBC. A decoder spy verifies that only the requested
identifier reaches the decoder and that reconstruction never invokes the text
parser. Owned-history cleanup is covered. Windows and large-TRC performance
remain unverified. H2/H3/H6/H7/H8 remain outside this fix.

### 2026-12-07: bounded virtual trace table (H2, priority 4)

The trace now uses `QTableView` and `TraceTableModel`. The model retains at
most one capacity's worth of record references and formats cells on demand.
It creates no `QTableWidgetItem`. Each append removes the old head in one
model operation and inserts only the incoming rows that will survive the
capacity limit. A full refresh replaces record references without formatting
every cell.

The display policy is unchanged. During replay, each presentation flush still
projects at most the last 256 pending records. Settling restores the filtered
projection of the retained 5,000-record buffer. This fix does not decide between
all frames and a tail-only display during loading. That owner decision remains
pending. Filtering, column order/width/format, record selection, inspector
linkage, row copy, language changes and follow-tail use the model. The README
capture script masks sensitive columns through a paint delegate.

The comparison uses baseline `b40c028`, deterministic 100/500 MB ASC captures,
four selected signals, and the same 1600x900 combined workspace. Each size and
revision runs in three fresh processes, sequentially, with Linux Qt offscreen.
The baseline uses an isolated source snapshot. Other workloads were present on
the machine. These are observed medians, not a latency bound for an otherwise
idle machine.

The bench's new `--open-only` option records opening and trace scrolling before
skipping the graph navigation and signal-edit steps. After opening, the bench
pauses follow-tail, scrolls to the top, paints, then times `scrollToBottom()`
plus a forced table paint. Each process contributes one scroll measurement.

| Capture | Metric | Before runs | After runs | Before median | After median |
| --- | --- | --- | --- | ---: | ---: |
| 100 MB | Open ready s | 77.66 / 74.62 / 74.33 | 67.27 / 67.08 / 66.43 | 74.62 | 67.08 |
| 100 MB | First paint s | 78.31 / 75.24 / 74.88 | 67.9 / 67.7 / 66.83 | 75.24 | 67.7 |
| 100 MB | Scroll to bottom + paint ms | 2.022 / 3.0 / 2.015 | 2.827 / 3.542 / 2.954 | 2.022 | 2.954 |
| 500 MB | Open ready s | 395.9 / 419.96 / 387.1 | 349.81 / 363.0 / 359.23 | 395.9 | 359.23 |
| 500 MB | First paint s | 396.66 / 420.73 / 387.49 | 350.37 / 363.77 / 359.92 | 396.66 | 359.92 |
| 500 MB | Scroll to bottom + paint ms | 2.345 / 2.312 / 2.015 | 3.011 / 2.81 / 4.99 | 2.312 | 3.011 |

Median ready time decreased by 10.1% at 100 MB and 9.3% at 500 MB.
Median scroll plus paint increased by 0.93 ms and 0.70 ms respectively.
Cell formatting now happens during paint.

All twelve runs accepted every source frame and retained 5,000 displayed rows.
Every measured scroll reached the bottom. Scroll timings cover the table in
the combined workspace; they do not measure painting a full-height trace view.

Reproduce each command three times per revision:

```sh
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app build/perf/trace-100mb-120ids.asc build/perf/trace-120ids.dbc --signals 4 --open-only
QT_QPA_PLATFORM=offscreen uv run python scripts/bench_trace_navigation.py app build/perf/trace-500mb-120ids.asc build/perf/trace-120ids.dbc --signals 4 --open-only
```

Validation: full Linux suite 869 passed, 1 skipped; Ruff and diff checks
passed. The suite ran with `QT_QPA_PLATFORM=offscreen` and
`--basetemp build/perf/pytest-table`. The initial run had two acquisition-test
failures because the shared `/tmp` tmpfs had less than the recorder's 2 GiB
free-space threshold. Moving test fixtures to the worktree's ext4 filesystem
resolved those failures without changing guards or assertions.

Tests cover lazy formatting, bounded model notifications, selection through
rollover and expiry, configured row copy, and the sampled loading projection
followed by the authoritative retained window. Existing UI tests cover filters,
column formats/width/order, follow-tail, inspector linkage and language changes.
A 1200x650 demo trace panel matched all 780,000 pixels before and after. A
capture delegate check confirmed masked paint text with unchanged model
data. Windows and large-TRC performance remain unverified. H3/H6/H7/H8 remain
outside this fix.
