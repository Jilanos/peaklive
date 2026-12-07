import pyqtgraph as pg
from PySide6.QtGui import QColor, QImage, QPainter

from peaklive.ui import theme
from peaklive.ui.panels.graph_axis import GraphAxis


def test_grid_keeps_tick_layout_and_blends_density_alpha_into_background(qtbot):
    plot = pg.PlotWidget(axisItems={"left": GraphAxis("left")})
    qtbot.addWidget(plot)
    plot.resize(1600, 220)
    plot.setBackground(theme.PLOT_BACKGROUND)
    plot.showGrid(x=True, y=True, alpha=0.25)
    plot.plot([0, 1, 2], [0, 100, 0])
    plot.grab()
    axis = plot.getAxis("left")
    assert axis.zValue() < plot.getViewBox().zValue()
    image = QImage(1600, 220, QImage.Format.Format_ARGB32)
    painter = QPainter(image)
    try:
        original = pg.AxisItem.generateDrawSpecs(axis, painter)
        opaque = axis.generateDrawSpecs(painter)
    finally:
        painter.end()
    assert original is not None and opaque is not None
    assert original[0] == opaque[0]
    assert original[2] == opaque[2]
    assert len(original[1]) == len(opaque[1]) > 0
    background = QColor(theme.PLOT_BACKGROUND)
    for (before, start, end), (after, new_start, new_end) in zip(
        original[1], opaque[1], strict=True
    ):
        assert (start, end) == (new_start, new_end)
        assert after.color().alpha() == 255
        alpha = before.color().alphaF()
        for front, back, actual in zip(
            before.color().getRgb()[:3],
            background.getRgb()[:3],
            after.color().getRgb()[:3],
            strict=True,
        ):
            assert abs(actual - (front * alpha + back * (1 - alpha))) <= 0.5
