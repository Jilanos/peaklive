"""Lazy cell formatting over the bounded trace display projection."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

from peaklive.analysis import TraceRecord
from peaklive.analysis.trace import DEFAULT_TRACE_CAPACITY, cell_text
from peaklive.domain import TraceColumn
from peaklive.i18n import translate

RECORD_INDEX_ROLE = Qt.ItemDataRole.UserRole + 3


class TraceTableModel(QAbstractTableModel):
    """Keep row references only; Qt requests text for cells as they are painted.

    This is the presentation window, including the sampled rows used during
    replay. It is refreshed from TraceBuffer when presentation settles.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.records: list[TraceRecord] = []
        self.columns: list[TraceColumn] = []
        self.capacity = DEFAULT_TRACE_CAPACITY

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.records)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.columns)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.records)):
            return None
        if not 0 <= index.column() < len(self.columns):
            return None
        record = self.records[index.row()]
        if role == RECORD_INDEX_ROLE:
            return record.index
        if role == Qt.ItemDataRole.DisplayRole:
            column = self.columns[index.column()]
            return cell_text(record, column.key, column.value_format)
        return None

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Vertical:
            return str(section + 1) if role == Qt.ItemDataRole.DisplayRole else None
        if not 0 <= section < len(self.columns):
            return None
        column = self.columns[section]
        if role == Qt.ItemDataRole.DisplayRole:
            return translate(f"trace.column_{column.key}")
        if role == Qt.ItemDataRole.ToolTipRole and column.key == "frame":
            return translate("trace.column_frame_help").format(capacity=self.capacity)
        return None

    def set_columns(self, columns: Sequence[TraceColumn]) -> None:
        self.beginResetModel()
        self.columns = [column for column in columns if column.visible]
        self.endResetModel()

    def replace(self, records: Sequence[TraceRecord], capacity: int) -> None:
        self.beginResetModel()
        self.capacity = capacity
        self.records = list(records[-capacity:])
        self.endResetModel()

    def append(self, records: Sequence[TraceRecord], capacity: int) -> None:
        self.capacity = capacity
        # A flush can exceed retention. Never insert rows that will be dropped
        # in this operation, and remove the old head in one model notification.
        incoming = records[-capacity:]
        overflow = max(0, len(self.records) + len(incoming) - capacity)
        if overflow:
            self.beginRemoveRows(QModelIndex(), 0, overflow - 1)
            del self.records[:overflow]
            self.endRemoveRows()
        if incoming:
            first = len(self.records)
            self.beginInsertRows(QModelIndex(), first, first + len(incoming) - 1)
            self.records.extend(incoming)
            self.endInsertRows()

    def retranslate(self) -> None:
        if self.columns:
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(self.columns) - 1)
        if self.records and self.columns:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.records) - 1, len(self.columns) - 1),
                [Qt.ItemDataRole.DisplayRole],
            )
