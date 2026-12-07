"""Raster-friendly grid pens with the standard axis tick layout."""

import pyqtgraph as pg
from PySide6.QtGui import QColor, QPen

from peaklive.ui import theme


class GraphAxis(pg.AxisItem):
    def setGrid(self, grid):  # type: ignore[no-untyped-def]
        super().setGrid(grid)
        # Opaque grid strokes must sit behind curves and cursor lines.
        view = self.linkedView()
        self.setZValue(view.zValue() - 1 if grid is not False and view is not None else 0.5)

    def generateDrawSpecs(self, painter):  # type: ignore[no-untyped-def]
        specs = super().generateDrawSpecs(painter)
        if specs is None or self.grid is False:
            return specs
        axis, ticks, text = specs
        background = QColor(theme.PLOT_BACKGROUND)
        pens = {}
        opaque_ticks = []
        for pen, start, end in ticks:
            colour = pen.color()
            key = colour.rgba()
            if key not in pens:
                alpha = colour.alphaF()
                channels = [
                    round(front * alpha + back * (1 - alpha))
                    for front, back in zip(
                        colour.getRgb()[:3], background.getRgb()[:3], strict=True
                    )
                ]
                opaque = QPen(pen)
                opaque.setColor(QColor(*channels))
                pens[key] = opaque
            opaque_ticks.append((pens[key], start, end))
        return axis, opaque_ticks, text
