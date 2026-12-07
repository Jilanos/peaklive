"""Raw indexing must preserve parser output and isolate on-demand decoding by ID."""

import pytest

from peaklive.analysis import DbcCatalog, HistoricalSignalStore, iter_trace
from peaklive.analysis.benchmark import synthetic_dbc
from peaklive.analysis.frame_index import FrameIndexBuilder, frame_index_path, indexed_frames
from peaklive.domain import CanFrame
from peaklive.services.replay_worker import ReplayWorker
from peaklive.services.signal_decode_worker import SourceSignalDecodeWorker, decode_series


def _index(path, source, frames):
    builder = FrameIndexBuilder(path, source)
    try:
        for frame in frames:
            builder.append(frame)
        builder.finish()
    finally:
        builder.close()


@pytest.mark.parametrize(
    "suffix,text",
    [
        (
            ".asc",
            "base dec\n0.1 2 768 Rx d 2 10 255\n0.2 1 768x Tx r 8\n"
            "0.05 2 769 Rx d 1 42\n0.3 2 ErrorFrame\n",
        ),
        (
            ".trc",
            "; PCAN trace\n1) 100 Rx 300 2 0A FF\n2) 200 Tx 300x r 8\n"
            "3) 50 Rx 301 1 2A\n4) 300 Warning bus event\n",
        ),
    ],
)
def test_index_roundtrip_preserves_format_channels_flags_and_source_order(tmp_path, suffix, text):
    source = tmp_path / ("source" + suffix)
    source.write_text(text)
    expected = [frame for frame in iter_trace(source) if isinstance(frame, CanFrame)]
    path = tmp_path / "frames.sqlite3"
    _index(path, source, expected)
    keys = {frame.identifier_key for frame in expected}
    assert list(indexed_frames(path, source, keys)) == expected
    assert list(indexed_frames(path, source, {(768, True)})) == [expected[1]]
    assert not list(indexed_frames(path, source, {(999, False)}))


def test_multiple_blocks_remain_ordered_and_changed_sources_are_rejected(tmp_path):
    source = tmp_path / "source.asc"
    source.write_text("base hex\n")
    frames = [
        CanFrame(float(i % 7), i % 2, bytes([i % 256]), declared_dlc=1) for i in range(20_000)
    ]
    path = tmp_path / "frames.sqlite3"
    _index(path, source, frames)
    assert list(indexed_frames(path, source, {(0, False), (1, False)})) == frames
    source.write_text("base dec\n")
    with pytest.raises(RuntimeError, match="obsolete"):
        list(indexed_frames(path, source, {(0, False)}))


def test_incomplete_or_changed_build_is_not_published(tmp_path):
    source = tmp_path / "source.asc"
    source.write_text("base hex\n")
    path = tmp_path / "frames.sqlite3"
    builder = FrameIndexBuilder(path, source)
    builder.append(CanFrame(0.0, 0x300, b"\x00"))
    source.write_text("base dec\n")
    with pytest.raises(RuntimeError, match="changed"):
        builder.finish()
    builder.close()
    assert not path.exists()
    assert not builder.partial.exists()


def test_cancelled_replay_discards_partial_index(tmp_path, qtbot):
    source = tmp_path / "source.asc"
    source.write_text("0.0 1 300 Rx d 1 00\n" * 1000)
    path = tmp_path / "frames.sqlite3"
    worker = ReplayWorker(source, index_path=path)
    worker.request_stop()
    worker.run()
    assert not worker.succeeded
    assert not path.exists()
    assert not path.with_suffix(".partial").exists()


def test_backfill_decodes_only_the_requested_id_without_parsing_source(tmp_path, monkeypatch):
    source = tmp_path / "source.asc"
    source.write_text("base hex\n")
    dbc = tmp_path / "test.dbc"
    dbc.write_text(synthetic_dbc(2))
    catalog = DbcCatalog()
    catalog.load(dbc)
    frames = [
        CanFrame(i * 0.01, 0x300 + i % 2, (i % 256).to_bytes(8, "little"), declared_dlc=8)
        for i in range(1000)
    ]
    history_path = tmp_path / "history.sqlite3"
    _index(frame_index_path(history_path), source, frames)
    name = "Synth1.Level1"
    expected = decode_series(catalog, tuple(frames), name)
    decoded_ids = []
    original_decode = DbcCatalog.decode

    def decode(self, frame):
        decoded_ids.append(frame.arbitration_id)
        return original_decode(self, frame)

    def no_parse(*args):
        pytest.fail("indexed backfill reparsed the source")

    monkeypatch.setattr(DbcCatalog, "decode", decode)
    monkeypatch.setattr("peaklive.services.signal_decode_worker.iter_trace", no_parse)
    worker = SourceSignalDecodeWorker(catalog, source, history_path, name, 1)
    completed = []
    worker.completed.connect(completed.append)
    worker.run()
    assert completed[0].samples == expected
    assert completed[0].source_count == 500
    assert decoded_ids == [0x301] * 500
    with HistoricalSignalStore(history_path) as history:
        assert history.exact(name, 0, 10, limit=1000) == expected


def test_owned_history_cleans_up_its_index():
    history = HistoricalSignalStore()
    index = frame_index_path(history.path)
    index.touch()
    history.close()
    assert not index.exists()


def test_backfill_uses_current_dbc_and_cleans_cancelled_or_stale_results(tmp_path):
    source = tmp_path / "source.asc"
    source.write_text("base hex\n")
    dbc = tmp_path / "test.dbc"
    dbc.write_text(synthetic_dbc(2))
    catalog = DbcCatalog()
    catalog.load(dbc)
    frames = [CanFrame(float(i), 0x301, b"\x02" * 8, declared_dlc=8) for i in range(10)]
    history_path = tmp_path / "history.sqlite3"
    index = frame_index_path(history_path)
    _index(index, source, frames)
    original_index = index.read_bytes()
    previous = decode_series(catalog, tuple(frames), "Synth1.Level1")
    dbc.write_text(dbc.read_text().replace("(0.1,0)", "(0.2,0)"))
    catalog = DbcCatalog()
    catalog.load(dbc)
    name = "Synth1.Level1"
    expected = decode_series(catalog, tuple(frames), name)
    assert expected != previous
    worker = SourceSignalDecodeWorker(catalog, source, history_path, name, 1)
    completed = []
    worker.completed.connect(completed.append)
    worker.run()
    assert completed[0].samples == expected
    assert index.read_bytes() == original_index

    cancelled = SourceSignalDecodeWorker(catalog, source, history_path, name, 2)
    cancelled.request_cancel()
    cancelled.run()
    with HistoricalSignalStore(history_path) as history:
        assert history.signal_bounds(name) is None

    source.write_text("base dec\n")
    stale = SourceSignalDecodeWorker(catalog, source, history_path, name, 3)
    errors = []
    stale.failed.connect(lambda message, generation: errors.append(message))
    stale.run()
    assert errors and "obsolete" in errors[0]
    with HistoricalSignalStore(history_path) as history:
        assert history.signal_bounds(name) is None
