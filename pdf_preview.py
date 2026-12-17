"""Zoomable PDF preview for the existing PySide6 Widgets application.

Scene coordinates are displayed (rotated) PDF points, independent of raster DPI.
"""
import math
import html
import json
import re
from dataclasses import dataclass, asdict, replace

import pymupdf
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap, QPainter, QTransform, QColor, QPen, QPainterPath, QShortcut, QKeySequence, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsView, QGraphicsScene, QGraphicsPixmapItem, QWidget,
    QVBoxLayout, QHBoxLayout, QPushButton, QLabel, QSplitter,
    QColorDialog, QDoubleSpinBox, QMessageBox, QComboBox, QSpinBox,
    QDialog, QDialogButtonBox, QPlainTextEdit, QFormLayout, QCheckBox,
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


# Native annotations carry a private, versioned geometry record so our editor
# can reopen its own comments without flattening them or duplicating them.
COMMENT_KEY = 'PDFEditorComment'
COMMENT_TOOLS = ('textbox', 'note', 'callout', 'edit_comment')


@dataclass(frozen=True)
class PDFComment:
    kind: str
    rect: tuple  # unrotated PDF points; for a note, the 20 pt icon area
    text: str
    font_size: float = 10.0
    text_color: tuple = (0.78, 0.16, 0.16)
    fill_color: tuple | None = (1.0, 0.96, 0.75)
    border: bool = True
    opacity: float = 1.0
    target: tuple | None = None  # callout arrow tip, in unrotated points


def _rgb_css(color):
    return '#%02x%02x%02x' % tuple(round(v * 255) for v in color)


def _comment_html(comment):
    # Escape user input; preserve line breaks without interpreting any HTML.
    return '<div>' + html.escape(comment.text).replace('\n', '<br/>') + '</div>'


def _comment_style(comment):
    return (f'font-family: sans-serif; font-size: {comment.font_size:g}pt; '
            f'color: {_rgb_css(comment.text_color)}; text-align: left;')


def _read_comment(page, annot):
    try:
        kind, raw = page.parent.xref_get_key(annot.xref, COMMENT_KEY)
        if kind != 'string':
            return None
        data = json.loads(raw)
        if data.pop('version', None) != 1 or data.get('kind') not in COMMENT_TOOLS[:3]:
            return None
        for k in ('rect', 'text_color', 'fill_color', 'target'):
            if data.get(k) is not None:
                data[k] = tuple(data[k])
        c = PDFComment(**data)
        r = pymupdf.Rect(c.rect)
        if (r.is_empty or r.is_infinite or not all(math.isfinite(v) for v in r)
                or not isinstance(c.text, str) or not 5 <= c.font_size <= 72
                or not 0.05 <= c.opacity <= 1):
            return None
        for color in (c.text_color, c.fill_color):
            if color is not None and (len(color) != 3 or not all(0 <= v <= 1 for v in color)):
                return None
        if c.text_color is None or (c.kind == 'callout' and (c.target is None or len(c.target) != 2 or not all(math.isfinite(v) for v in c.target))):
            return None
        # Native plain content is accessible from other PDF readers as well.
        text = annot.info.get('content')
        return replace(c, text=text) if text else c
    except (ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        return None


def read_comments(page):
    return [c for a in (page.annots() or ()) if (c := _read_comment(page, a)) is not None]


def remove_our_comments(page):
    # Delete only annotations with a recognized, valid editor record.
    xrefs = [a.xref for a in (page.annots() or ()) if _read_comment(page, a) is not None]
    for xref in xrefs:
        page.delete_annot(page.load_annot(xref))


def write_comments(page, comments):
    """Native FreeText, Text, FreeTextCallout; never flatten source content."""
    comments = [c for c in comments if isinstance(c, PDFComment)]
    if not comments:
        return
    rotation = page.rotation
    if rotation:
        page.set_rotation(0)
    try:
        for c in comments:
            r = pymupdf.Rect(c.rect)
            if c.kind == 'note':
                a = page.add_text_annot(r.tl, c.text, icon='Note')
                a.set_colors(stroke=c.fill_color or c.text_color)
                a.update(opacity=c.opacity)
            else:
                kw = {}
                if c.kind == 'callout':
                    # Arrow tip first, box edge second, in PDF coordinates.
                    tip = pymupdf.Point(c.target)
                    # Intersect center-to-tip ray with the box border.
                    center = (r.tl + r.br) / 2
                    dx, dy = tip.x - center.x, tip.y - center.y
                    f = min(r.width / (2 * abs(dx)) if dx else float('inf'),
                            r.height / (2 * abs(dy)) if dy else float('inf'))
                    if not math.isfinite(f) or f >= 1:
                        # Tip inside the box: use nearest edge; UI prevents this.
                        edge = pymupdf.Point(r.x0, center.y)
                    else:
                        edge = pymupdf.Point(center.x + f * dx, center.y + f * dy)
                    kw['callout'] = [tip, edge]
                def make_annot(options):
                    return page.add_freetext_annot(r, _comment_html(c), richtext=True,
                        style=_comment_style(c), fill_color=c.fill_color,
                        border_width=1 if c.border or c.kind == 'callout' else 0,
                        rotate=rotation, opacity=c.opacity, **options)
                a = make_annot(kw)
                if c.kind == 'callout':
                    # Some MuPDF versions translate /CL incorrectly when the
                    # CropBox has a nonzero x origin. Verify actual PDF vertices
                    # and compensate only when needed (not version-dependent).
                    def actual_tip(annot):
                        typ, raw = page.parent.xref_get_key(annot.xref, 'CL')
                        vals = re.findall(r'[-+]?(?:\d*\.\d+|\d+)(?:[eE][-+]?\d+)?', raw)
                        if typ != 'array' or len(vals) < 4:
                            raise ValueError('A PDF nyíl koordinátái nem olvashatók.')
                        return pymupdf.Point(float(vals[0]), float(vals[1])) * page.transformation_matrix
                    actual = actual_tip(a)
                    delta = tip - actual
                    if math.hypot(delta.x, delta.y) > 0.02:
                        page.delete_annot(a)
                        a = make_annot({'callout': [tip + delta, edge + delta]})
                        check = actual_tip(a) - tip
                        if math.hypot(check.x, check.y) > 0.05:
                            raise ValueError('A PDF nyíl koordinátakorrekciója sikertelen.')
                # /Contents supports comments panels and plain-text accessibility.
                a.set_info(content=c.text)
            page.parent.xref_set_key(a.xref, COMMENT_KEY, pymupdf.get_pdf_str(
                json.dumps(dict(asdict(c), version=1), ensure_ascii=False)))
    finally:
        if rotation:
            page.set_rotation(rotation)


def comment_fits(comment, rotation):
    if comment.kind == 'note':
        return True
    r = pymupdf.Rect(comment.rect)
    w, h = (r.height, r.width) if rotation % 180 else (r.width, r.height)
    if w < 12 or h < 12:
        return False
    story = pymupdf.Story(_comment_html(comment), user_css=
        'body { margin: 0; ' + _comment_style(comment) + ' }')
    more, _ = story.place(pymupdf.Rect(0, 0, w - 6, h - 6))
    return not more


class CommentDialog(QDialog):
    def __init__(self, comment, rotation, parent=None):
        super().__init__(parent)
        self.comment = comment
        self.rotation = rotation
        self.setWindowTitle('Megjegyzés' if comment.kind == 'note' else 'Szövegdoboz')
        self.setMinimumWidth(360)
        self.text = QPlainTextEdit(comment.text, self)
        self.text.setPlaceholderText('Írd ide a megjegyzést…')
        self.text_color = QColor.fromRgbF(*comment.text_color)
        self.fill_color = QColor.fromRgbF(*(comment.fill_color or (1.0, 0.96, 0.75)))
        self.font = QDoubleSpinBox(self)
        self.font.setRange(5, 72)
        self.font.setDecimals(1)
        self.font.setValue(comment.font_size)
        self.font.setSuffix(' pt')
        self.opacity = QSpinBox(self)
        self.opacity.setRange(5, 100)
        self.opacity.setValue(round(comment.opacity * 100))
        self.opacity.setSuffix(' %')
        self.transparent = QCheckBox('Átlátszó háttér', self)
        self.transparent.setChecked(comment.fill_color is None)
        self.border = QCheckBox('Keret', self)
        self.border.setChecked(comment.border)
        self.border.setEnabled(comment.kind != 'callout')
        form = QFormLayout()
        form.addRow('Megjegyzés:', self.text)
        if comment.kind != 'note':
            form.addRow('Betűméret:', self.font)
            form.addRow('Betűszín:', self._color_button('text_color'))
        form.addRow('Ikon színe:' if comment.kind == 'note' else 'Háttérszín:', self._color_button('fill_color'))
        if comment.kind != 'note':
            form.addRow('', self.transparent)
            form.addRow('', self.border)
        form.addRow('Fedettség:', self.opacity)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, parent=self)
        buttons.accepted.connect(self._validate)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)
        self.text.setFocus()

    def _color_button(self, attr):
        button = QPushButton(self)
        def refresh():
            color = getattr(self, attr)
            button.setText(color.name())
            button.setStyleSheet('background-color: ' + color.name() + '; color: ' + ('white' if color.lightness() < 130 else 'black'))
        def choose():
            color = QColorDialog.getColor(getattr(self, attr), self, 'Szín')
            if color.isValid():
                setattr(self, attr, color)
                refresh()
        refresh()
        button.clicked.connect(choose)
        return button

    def _validate(self):
        text = self.text.toPlainText().strip()
        if not text:
            QMessageBox.warning(self, 'Üres megjegyzés', 'Adj meg egy szöveget!')
            return
        def rgb(c):
            return (c.redF(), c.greenF(), c.blueF())
        result = replace(self.comment, text=text, font_size=self.font.value(),
            text_color=rgb(self.text_color),
            fill_color=None if self.transparent.isChecked() and self.comment.kind != 'note' else rgb(self.fill_color),
            border=self.border.isChecked(), opacity=self.opacity.value() / 100)
        if not comment_fits(result, self.rotation):
            QMessageBox.warning(self, 'Kicsi szövegdoboz',
                'A szöveg nem fér el. Csökkentsd a betűméretet, rövidítsd a szöveget, vagy hozz létre nagyobb dobozt!')
            return
        self.comment = result
        self.accept()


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
            if not isinstance(stroke, InkStroke):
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
        self._undo = {}
        self._loaded_comments = set()
        self._tool = 'navigate'
        self._comment_selected = None
        self._comment_drag = None
        self._callout_tip = None
        self._comment_image = QImage()
        self._comment_defaults = {k: PDFComment(k, (0, 0, 100, 50), '') for k in COMMENT_TOOLS[:3]}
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
        self._comment_selected = None
        self._comment_drag = None
        self._callout_tip = None
        self._comment_image = QImage()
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
                self._page_rotation = page.rotation
                if key not in self._loaded_comments:
                    comments = read_comments(page)
                    if comments:
                        self._ink.setdefault(key, []).extend(comments)
                    self._loaded_comments.add(key)
            if self._page_rect.isEmpty():
                raise ValueError('Üres PDF-oldal.')
            self._source = source
            self._page_key = key
            self._scene.setSceneRect(self._page_rect)
            self.fit_page()
            self._render_timer.stop()
            self._render_page()
            self._comment_hint()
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
            remove_our_comments(page)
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
        self._render_comments()

    def _render_comments(self):
        # Render only the native annotation layer against a transparent page.
        # Never change sceneRect, scrollbars, or the source pixmap geometry.
        self._comment_image = QImage()
        comments = [c for c in self.current_strokes() if isinstance(c, PDFComment)]
        if self._source and comments and self._render_scale:
            try:
                w, h = self._page_rect.width(), self._page_rect.height()
                if self._page_rotation % 180:
                    w, h = h, w
                with pymupdf.open() as doc:
                    page = doc.new_page(width=w, height=h)
                    page.set_rotation(self._page_rotation)
                    write_comments(page, comments)
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(self._render_scale, self._render_scale),
                                          colorspace=pymupdf.csRGB, alpha=True)
                    self._comment_image = QImage(pix.samples, pix.width, pix.height, pix.stride,
                        QImage.Format.Format_RGBA8888_Premultiplied).copy()
            except Exception as exc:
                self.messageChanged.emit(f'Megjegyzés előnézeti hiba: {exc}')
        self.viewport().update()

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
        self._comment_drag = None
        self.viewport().update()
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
        elif self._drawing or self._tool in COMMENT_TOOLS:
            self.viewport().setCursor(Qt.CursorShape.CrossCursor)
        else:
            self.viewport().unsetCursor()

    def set_drawing(self, enabled):
        self.set_tool('ink' if enabled else 'navigate')

    def set_tool(self, tool):
        self.finish_stroke()
        self._comment_drag = None
        self._callout_tip = None
        self._comment_selected = None
        self._tool = tool
        self._drawing = tool == 'ink'
        self._highlighting = tool == 'highlight'
        self.setDragMode(QGraphicsView.DragMode.NoDrag if tool != 'navigate'
                         else QGraphicsView.DragMode.ScrollHandDrag)
        self._restore_cursor()
        self._comment_hint()
        self.inkChanged.emit()
        self.viewport().update()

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
            self._remember_undo()
            if stroke is not None and stroke.points:
                self._ink.setdefault(self._page_key, []).append(stroke)
            if markup is not None and markup.quads:
                self._ink.setdefault(self._page_key, []).append(markup)
        self.inkChanged.emit()
        self.viewport().update()

    def _remember_undo(self):
        if self._page_key is not None:
            history = self._undo.setdefault(self._page_key, [])
            history.append(list(self.current_strokes()))
            del history[:-100]

    def can_undo(self):
        return bool(self._undo.get(self._page_key))

    def undo_stroke(self):
        self.finish_stroke()
        history = self._undo.get(self._page_key, [])
        if history:
            self._ink[self._page_key] = history.pop()
            self._comment_selected = None
            self._comment_drag = None
            self._callout_tip = None
            self._render_comments()
            self.inkChanged.emit()
            self.viewport().update()

    def clear_marks(self):
        self.finish_stroke()
        if self.current_strokes():
            self._remember_undo()
            self._ink[self._page_key] = []
            self._comment_selected = None
            self._comment_drag = None
            self._callout_tip = None
            self._render_comments()
            self.inkChanged.emit()

    def forget_page(self, key):
        if key == self._page_key:
            self.finish_stroke()
            self._comment_selected = None
            self._comment_drag = None
            self._callout_tip = None
            self._comment_image = QImage()
        self._ink.pop(key, None)
        self._undo.pop(key, None)
        self._loaded_comments.discard(key)
        self.inkChanged.emit()
        self.viewport().update()

    def append_page(self, output, source, number, key):
        self.finish_stroke()
        output.insert_pdf(source, from_page=number, to_page=number)
        page = output[-1]
        if key in self._loaded_comments:
            remove_our_comments(page)
        strokes = self._ink.get(key, [])
        write_ink(page, strokes)
        write_comments(page, strokes)

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if not getattr(self, '_source', None):
            return
        strokes = self.current_strokes()
        if self._active_stroke is not None:
            strokes = [*strokes, self._active_stroke]
        if self._selection_markup is not None:
            strokes = [*strokes, self._selection_markup]
        painter.save()
        try:
            # Painting a foreground does not change item bounds or scrollbar ranges.
            painter.setClipRect(self._page_rect, Qt.ClipOperation.IntersectClip)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            for stroke in strokes:
                if not isinstance(stroke, InkStroke):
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
        self._draw_comment_layer(painter)

    def _comment_hint(self):
        hints = {
            'textbox': 'Húzz téglalapot az oldalon a szövegdobozhoz.',
            'note': 'Kattints az oldalon a megjegyzés helyére.',
            'callout': 'Kattints a nyíl hegyének helyére, majd húzd ki a szövegdobozt.',
            'edit_comment': 'Kattintás: kijelölés; húzás: mozgatás; jobb alsó sarok: méret; dupla kattintás: szerkesztés.'}
        self.messageChanged.emit(hints.get(self._tool, ''))

    def _scene_pos(self, viewport_pos, clamp=False):
        inverse, ok = self.viewportTransform().inverted()
        if not ok or not self._source:
            return None
        pt = inverse.map(QPointF(viewport_pos))
        if clamp:
            return QPointF(max(0, min(self._page_rect.width(), pt.x())),
                           max(0, min(self._page_rect.height(), pt.y())))
        return pt if self._page_rect.contains(pt) else None

    def _pdf_point(self, pt):
        p = pymupdf.Point(pt.x(), pt.y()) * self._derotation
        return (p.x, p.y)

    def _scene_point(self, pt):
        p = pymupdf.Point(pt) * self._rotation
        return QPointF(p.x, p.y)

    def _comment_rect(self, comment):
        r = pymupdf.Rect(comment.rect) * self._rotation
        return QRectF(r.x0, r.y0, r.width, r.height)

    def _pdf_rect(self, rect):
        r = pymupdf.Rect(rect.left(), rect.top(), rect.right(), rect.bottom()) * self._derotation
        return tuple(r)

    def _selected_comment(self):
        i = self._comment_selected
        strokes = self.current_strokes()
        return strokes[i] if i is not None and 0 <= i < len(strokes) and isinstance(strokes[i], PDFComment) else None

    def _comment_hit(self, pt):
        for i in range(len(self.current_strokes()) - 1, -1, -1):
            c = self.current_strokes()[i]
            if isinstance(c, PDFComment) and self._comment_rect(c).contains(pt):
                return i
        return None

    def _handle_hit(self, pt, target):
        return math.hypot(pt.x() - target.x(), pt.y() - target.y()) <= 10 / self._zoom

    def _draw_comment_layer(self, painter):
        painter.save()
        try:
            painter.setClipRect(self._page_rect, Qt.ClipOperation.IntersectClip)
            if not self._comment_image.isNull():
                painter.drawImage(self._page_rect, self._comment_image)
            if self._tool not in COMMENT_TOOLS:
                return
            pen = QPen(QColor('#2478d1'))
            pen.setCosmetic(True)
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            c = self._selected_comment()
            drag = self._comment_drag
            if drag is not None:
                painter.drawRect(drag['rect'])
                if drag.get('target') is not None:
                    painter.drawLine(drag['target'], drag['rect'].center())
            elif c is not None:
                r = self._comment_rect(c)
                painter.drawRect(r)
                if c.kind != 'note':
                    side = 8 / self._zoom
                    painter.setBrush(QColor('#ffffff'))
                    painter.drawRect(QRectF(r.right()-side/2, r.bottom()-side/2, side, side))
                    if c.target is not None:
                        p = self._scene_point(c.target)
                        painter.drawEllipse(p, side/2, side/2)
            if self._callout_tip is not None:
                painter.drawEllipse(self._callout_tip, 4/self._zoom, 4/self._zoom)
        finally:
            painter.restore()

    def _new_comment(self, kind, r, target=None):
        c = replace(self._comment_defaults[kind], rect=self._pdf_rect(r), text='',
                    target=self._pdf_point(target) if target is not None else None)
        dialog = CommentDialog(c, self._page_rotation, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._remember_undo()
            strokes = self._ink.setdefault(self._page_key, [])
            strokes.append(dialog.comment)
            self._comment_selected = len(strokes) - 1
            self._comment_defaults[kind] = replace(dialog.comment, text='')
            self._render_comments()
            self.inkChanged.emit()

    def edit_selected_comment(self):
        c = self._selected_comment()
        if c is None:
            return
        dialog = CommentDialog(c, self._page_rotation, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.comment != c:
            self._remember_undo()
            self.current_strokes()[self._comment_selected] = dialog.comment
            self._render_comments()
            self.inkChanged.emit()

    def delete_selected_comment(self):
        if self._selected_comment() is not None:
            self._remember_undo()
            self.current_strokes().pop(self._comment_selected)
            self._comment_selected = None
            self._comment_drag = None
            self._render_comments()
            self.inkChanged.emit()

    def _comment_press(self, pos):
        pt = self._scene_pos(pos)
        if pt is None:
            return
        # A pending arrow is followed by a box drag, even across another comment.
        if self._tool == 'callout' and self._callout_tip is not None:
            self._comment_selected = None
            self._comment_drag = dict(action='create', start=pt, rect=QRectF(pt, pt), target=self._callout_tip)
        else:
            c = self._selected_comment()
            action = None
            if c is not None and c.kind != 'note':
                if self._handle_hit(pt, self._comment_rect(c).bottomRight()):
                    action = 'resize'
                elif c.target is not None and self._handle_hit(pt, self._scene_point(c.target)):
                    action = 'target'
            if action is None:
                self._comment_selected = self._comment_hit(pt)
                c = self._selected_comment()
                if c is not None:
                    action = 'move'
            if c is not None and action is not None:
                r = self._comment_rect(c)
                self._comment_drag = dict(action=action, start=pt, original=r,
                    rect=QRectF(r), target=self._scene_point(c.target) if c.target is not None else None)
            elif self._tool == 'note':
                # A note's native icon occupies 20 PDF points. Keep it on the page.
                r = QRectF(min(pt.x(), max(0, self._page_rect.width()-20)),
                           min(pt.y(), max(0, self._page_rect.height()-20)), 20, 20)
                self._new_comment('note', r)
            elif self._tool == 'callout':
                self._callout_tip = pt
                self.messageChanged.emit('Most húzd ki a nyílhoz tartozó szövegdobozt.')
            elif self._tool == 'textbox':
                self._comment_drag = dict(action='create', start=pt, rect=QRectF(pt, pt), target=None)
        self.inkChanged.emit()
        self.viewport().update()

    def _comment_move(self, pos):
        d = self._comment_drag
        pt = self._scene_pos(pos, clamp=True)
        if d is None or pt is None:
            return
        if d['action'] == 'create':
            d['rect'] = QRectF(d['start'], pt).normalized()
        elif d['action'] == 'move':
            r = d['original'].translated(pt - d['start'])
            r.moveLeft(max(0, min(r.left(), self._page_rect.width()-r.width())))
            r.moveTop(max(0, min(r.top(), self._page_rect.height()-r.height())))
            d['rect'] = r
        elif d['action'] == 'resize':
            tl = d['original'].topLeft()
            pt = QPointF(max(tl.x()+12, pt.x()), max(tl.y()+12, pt.y()))
            pt = QPointF(min(pt.x(), self._page_rect.width()), min(pt.y(), self._page_rect.height()))
            d['rect'] = QRectF(tl, pt)
        else:
            d['target'] = pt
        self.viewport().update()

    def _comment_release(self, pos):
        if self._comment_drag is None:
            return
        self._comment_move(pos)
        d, self._comment_drag = self._comment_drag, None
        r, target = d['rect'], d.get('target')
        if d['action'] == 'create':
            if r.width() < 25 or r.height() < 16:
                self.messageChanged.emit('Húzz legalább 25 × 16 PDF-pont méretű dobozt.')
            elif target is not None and r.contains(target):
                self.messageChanged.emit('A nyíl hegye legyen a szövegdobozon kívül.')
            else:
                self._callout_tip = None
                self._new_comment(self._tool, r, target)
                self._comment_hint()
        else:
            c = self._selected_comment()
            if c is not None:
                updated = replace(c, rect=self._pdf_rect(r),
                                  target=self._pdf_point(target) if target is not None else None)
                if target is not None and r.contains(target):
                    self.messageChanged.emit('A nyíl hegye legyen a szövegdobozon kívül.')
                elif not comment_fits(updated, self._page_rotation):
                    self.messageChanged.emit('A szöveg nem férne el ebben a méretben; a doboz változatlan.')
                elif updated != c:
                    self._remember_undo()
                    self.current_strokes()[self._comment_selected] = updated
                    self._render_comments()
                    self.inkChanged.emit()
        self.viewport().update()

    def mouseDoubleClickEvent(self, event):
        if self._tool in COMMENT_TOOLS and event.button() == Qt.MouseButton.LeftButton:
            pt = self._scene_pos(event.position())
            if pt is not None:
                hit = self._comment_hit(pt)
                if hit is not None:
                    self._comment_selected = hit
                    self._comment_drag = None
                    self._callout_tip = None
                    self.edit_selected_comment()
                    self.inkChanged.emit()
                    self.viewport().update()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if self._tool in COMMENT_TOOLS:
            if event.key() == Qt.Key.Key_Escape:
                self._comment_drag = None
                self._callout_tip = None
                self._comment_selected = None
                self._comment_hint()
                self.inkChanged.emit()
                self.viewport().update()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Delete and self._selected_comment() is not None:
                self.delete_selected_comment()
                event.accept()
                return
        super().keyPressEvent(event)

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
        if self._tool in COMMENT_TOOLS and self._middle_pos is None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._comment_press(event.position())
                event.accept()
                return
            if event.button() == Qt.MouseButton.RightButton:
                self._comment_drag = None
                self._callout_tip = None
                self._comment_hint()
                self.viewport().update()
                event.accept()
                return
        if event.button() == Qt.MouseButton.MiddleButton:
            self.finish_stroke()
            self._comment_drag = None
            self.viewport().update()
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
        if self._tool in COMMENT_TOOLS and self._comment_drag is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._comment_move(event.position())
            else:
                self._comment_drag = None
                self.viewport().update()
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
        if self._tool in COMMENT_TOOLS and event.button() == Qt.MouseButton.LeftButton:
            self._comment_release(event.position())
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
        self.tool_box.addItem('Szövegdoboz', 'textbox')
        self.tool_box.addItem('Megjegyzésikon', 'note')
        self.tool_box.addItem('Nyilas szövegdoboz', 'callout')
        self.tool_box.addItem('Komment szerkesztése', 'edit_comment')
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
        comment_toolbar = QHBoxLayout()
        self.edit_comment_button = QPushButton('Komment szerkesztése', self)
        self.edit_comment_button.clicked.connect(self.view.edit_selected_comment)
        self.delete_comment_button = QPushButton('Komment törlése', self)
        self.delete_comment_button.clicked.connect(self.view.delete_selected_comment)
        comment_toolbar.addWidget(self.edit_comment_button)
        comment_toolbar.addWidget(self.delete_comment_button)
        comment_toolbar.addStretch(1)
        self.undo_shortcut = QShortcut(QKeySequence('Ctrl+Z'), self)
        self.undo_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.undo_shortcut.activated.connect(self.view.undo_stroke)
        self.view.inkChanged.connect(self._update_ink_controls)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(toolbar)
        layout.addLayout(ink_toolbar)
        layout.addLayout(history_toolbar)
        layout.addLayout(comment_toolbar)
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
        self.undo_button.setEnabled(available and self.view.can_undo())
        self.undo_shortcut.setEnabled(available and self.view.can_undo())
        self.clear_button.setEnabled(has_ink)
        comment_mode = available and self.view._tool in COMMENT_TOOLS
        selected = comment_mode and self.view._selected_comment() is not None
        self.edit_comment_button.setVisible(comment_mode)
        self.delete_comment_button.setVisible(comment_mode)
        self.edit_comment_button.setEnabled(selected)
        self.delete_comment_button.setEnabled(selected)

    def _clear_ink(self):
        self.view.finish_stroke()
        if self.view.current_strokes() and QMessageBox.question(
                self, 'Jelölések törlése', 'Törlöd az aktuális oldal új jelöléseit és a szerkeszthető kommentjeit?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self.view.clear_marks()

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
