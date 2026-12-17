"""Zoomable PDF preview for the existing PySide6 Widgets application.

Scene coordinates are displayed (rotated) PDF points, independent of raster DPI.
"""
import math
from dataclasses import dataclass

import pymupdf
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap, QPainter, QTransform, QColor, QPen, QPainterPath, QShortcut, QKeySequence, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QWidget,
    QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QSplitter,
    QColorDialog, QDoubleSpinBox, QMessageBox, QComboBox, QSpinBox,
)


@dataclass
class InkStroke:
    # Coordinates are unrotated PyMuPDF page points, not screen pixels.
    points: list
    color: tuple
    width: float
    opacity: float = 1.0


@dataclass
class TextHighlight:
    # Native PDF text markup quads, in unrotated page coordinates.
    quads: list
    color: tuple
    opacity: float


def extract_glyphs(page):
    """Keep PDF reading order, and the actual oriented character geometry."""
    glyphs = []
    flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    for block in page.get_text('rawdict', flags=flags, sort=True)['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                group = len(glyphs)
                for char in span.get('chars', []):
                    q = pymupdf.recover_char_quad(line['dir'], span, char)
                    if q.is_convex and not q.is_empty:
                        glyphs.append((group, q, char['c']))
    return glyphs


def nearest_glyph(glyphs, point, max_distance=None):
    best = None
    best_score = (float('inf'), float('inf'))
    for i, (_, quad, _) in enumerate(glyphs):
        r = quad.rect
        dx = max(r.x0 - point.x, 0, point.x - r.x1)
        dy = max(r.y0 - point.y, 0, point.y - r.y1)
        distance = math.hypot(dx, dy)
        center = (quad.ul + quad.lr) / 2
        score = (distance, math.hypot(center.x - point.x, center.y - point.y))
        if score < best_score:
            best, best_score = i, score
    if max_distance is not None and best_score[0] > max_distance:
        return None
    return best


def selection_quads(glyphs, start, end):
    """Join adjacent glyphs from the same span into one oriented quad."""
    lo, hi = sorted((start, end))
    selected = glyphs[lo:hi + 1]
    result = []
    i = 0
    while i < len(selected):
        j = i + 1
        while j < len(selected) and selected[j][0] == selected[i][0]:
            j += 1
        run = selected[i:j]
        while run and run[0][2].isspace():
            run = run[1:]
        while run and run[-1][2].isspace():
            run = run[:-1]
        if run:
            first, last = run[0][1], run[-1][1]
            # Project all corners onto the span axes (also handles reverse runs).
            u = first.ur - first.ul
            length = math.hypot(u.x, u.y)
            if length > 0:
                ux, uy = u.x / length, u.y / length
                v = first.ll - first.ul
                vlen = math.hypot(v.x, v.y)
                if vlen > 0:
                    vx, vy = v.x / vlen, v.y / vlen
                    corners = [pt for _, q, _ in run for pt in q]
                    us = [pt.x * ux + pt.y * uy for pt in corners]
                    vs = [pt.x * vx + pt.y * vy for pt in corners]
                    def point(a, b):
                        return pymupdf.Point(a * ux + b * vx, a * uy + b * vy)
                    result.append(pymupdf.Quad(point(min(us), min(vs)),
                                               point(max(us), min(vs)),
                                               point(min(us), max(vs)),
                                               point(max(us), max(vs))))
        i = j
    return result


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
        # Ink is page content; native highlights are annotations above it.
        for stroke in strokes:
            if isinstance(stroke, TextHighlight):
                continue
            if not stroke.points:
                continue
            points = [pymupdf.Point(x, y) for x, y in stroke.points]
            shape = page.new_shape()
            if len(points) == 1:
                shape.draw_circle(points[0], stroke.width / 2)
                shape.finish(width=0, color=None, fill=stroke.color,
                             fill_opacity=stroke.opacity)
            else:
                shape.draw_polyline(points)
                shape.finish(width=stroke.width, color=stroke.color,
                             lineCap=1, lineJoin=1, closePath=False,
                             stroke_opacity=stroke.opacity)
            shape.commit(overlay=True)
        for stroke in strokes:
            if isinstance(stroke, TextHighlight) and stroke.quads:
                annot = page.add_highlight_annot(stroke.quads)
                annot.set_colors(stroke=stroke.color)
                annot.update(opacity=stroke.opacity, blend_mode='Multiply')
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
        self._pen_opacity = 1.0
        self._highlight_color = QColor('#ffff00')
        self._highlight_opacity = 0.65
        self._highlighting = False
        self._glyphs = None
        self._selection_start = None
        self._selection_end = None
        self._selection_markup = None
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
        self._glyphs = None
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
        if self._highlighting:
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        elif self._drawing:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.viewport().unsetCursor()

    def set_drawing(self, enabled):
        self.set_tool('ink' if enabled else 'navigate')

    def set_tool(self, tool):
        self.finish_stroke()
        self._drawing = tool == 'ink'
        self._highlighting = tool == 'highlight'
        self.setDragMode(QGraphicsView.DragMode.NoDrag if tool != 'navigate'
                         else QGraphicsView.DragMode.ScrollHandDrag)
        self._restore_cursor()
        self.messageChanged.emit('')

    def set_pen_color(self, color):
        if self._highlighting:
            self._highlight_color = QColor(color)
        else:
            self._pen_color = QColor(color)

    def set_opacity(self, percent):
        if self._highlighting:
            self._highlight_opacity = percent / 100.0
        else:
            self._pen_opacity = percent / 100.0

    def _start_highlight(self, pos):
        if not self._source:
            return
        if self._glyphs is None:
            try:
                with pymupdf.open(self._source[0]) as doc:
                    self._glyphs = extract_glyphs(doc[self._source[1]])
            except Exception as exc:
                self.messageChanged.emit(f'Szövegkinyerési hiba: {exc}')
                return
        if not self._glyphs:
            self.messageChanged.emit('Nincs kijelölhető szöveg. Szkennelt oldalhoz használj áttetsző tollat.')
            return
        point = self.viewport_to_pdf(pos)
        if point is None:
            return
        idx = nearest_glyph(self._glyphs, point, max_distance=6.0)
        if idx is None:
            self.messageChanged.emit('A kiemelést a szövegen kezdd.')
            return
        self.messageChanged.emit('')
        self._selection_start = idx
        self._selection_end = idx
        self._update_highlight(pos, force=True)

    def _update_highlight(self, pos, force=False):
        if self._selection_start is None:
            return
        point = self.viewport_to_pdf(pos)
        if point is None:
            return
        idx = nearest_glyph(self._glyphs, point)
        if idx is None or (idx == self._selection_end and not force):
            return
        self._selection_end = idx
        color = self._highlight_color
        self._selection_markup = TextHighlight(
            selection_quads(self._glyphs, self._selection_start, idx),
            (color.redF(), color.greenF(), color.blueF()), self._highlight_opacity)
        self.viewport().update()

    def set_pen_width(self, width):
        self._pen_width = float(width)

    def current_strokes(self):
        return self._ink.get(self._page_key, [])

    def finish_stroke(self):
        stroke = self._active_stroke
        markup = self._selection_markup
        self._selection_start = self._selection_end = None
        self._selection_markup = None
        if stroke is None and markup is None:
            return
        self._active_stroke = None
        if self._page_key is not None:
            if stroke is not None and stroke.points:
                self._ink.setdefault(self._page_key, []).append(stroke)
            if markup is not None and markup.quads:
                self._ink.setdefault(self._page_key, []).append(markup)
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
        if self._selection_markup is not None:
            strokes = [*strokes, self._selection_markup]
        if not strokes:
            return
        painter.save()
        try:
            # Painting a foreground does not change item bounds or scrollbar ranges.
            painter.setClipRect(self._page_rect, Qt.ClipOperation.IntersectClip)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            for stroke in strokes:
                if isinstance(stroke, TextHighlight):
                    continue
                color = QColor.fromRgbF(*stroke.color, stroke.opacity)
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
            # Match PDF highlight blending: black text remains black.
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
            painter.setPen(Qt.PenStyle.NoPen)
            for markup in strokes:
                if not isinstance(markup, TextHighlight):
                    continue
                painter.setBrush(QColor.fromRgbF(*markup.color, markup.opacity))
                for quad in markup.quads:
                    pts = [p * self._rotation for p in (quad.ul, quad.ur, quad.lr, quad.ll)]
                    painter.drawPolygon(QPolygonF([QPointF(p.x, p.y) for p in pts]))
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
        if self._highlighting and event.button() == Qt.MouseButton.LeftButton:
            self.finish_stroke()
            if self._middle_pos is None:
                self._start_highlight(event.position())
            event.accept()
            return
        if self._drawing and event.button() == Qt.MouseButton.LeftButton:
            self.finish_stroke()
            p = self.viewport_to_pdf(event.position())
            if p is not None and self._middle_pos is None:
                color = self._pen_color
                self._active_stroke = InkStroke([(p.x, p.y)],
                    (color.redF(), color.greenF(), color.blueF()), self._pen_width, self._pen_opacity)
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
        if self._highlighting:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._update_highlight(event.position())
            else:
                self.finish_stroke()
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
        if self._highlighting and event.button() == Qt.MouseButton.LeftButton:
            self._update_highlight(event.position())
            self.finish_stroke()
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
        self.tool_box = QComboBox(self)
        self.tool_box.addItem('Navigáció', 'navigate')
        self.tool_box.addItem('Rajzolás', 'ink')
        self.tool_box.addItem('Szövegkiemelés', 'highlight')
        self.tool_box.setToolTip('Bal egérgomb: választott eszköz. Középső: lap mozgatása.')
        self.tool_box.currentIndexChanged.connect(self._change_tool)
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
        self.opacity_box = QSpinBox(self)
        self.opacity_box.setRange(5, 100)
        self.opacity_box.setSingleStep(5)
        self.opacity_box.setSuffix(' %')
        self.opacity_box.setValue(100)
        self.opacity_box.setToolTip('Fedettség: 100% = átlátszatlan, kisebb érték = áttetsző')
        self.opacity_box.valueChanged.connect(self.view.set_opacity)
        self.undo_button = QPushButton('Visszavonás', self)
        self.undo_button.clicked.connect(self.view.undo_stroke)
        self.clear_button = QPushButton('Jelölések törlése', self)
        self.clear_button.clicked.connect(self._clear_ink)
        for control in (self.tool_box, self.color_button, self.width_box):
            ink_toolbar.addWidget(control)
        ink_toolbar.addWidget(QLabel('Fedettség:', self))
        ink_toolbar.addWidget(self.opacity_box)
        ink_toolbar.addStretch(1)
        history_toolbar = QHBoxLayout()
        history_toolbar.setContentsMargins(0, 0, 0, 0)
        history_toolbar.addWidget(self.undo_button)
        history_toolbar.addWidget(self.clear_button)
        history_toolbar.addStretch(1)
        self.undo_shortcut = QShortcut(QKeySequence('Ctrl+Z'), self)
        self.undo_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.undo_shortcut.activated.connect(self.view.undo_stroke)
        self.view.inkChanged.connect(self._update_ink_controls)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addLayout(ink_toolbar)
        layout.addLayout(history_toolbar)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.status)
        self.view.zoomChanged.connect(self._update_zoom)
        self.view.messageChanged.connect(self._update_message)
        self.view.clear_page()

    def _update_zoom(self, scale):
        self.zoom_label.setText(f'{scale:.0%}' if scale else '—')
        for button in self.buttons:
            button.setEnabled(bool(scale))

    def _change_tool(self, *_):
        self.view.set_tool(self.tool_box.currentData())
        self.opacity_box.blockSignals(True)
        try:
            opacity = self.view._highlight_opacity if self.view._highlighting else self.view._pen_opacity
            self.opacity_box.setValue(round(opacity * 100))
        finally:
            self.opacity_box.blockSignals(False)
        self._show_color()
        self._update_ink_controls()

    def _show_color(self):
        color = self.view._highlight_color if self.view._highlighting else self.view._pen_color
        text_color = '#ffffff' if color.lightness() < 130 else '#000000'
        self.color_button.setStyleSheet(f'QPushButton {{ background-color: {color.name()}; color: {text_color}; }}')

    def _choose_color(self):
        initial = self.view._highlight_color if self.view._highlighting else self.view._pen_color
        color = QColorDialog.getColor(initial, self, 'Jelölés színe')
        if color.isValid():
            self.view.set_pen_color(color)
            self._show_color()

    def _update_ink_controls(self):
        available = self.view._source is not None
        self.tool_box.setEnabled(available)
        editing = available and (self.view._drawing or self.view._highlighting)
        self.color_button.setEnabled(editing)
        self.opacity_box.setEnabled(editing)
        self.width_box.setEnabled(available and self.view._drawing)
        has_ink = available and bool(self.view.current_strokes())
        self.undo_button.setEnabled(has_ink)
        self.undo_shortcut.setEnabled(has_ink)
        self.clear_button.setEnabled(has_ink)

    def _clear_ink(self):
        self.view.finish_stroke()
        if self.view.current_strokes() and QMessageBox.question(
                self, 'Jelölések törlése', 'Törlöd az aktuális oldal összes új rajzát és kiemelését?',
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
