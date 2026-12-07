"""The trace view: display-only filters, active chips, columns, and selection."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QModelIndex, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QMenu,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from peaklive.analysis import TraceBuffer, TraceRecord, filter_records, matches
from peaklive.analysis.trace import cell_text
from peaklive.domain import TraceColumn, TraceFilterSettings
from peaklive.i18n import translate
from peaklive.ui.debounce import INTERACTIVE_DEBOUNCE_MS, Debouncer
from peaklive.ui.panels.trace_filters import TraceFilterBar
from peaklive.ui.panels.trace_model import RECORD_INDEX_ROLE, TraceTableModel
from peaklive.ui.widgets import StateNote


class TraceViewPanel(QWidget):
    """A chronological, display-only trace projection over a bounded buffer.

    Filtering and column configuration change what is shown, never what was
    recorded: the ASC recorder and the retained buffer are untouched.
    """

    filters_changed = Signal()
    record_selected = Signal(int)
    columns_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.columns: list[TraceColumn] = []
        self._state: tuple[int, int, int, int] | None = None
        self.follow_tail = True
        self._selected_record: int | None = None
        self._buffer: TraceBuffer | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._filters_debouncer = Debouncer(
            INTERACTIVE_DEBOUNCE_MS, lambda: self._filters_changed(), self
        )
        self.filter_bar = TraceFilterBar()
        self.filter_bar.changed.connect(self._filters_debouncer.trigger)
        self.filter_bar.columns_requested.connect(self.columns_requested)
        layout.addWidget(self.filter_bar)

        self.follow_checkbox = QCheckBox(
            translate("trace.follow_tail"), objectName="followTailCheckbox"
        )
        self.follow_checkbox.setChecked(True)
        self.follow_checkbox.setToolTip(translate("trace.follow_tail"))
        self.follow_checkbox.setAccessibleName(translate("trace.follow_tail"))
        self.follow_checkbox.toggled.connect(self._follow_toggled)
        self.filter_bar.follow_slot_layout.addWidget(self.follow_checkbox)

        self.table = QTableView(objectName="traceTable")
        self.model = TraceTableModel(self.table)
        self.table.setModel(self.model)
        self.table.setAccessibleName(translate("trace.table"))
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.table.selectionModel().currentChanged.connect(self._selection_changed)
        self.table.verticalScrollBar().valueChanged.connect(self._scrolled)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        self.tail_note = StateNote(translate("trace.tail_paused"), key="trace.tail_paused")
        self.tail_note.setVisible(False)
        layout.addWidget(self.tail_note)
        self.note = StateNote(translate("trace.empty"), key="trace.empty")
        layout.addWidget(self.note)
        self.summary = QLabel("", objectName="traceSummary")
        layout.addWidget(self.summary)

    # ---- filters ------------------------------------------------------

    @property
    def settings(self) -> TraceFilterSettings:
        return self.filter_bar.settings

    def apply_settings(self, settings: TraceFilterSettings) -> None:
        self.filter_bar.apply_settings(settings)
        self.refresh()

    def clear_filters(self) -> None:
        self.filter_bar.clear_filters()

    def remove_filter(self, field_name: str) -> None:
        self.filter_bar.remove_filter(field_name)

    def _filters_changed(self) -> None:
        self.refresh()
        self.filters_changed.emit()

    # ---- filter widget accessors ---------------------------------------

    @property
    def id_filter(self):
        return self.filter_bar.id_filter

    @property
    def message_filter(self):
        return self.filter_bar.message_filter

    @property
    def signal_filter(self):
        return self.filter_bar.signal_filter

    @property
    def event_filter(self):
        return self.filter_bar.event_filter

    @property
    def time_start_filter(self):
        return self.filter_bar.time_start_filter

    @property
    def time_end_filter(self):
        return self.filter_bar.time_end_filter

    @property
    def direction_filter(self):
        return self.filter_bar.direction_filter

    @property
    def status_filter(self):
        return self.filter_bar.status_filter

    @property
    def show_frames(self):
        return self.filter_bar.show_frames

    @property
    def show_events(self):
        return self.filter_bar.show_events

    @property
    def more_filters_button(self):
        return self.filter_bar.more_filters_button

    @property
    def clear_filters_button(self):
        return self.filter_bar.clear_filters_button

    @property
    def columns_button(self):
        return self.filter_bar.columns_button

    @property
    def secondary(self):
        return self.filter_bar.secondary

    @property
    def chips(self):
        return self.filter_bar.chips

    # ---- columns ------------------------------------------------------

    def apply_columns(self, columns: list[TraceColumn]) -> None:
        self.columns = columns
        with QSignalBlocker(self.table.selectionModel()), QSignalBlocker(
            self.table.verticalScrollBar()
        ):
            self.model.set_columns(columns)
        for index, column in enumerate(self.model.columns):
            self.table.setColumnWidth(index, column.width)
        self.refresh()

    # ---- rendering ----------------------------------------------------

    def set_buffer(self, buffer: TraceBuffer) -> None:
        self._buffer = buffer

    def refresh(self) -> None:
        """Re-render the filtered projection from scratch.

        Used when the filters, the columns, or the buffer itself change. Live
        ingestion uses `append_records`, which touches only the new rows.
        """
        buffer = self._buffer
        if buffer is None:
            return
        selected = self._selected_record
        filtered = filter_records(buffer, self.settings)
        with QSignalBlocker(self.table.selectionModel()), QSignalBlocker(
            self.table.verticalScrollBar()
        ):
            self.model.replace(filtered.records, buffer.capacity)
        self._restore_selection(selected)
        self._refresh_state(filtered.total, len(filtered.records), filtered.hidden, buffer.capacity)
        self._scroll_to_tail()

    def append_records(self, records: Sequence[TraceRecord]) -> None:
        """Append the newly ingested records without re-rendering the table.

        Only rows that pass the active filters are appended, and the displayed
        window is trimmed from the front to the buffer capacity, so ingestion
        cost stays proportional to the batch rather than to the whole trace.
        """
        buffer = self._buffer
        if buffer is None:
            return
        matched = [record for record in records if matches(record, self.settings)]
        selected = self._selected_record
        with QSignalBlocker(self.table.selectionModel()), QSignalBlocker(
            self.table.verticalScrollBar()
        ):
            self.model.append(matched, buffer.capacity)
        if selected is not None and buffer.record(selected) is None:
            self._clear_selection()
        else:
            self._restore_selection(selected)
        filtered_total = len(buffer)
        shown = self.model.rowCount()
        self._refresh_state(
            filtered_total, shown, max(0, filtered_total - shown), buffer.capacity,
        )
        self._scroll_to_tail()

    def _context_menu(self, position) -> None:
        row = self.table.rowAt(position.y())
        if row < 0 or self.model.columnCount() == 0:
            return
        record_index = self.model.index(row, 0).data(RECORD_INDEX_ROLE)
        record = self._buffer.record(record_index) if self._buffer is not None else None
        if record is None:
            return
        menu = QMenu(self.table)
        copy_action = QAction("Copy row", menu)
        copy_action.triggered.connect(
            lambda: QApplication.clipboard().setText(
                chr(9).join(
                    self.model.index(row, column).data()
                    for column in range(self.model.columnCount())
                )
            )
        )
        menu.addAction(copy_action)
        if record.arbitration_id is not None:
            label = cell_text(record, "id", "hex")
            filter_action = QAction(f"Filter ID {label}", menu)
            filter_action.triggered.connect(lambda: self._filter_identifier(label))
            menu.addAction(filter_action)
        menu.exec_(self.table.viewport().mapToGlobal(position))

    def _filter_identifier(self, arbitration_id: str) -> None:
        self.filter_bar.id_filter.setText(arbitration_id)
        self._filters_debouncer.trigger()

    def set_follow_tail(self, enabled: bool) -> None:
        self.follow_tail = enabled
        self.follow_checkbox.blockSignals(True)
        self.follow_checkbox.setChecked(enabled)
        self.follow_checkbox.blockSignals(False)
        self.tail_note.setVisible(not enabled)
        if enabled:
            self._scroll_to_tail()

    def _follow_toggled(self, enabled: bool) -> None:
        self.set_follow_tail(enabled)

    def _scroll_to_tail(self) -> None:
        if self.follow_tail:
            self.table.scrollToBottom()

    def _scrolled(self, value: int) -> None:
        """Leave follow-tail as soon as the operator moves off the newest row."""
        bar = self.table.verticalScrollBar()
        if self.follow_tail and value < bar.maximum():
            self.set_follow_tail(False)

    def _refresh_state(self, total: int, shown: int, hidden: int, capacity: int) -> None:
        self._state = (total, shown, hidden, capacity)
        if total == 0:
            self.note.show_key("trace.empty", "info")
        elif shown == 0:
            self.note.show_key("trace.filtered_empty", "warning", hidden=hidden)
        else:
            self.note.clear_message()
        self.summary.setText(
            translate("trace.summary").format(shown=shown, total=total, capacity=capacity)
        )

    def retranslate(self) -> None:
        """Refresh translated headers and cells without resetting the rows.

        Keeping model indexes preserves selection and scroll position across
        a language change.
        """
        self.filter_bar.retranslate()
        self.follow_checkbox.setText(translate("trace.follow_tail"))
        self.follow_checkbox.setToolTip(translate("trace.follow_tail"))
        self.follow_checkbox.setAccessibleName(translate("trace.follow_tail"))
        self.table.setAccessibleName(translate("trace.table"))
        self.model.retranslate()
        self.tail_note.retranslate()
        self.note.retranslate()
        if self._state is not None:
            self._refresh_state(*self._state)

    def selected_index(self) -> int | None:
        value = self.table.currentIndex().data(RECORD_INDEX_ROLE)
        return int(value) if value is not None else None

    def select_record(self, record_index: int) -> bool:
        if not self.model.columnCount():
            return False
        for row, record in enumerate(self.model.records):
            if record.index == record_index:
                self.table.setCurrentIndex(self.model.index(row, 0))
                self._selected_record = record_index
                return True
        return False

    def _restore_selection(self, record_index: int | None) -> None:
        if record_index is None:
            return
        if not self.select_record(record_index):
            # The selected record aged out of the buffer or the filters hid it.
            self._clear_selection()

    def _clear_selection(self) -> None:
        self._selected_record = None
        with QSignalBlocker(self.table.selectionModel()):
            self.table.clearSelection()
            self.table.setCurrentIndex(QModelIndex())
        self.record_selected.emit(-1)

    def _selection_changed(self, current: QModelIndex, previous: QModelIndex) -> None:
        del previous
        value = current.data(RECORD_INDEX_ROLE)
        self._selected_record = int(value) if value is not None else None
        self.record_selected.emit(int(value) if value is not None else -1)
