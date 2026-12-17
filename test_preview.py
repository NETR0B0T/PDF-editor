r"""Local smoke test, no Office or original widget.py needed.
Run: .\venv\Scripts\python.exe test_preview.py
"""
import math
import tempfile
from pathlib import Path

import pymupdf
from PySide6.QtCore import QPointF
from PySide6.QtWidgets import QApplication
from pdf_preview import PDFPreview


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print('OK:', message)


app = QApplication([])
with tempfile.TemporaryDirectory() as tmp:
    path = str(Path(tmp) / 'preview_test.pdf')
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=800)
        page.insert_text((100, 100), 'Zoom test')
        page = doc.new_page(width=600, height=800)
        page.set_rotation(90)
        doc.save(path)
    preview = PDFPreview()
    preview.resize(850, 700)
    preview.show()
    app.processEvents()
    view = preview.view
    preview.set_page(path, 0)
    app.processEvents()
    check(view._source is not None, 'Page opened')
    check(not view._pixmap_item.pixmap().isNull(), 'Page rendered')
    check(view.horizontalScrollBar().maximum() == view.horizontalScrollBar().minimum(), 'Fit page: no horizontal scroll')
    check(view.verticalScrollBar().maximum() == view.verticalScrollBar().minimum(), 'Fit page: no vertical scroll')
    view.zoom_by(4)
    app.processEvents()
    h, v = view.horizontalScrollBar(), view.verticalScrollBar()
    check(h.maximum() > h.minimum() and v.maximum() > v.minimum(), 'Both scroll ranges available')
    h.setValue((h.minimum() + h.maximum()) // 2)
    v.setValue((v.minimum() + v.maximum()) // 2)
    anchor = view.viewport().rect().center()
    anchor.setX(anchor.x() + 70)
    anchor.setY(anchor.y() - 50)
    before = view.mapToScene(anchor)
    for _ in range(10):
        view.zoom_by(1.2, anchor)
        view.zoom_by(1 / 1.2, anchor)
    after = view.mapToScene(anchor)
    error_px = math.hypot(after.x() - before.x(), after.y() - before.y()) * view._zoom
    check(error_px <= 12, f'10 zoom cycles: anchor drift {error_px:.2f} px (integer scrollbar rounding)')
    scene_pos = view.mapToScene(anchor)
    pdf_pos = view.viewport_to_pdf(QPointF(anchor))
    check(pdf_pos is not None and math.hypot(pdf_pos.x-scene_pos.x(), pdf_pos.y-scene_pos.y()) < 1e-4,
          'Unrotated page coordinate conversion')
    view.fit_page()
    preview.resize(650, 500)
    app.processEvents()
    check(h.maximum() == h.minimum() and v.maximum() == v.minimum(), 'Resize in fit-page mode')
    preview.set_page(path, 1)
    app.processEvents()
    point = view.viewport().rect().center()
    scene_pos = view.mapToScene(point)
    pdf_pos = view.viewport_to_pdf(QPointF(point))
    with pymupdf.open(path) as doc:
        expected = pymupdf.Point(scene_pos.x(), scene_pos.y()) * doc[1].derotation_matrix
    check(pdf_pos is not None and math.hypot(pdf_pos.x-expected.x, pdf_pos.y-expected.y) < 1e-4,
          'Rotated page coordinate conversion')
    view.fit_width()
    check(h.maximum() == h.minimum(), 'Fit width: no horizontal scroll')
    preview.clear_page()
    check(view._source is None, 'Clear selection')
    preview.close()
print('All smoke checks passed.')
