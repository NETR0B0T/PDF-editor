"""Zoomable PDF preview for the existing PySide6 Widgets application.

Scene coordinates are displayed (rotated) PDF points, independent of raster DPI.
"""
import math
from dataclasses import dataclass

import pymupdf
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap, QPainter, QTransform, QColor, QPen, QPainterPath, QShortcut, QKeySequence
from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QWidget,
    QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QSplitter,
    QColorDialog, QDoubleSpinBox, QMessageBox,
)


@dataclass
class InkStroke:
    # Coordinates are unrotated PyMuPDF page points, not screen pixels.
    points: list
    color: tuple
    width: float


def write_ink(page, strokes):
    """Paint vector ink onto the copied output page, never the source file."""
    if not strokes:
        return
    # PyMuPDF's shape transform can omit the CropBox offset on rotated pages.
    # Draw in the original (unrotated) coordinate system, then restore rotation.
    rotation = page.rotation
    if rotation:
        page.set_rotation(0)
    try:
        for stroke in strokes:
            if not stroke.points:
                continue
            points = [pymupdf.Point(x, y) for x, y in stroke.points]
            shape = page.new_shape()
            if len(points) == 1:
                shape.draw_circle(points[0], stroke.width / 2)
                shape.finish(width=0, color=None, fill=stroke.color)
            else:
                shape.draw_polyline(points)
                shape.finish(width=stroke.width, color=stroke.color,
                             lineCap=1, lineJoin=1, closePath=False)
            shape.commit(overlay=True)
    finally:
        if rotation:
            page.set_rotation(rotation)


class PDFPageView(QGraphicsView):
    zoomChanged = Signal(float)
    messageChanged = Signal(str)
    inkChanged = Signal()
    MIN_ZOOM = 0.05
    MAX_ZOOM = 8.0
    MAX_RENDER_PIXELS = 12_000_000
    ZOOM_STEP = 1.2

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source = None
        self._page_key = None
        self._rotation = None
        self._ink = {}
        self._active_stroke = None
        self._drawing = False
        self._pen_color = QColor('#e02020')
        self._pen_width = 2.0
        self._page_rect = QRectF()
        self._derotation = None
        self._render_scale = None
        self._mode = 'page'
        self._zoom = 1.0
        self._middle_pos = None
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._pixmap_item = QGraphicsPixmapItem()
        self._pixmap_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._scene.addItem(self._pixmap_item)
        self.setBackgroundBrush(self.palette().mid())
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # Keep viewport dimensions stable when a scroll range first appears.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        # Zoom uses our explicit anchor correction, not Qt's implicit anchor.
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(140)
        self._render_timer.timeout.connect(self._render_safely)

    def clear_page(self, message='Válassz ki egy lapot az előnézethez.'):
        self.finish_stroke()
        self._render_timer.stop()
        self._source = None
        self._page_key = None
        self._rotation = None
        self._middle_pos = None
        self._restore_cursor()
        self._page_rect = QRectF()
        self._derotation = None
        self._render_scale = None
        self._pixmap_item.setPixmap(QPixmap())
        self._scene.setSceneRect(QRectF(0, 0, 1, 1))
        self.resetTransform()
        self._zoom = 1.0
        self._mode = 'page'
        self.zoomChanged.emit(0.0)
        self.messageChanged.emit(message)
        self.inkChanged.emit()
        self.viewport().update()

    def set_page(self, file_path, page_num, page_key=None):
        source = (str(file_path), int(page_num))
        key = source if page_key is None else page_key
        if source == self._source and key == self._page_key:
            return
        self.clear_page('')
        try:
            with pymupdf.open(source[0]) as doc:
                page = doc.load_page(source[1])
                rect = page.rect
                self._page_rect = QRectF(0, 0, rect.width, rect.height)
                self._derotation = pymupdf.Matrix(page.derotation_matrix)
                self._rotation = pymupdf.Matrix(page.rotation_matrix)
            if self._page_rect.isEmpty():
                raise ValueError('Üres PDF-oldal.')
            self._source = source
            self._page_key = key
            self._scene.setSceneRect(self._page_rect)
            self.fit_page()
            self._render_timer.stop()
            self._render_page()
            self.inkChanged.emit()
            self.viewport().update()
        except Exception as exc:
            self.clear_page(f'Előnézet hiba: {exc}')

    def _render_page(self):
        if not self._source:
            return
        width, height = self._page_rect.width(), self._page_rect.height()
        # Render only the selected page, and cap allocation even at high zoom.
        desired = max(1.0, math.ceil(self._zoom * self.viewport().devicePixelRatioF() * 2) / 2)
        budget = math.sqrt(self.MAX_RENDER_PIXELS / (width * height))
        scale = min(desired, budget, 6.0)
        if self._render_scale is not None and math.isclose(scale, self._render_scale):
            return
        path, number = self._source
        with pymupdf.open(path) as doc:
            page = doc.load_page(number)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                                  colorspace=pymupdf.csRGB, alpha=False)
            image = QImage(pix.samples, pix.width, pix.height, pix.stride,
                           QImage.Format.Format_RGB888).copy()
            pm = QPixmap.fromImage(image)
        if pm.isNull():
            raise ValueError('A PDF-oldal képe nem renderelhető.')
        # The raster can change resolution; the scene geometry never changes.
        self._pixmap_item.setPixmap(pm)
        self._pixmap_item.setTransform(QTransform.fromScale(width / pm.width(), height / pm.height()))
        self._render_scale = scale

    def _render_safely(self):
        try:
            self._render_page()
        except Exception as exc:
            self.messageChanged.emit(f'Előnézet frissítési hiba: {exc}')

    def _apply_zoom(self, scale, anchor=None, center_page=False, top=False):
        if not self._source:
            return
        scale = max(self.MIN_ZOOM, min(self.MAX_ZOOM, float(scale)))
        if anchor is None:
            anchor = self.viewport().rect().center()
        # Record the scene point under the anchor BEFORE changing the scale.
        before = self.mapToScene(anchor)
        if not self._page_rect.contains(before):
            before = self._page_rect.center()
            anchor = self.viewport().rect().center()
        self.setTransform(QTransform.fromScale(scale, scale))
        self._zoom = scale
        if center_page:
            self.centerOn(self._page_rect.center())
        else:
            # After the transform, restore the same scene point to the same
            # viewport pixel. Scrollbar bounds clamp at the real page edges.
            after = self.mapFromScene(before)
            h, v = self.horizontalScrollBar(), self.verticalScrollBar()
            h.setValue(h.value() + after.x() - anchor.x())
            v.setValue(v.value() + after.y() - anchor.y())
        if top:
            self.verticalScrollBar().setValue(self.verticalScrollBar().minimum())
        self.zoomChanged.emit(scale)
        self._render_timer.start()

    def _fit_scale(self, width_only=False):
        width = max(1, self.viewport().width() - 4)
        height = max(1, self.viewport().height() - 4)
        scale = width / self._page_rect.width()
        if not width_only:
            scale = min(scale, height / self._page_rect.height())
        return scale

    def fit_page(self):
        if self._source:
            self._mode = 'page'
            self._apply_zoom(self._fit_scale(), center_page=True)

    def fit_width(self):
        if self._source:
            self._mode = 'width'
            self._apply_zoom(self._fit_scale(True), center_page=True, top=True)

    def zoom_by(self, factor, anchor=None):
        if self._source:
            self._mode = 'manual'
            self._apply_zoom(self._zoom * factor, anchor)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, '_source', None):
            if self._mode == 'page':
                self._apply_zoom(self._fit_scale(), center_page=True)
            elif self._mode == 'width':
                self._apply_zoom(self._fit_scale(True))
            else:
                self._render_timer.start()

    def wheelEvent(self, event):
        self.finish_stroke()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoom_by(self.ZOOM_STEP ** (delta / 120.0), event.position().toPoint())
            event.accept()
            return
        super().wheelEvent(event)

    def _restore_cursor(self):
        if self._drawing:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.viewport().unsetCursor()

    def set_drawing(self, enabled):
        self.finish_stroke()
        self._drawing = bool(enabled)
        self.setDragMode(QGraphicsView.DragMode.NoDrag if enabled
                         else QGraphicsView.DragMode.ScrollHandDrag)
        self._restore_cursor()

    def set_pen_color(self, color):
        self._pen_color = QColor(color)

    def set_pen_width(self, width):
        self._pen_width = float(width)

    def current_strokes(self):
        return self._ink.get(self._page_key, [])

    def finish_stroke(self):
        stroke = self._active_stroke
        if stroke is None:
            return
        self._active_stroke = None
        if self._page_key is not None and stroke.points:
            self._ink.setdefault(self._page_key, []).append(stroke)
        self.inkChanged.emit()
        self.viewport().update()

    def undo_stroke(self):
        self.finish_stroke()
        strokes = self.current_strokes()
        if strokes:
            strokes.pop()
            self.inkChanged.emit()
            self.viewport().update()

    def forget_page(self, key):
        if key == self._page_key:
            self.finish_stroke()
        self._ink.pop(key, None)
        self.inkChanged.emit()
        self.viewport().update()

    def append_page(self, output, source, number, key):
        self.finish_stroke()
        output.insert_pdf(source, from_page=number, to_page=number)
        write_ink(output[-1], self._ink.get(key, []))

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if not getattr(self, '_source', None):
            return
        strokes = self.current_strokes()
        if self._active_stroke is not None:
            strokes = [*strokes, self._active_stroke]
        if not strokes:
            return
        painter.save()
        try:
            # Painting a foreground does not change item bounds or scrollbar ranges.
            painter.setClipRect(self._page_rect, Qt.ClipOperation.IntersectClip)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            for stroke in strokes:
                color = QColor.fromRgbF(*stroke.color)
                points = [pymupdf.Point(x, y) * self._rotation for x, y in stroke.points]
                if len(points) == 1:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(color)
                    p = points[0]
                    painter.drawEllipse(QPointF(p.x, p.y), stroke.width / 2, stroke.width / 2)
                elif points:
                    pen = QPen(color)
                    pen.setWidthF(stroke.width)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                    painter.setPen(pen)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    path = QPainterPath(QPointF(points[0].x, points[0].y))
                    for p in points[1:]:
                        path.lineTo(p.x, p.y)
                    painter.drawPath(path)
        finally:
            painter.restore()

    def _append_point(self, pos):
        if self._active_stroke is None:
            return
        p = self.viewport_to_pdf(pos)
        if p is None:
            # Stop at the page boundary rather than joining across the margin.
            self.finish_stroke()
            return
        points = self._active_stroke.points
        if math.hypot(p.x - points[-1][0], p.y - points[-1][1]) >= 0.05:
            points.append((p.x, p.y))
            self.viewport().update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton:
            self.finish_stroke()
            self._middle_pos = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if self._drawing and event.button() == Qt.MouseButton.LeftButton:
            self.finish_stroke()
            p = self.viewport_to_pdf(event.position())
            if p is not None and self._middle_pos is None:
                color = self._pen_color
                self._active_stroke = InkStroke([(p.x, p.y)],
                    (color.redF(), color.greenF(), color.blueF()), self._pen_width)
                self.viewport().update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._middle_pos is not None:
            if not (event.buttons() & Qt.MouseButton.MiddleButton):
                self._middle_pos = None
                self._restore_cursor()
            else:
                pos = event.position().toPoint()
                delta = pos - self._middle_pos
                self._middle_pos = pos
                h, v = self.horizontalScrollBar(), self.verticalScrollBar()
                h.setValue(h.value() - delta.x())
                v.setValue(v.value() - delta.y())
                event.accept()
                return
        if self._drawing:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._append_point(event.position())
            else:
                self.finish_stroke()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.MiddleButton and self._middle_pos is not None:
            self._middle_pos = None
            self._restore_cursor()
            event.accept()
            return
        if self._drawing and event.button() == Qt.MouseButton.LeftButton:
            self._append_point(event.position())
            self.finish_stroke()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def focusOutEvent(self, event):
        self.finish_stroke()
        super().focusOutEvent(event)

    def viewport_to_pdf(self, viewport_pos):
        """Return unrotated PyMuPDF page coordinates, or None outside the page.

        Drawing uses this conversion; never store screen pixel coordinates.
        """
        if not self._source:
            return None
        inverse, ok = self.viewportTransform().inverted()
        if not ok:
            return None
        p = inverse.map(QPointF(viewport_pos))
        if not self._page_rect.contains(p):
            return None
        return pymupdf.Point(p.x(), p.y()) * self._derotation


class PDFPreview(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.view = PDFPageView(self)
        self.zoom_label = QLabel('—', self)
        self.zoom_label.setMinimumWidth(55)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        self.status.setVisible(False)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        self.buttons = []
        def add_button(text, callback, tooltip):
            button = QPushButton(text, self)
            button.setToolTip(tooltip)
            button.clicked.connect(lambda checked=False: callback())
            toolbar.addWidget(button)
            self.buttons.append(button)
        add_button('−', lambda: self.view.zoom_by(1 / self.view.ZOOM_STEP), 'Kicsinyítés')
        toolbar.addWidget(self.zoom_label)
        add_button('+', lambda: self.view.zoom_by(self.view.ZOOM_STEP), 'Nagyítás')
        add_button('Teljes oldal', self.view.fit_page, 'Teljes oldal az ablakban')
        add_button('Szélességhez', self.view.fit_width, 'Igazítás a nézet szélességéhez')
        toolbar.addStretch(1)
        ink_toolbar = QHBoxLayout()
        ink_toolbar.setContentsMargins(0, 0, 0, 0)
        self.draw_button = QPushButton('Rajzolás', self)
        self.draw_button.setCheckable(True)
        self.draw_button.setToolTip('Bal egérgomb: rajzolás. Középső: lap mozgatása.')
        self.draw_button.toggled.connect(self.view.set_drawing)
        self.draw_button.toggled.connect(lambda checked: self.draw_button.setText('Rajzolás: BE' if checked else 'Rajzolás'))
        self.color_button = QPushButton('Szín', self)
        self.color_button.clicked.connect(self._choose_color)
        self._show_color()
        self.width_box = QDoubleSpinBox(self)
        self.width_box.setRange(0.5, 24.0)
        self.width_box.setSingleStep(0.5)
        self.width_box.setDecimals(1)
        self.width_box.setValue(2.0)
        self.width_box.setSuffix(' pt')
        self.width_box.setToolTip('Vonalvastagság PDF-pontban')
        self.width_box.valueChanged.connect(self.view.set_pen_width)
        self.undo_button = QPushButton('Visszavonás', self)
        self.undo_button.clicked.connect(self.view.undo_stroke)
        self.clear_button = QPushButton('Rajz törlése', self)
        self.clear_button.clicked.connect(self._clear_ink)
        for control in (self.draw_button, self.color_button, self.width_box,
                        self.undo_button, self.clear_button):
            ink_toolbar.addWidget(control)
        ink_toolbar.addStretch(1)
        self.undo_shortcut = QShortcut(QKeySequence('Ctrl+Z'), self)
        self.undo_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.undo_shortcut.activated.connect(self.view.undo_stroke)
        self.view.inkChanged.connect(self._update_ink_controls)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addLayout(ink_toolbar)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.status)
        self.view.zoomChanged.connect(self._update_zoom)
        self.view.messageChanged.connect(self._update_message)
        self.view.clear_page()

    def _update_zoom(self, scale):
        self.zoom_label.setText(f'{scale:.0%}' if scale else '—')
        for button in self.buttons:
            button.setEnabled(bool(scale))

    def _show_color(self):
        color = self.view._pen_color
        text_color = '#ffffff' if color.lightness() < 130 else '#000000'
        self.color_button.setStyleSheet(f'QPushButton {{ background-color: {color.name()}; color: {text_color}; }}')

    def _choose_color(self):
        color = QColorDialog.getColor(self.view._pen_color, self, 'Toll színe')
        if color.isValid():
            self.view.set_pen_color(color)
            self._show_color()

    def _update_ink_controls(self):
        available = self.view._source is not None
        for control in (self.draw_button, self.color_button, self.width_box):
            control.setEnabled(available)
        has_ink = available and bool(self.view.current_strokes())
        self.undo_button.setEnabled(has_ink)
        self.undo_shortcut.setEnabled(has_ink)
        self.clear_button.setEnabled(has_ink)

    def _clear_ink(self):
        self.view.finish_stroke()
        if self.view.current_strokes() and QMessageBox.question(
                self, 'Rajz törlése', 'Törlöd az aktuális oldal összes új rajzát?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.view.forget_page(self.view._page_key)

    def append_page(self, output, source, number, key):
        self.view.append_page(output, source, number, key)

    def forget_page(self, key):
        self.view.forget_page(key)

    def _update_message(self, message):
        self.status.setText(message)
        self.status.setVisible(bool(message))

    def set_page(self, path, number, page_key=None):
        self.view.set_page(path, number, page_key)

    def clear_page(self):
        self.view.clear_page()


def install_pdf_preview(window):
    """Replace the Designer placeholder while retaining all existing actions."""
    central = window.centralWidget()
    old = window.lblPreview
    preview = PDFPreview(central)
    if central.layout() is not None:
        # Also works with a Designer layout containing the placeholder, provided
        # it is managed by its parent widget's layout.
        parent_layout = old.parentWidget().layout()
        if parent_layout is None or parent_layout.replaceWidget(old, preview) is None:
            raise RuntimeError('A lblPreview nincs a Qt Designer layoutban.')
        old.hide()
    else:
        # The GitHub mainwindow.ui has absolute positions and no layout.
        old.hide()
        splitter = QSplitter(Qt.Orientation.Horizontal, central)
        splitter.addWidget(window.listWidget)
        splitter.addWidget(preview)
        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 700])
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.addWidget(splitter)
    return preview
