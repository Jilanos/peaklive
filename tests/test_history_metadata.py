import sqlite3
from threading import Event, Thread

import pytest

from peaklive.analysis.history import HistoricalSignalStore


def test_connections_share_committed_extent_and_revision_without_queries(tmp_path):
    with HistoricalSignalStore(tmp_path / "history.sqlite3") as owner:
        with HistoricalSignalStore(owner.path) as writer:
            with HistoricalSignalStore(owner.path, read_only=True) as reader:
                queries = []
                owner._connection.set_trace_callback(queries.append)
                assert owner.bounds() is None
                assert owner.data_revision() == (0, 0)
                writer.append_many([("a", 10, 1, None), ("b", 20, 2, None)])
                first = owner.data_revision()
                assert first == (2, 2)
                assert owner.bounds() == reader.bounds() == (10, 20)
                writer.append_many([("a", -5, 1, None), ("a", 15, 4, None)])
                assert owner.bounds() == (-5, 20)
                assert owner.data_revision() == (4, 4)
                writer.drop_signal("a")
                assert owner.bounds() == (20, 20)
                assert reader.data_revision() == (1, 2)
                writer.clear()
                assert owner.bounds() is None
                assert reader.data_revision() == (0, 0)
                writer.append_many([("b", 50, 3, None)])
                assert owner.bounds() == (50, 50)
                assert owner.data_revision() != first
                assert queries == []


def test_failed_write_does_not_publish_metadata_or_partial_data(tmp_path):
    with HistoricalSignalStore(tmp_path / "history.sqlite3") as store:
        store.append_many([("a", 10, 1, None)])
        revision = store.data_revision()
        store._connection.execute(
            "CREATE TRIGGER reject_sample BEFORE INSERT ON samples "
            "WHEN NEW.timestamp = 30 BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.append_many([("a", 20, 2, None), ("a", 30, 3, None)])
        assert store.bounds() == (10, 10)
        assert store.data_revision() == revision
        assert store.exact("a", 0, 100) == ((10, 1),)
        store.append_many([("a", 40, 4, None)])
        assert store.bounds() == (10, 40)
        assert store.data_revision()[0] == 2


def test_gui_metadata_reads_do_not_wait_for_pending_writer_transaction(tmp_path):
    with HistoricalSignalStore(tmp_path / "history.sqlite3") as owner:
        owner.append_many([("a", 1, 1, None)])
        pending, release = Event(), Event()

        def write():
            with HistoricalSignalStore(owner.path) as writer:
                def samples():
                    pending.set()
                    assert release.wait(5)
                    yield "a", 2, 2, None

                writer.append_many(samples())

        thread = Thread(target=write)
        thread.start()
        try:
            assert pending.wait(5)
            # The writer holds the metadata mutation lock during this read.
            assert owner.bounds() == (1, 1)
            assert owner.data_revision() == (1, 1)
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive()
        assert owner.bounds() == (1, 2)
        assert owner.data_revision() == (2, 2)


def test_reopening_existing_file_initializes_metadata(tmp_path):
    path = tmp_path / "history.sqlite3"
    with HistoricalSignalStore(path) as store:
        store.append_many([("a", 2, 1, None), ("a", 7, 2, None)])
    # Release the previous instance so the weak registry cannot serve it.
    del store
    with HistoricalSignalStore(path, read_only=True) as reopened:
        assert reopened.bounds() == (2, 7)
        assert reopened.data_revision() == (2, 2)
