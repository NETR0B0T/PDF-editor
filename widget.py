import sys
import os
import tempfile
from uuid import uuid4

import pymupdf
from pdf_preview import install_pdf_preview
import pythoncom
import win32com.client

from PySide6.QtWidgets import (
    QApplication, QFileDialog, QListWidgetItem, QAbstractItemView,
    QMessageBox, QInputDialog,
)
from PySide6.QtUiTools import QUiLoader
from PySide6.QtGui import QIcon, QPixmap, QImage, QShortcut, QKeySequence
from PySide6.QtCore import Qt, QSize, QThread, Signal, QObject, QEvent, QFile

# A list entry has its own identity, even when the same PDF page is loaded twice.
PAGE_ID_ROLE = int(Qt.ItemDataRole.UserRole) + 1


def get_resource_path(relative_path):
    """Works both in development and in a PyInstaller executable."""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath('.'), relative_path)


# 1. PDF / OFFICE LOADER
class PDFLoaderThread(QThread):
    page_loaded = Signal(QImage, str, int)

    def __init__(self, file_paths):
        super().__init__()
        self.file_paths = file_paths

    def run(self):
        pythoncom.CoInitialize()
        try:
            for file_path in self.file_paths:
                try:
                    process_path = file_path
                    ext = os.path.splitext(file_path)[1].lower()
                    if ext in ['.doc', '.docx', '.ppt', '.pptx']:
                        abs_input = os.path.abspath(file_path)
                        # Unique path: loading another Office file with the same
                        # name must not replace the PDF under an existing drawing.
                        temp_pdf = os.path.join(tempfile.gettempdir(),
                                                f'pdf_editor_{uuid4().hex}.pdf')
                        if ext in ['.doc', '.docx']:
                            word = win32com.client.Dispatch('Word.Application')
                            doc = word.Documents.Open(abs_input)
                            try:
                                doc.SaveAs(temp_pdf, FileFormat=17)
                            finally:
                                doc.Close()
                        else:
                            ppt = win32com.client.Dispatch('PowerPoint.Application')
                            presentation = ppt.Presentations.Open(abs_input, WithWindow=False)
                            try:
                                presentation.SaveAs(temp_pdf, 32)
                            finally:
                                presentation.Close()
                        process_path = temp_pdf
                    with pymupdf.open(process_path) as doc:
                        for page_num in range(len(doc)):
                            page = doc.load_page(page_num)
                            zoom = pymupdf.Matrix(0.2, 0.2)
                            pix = page.get_pixmap(matrix=zoom, colorspace=pymupdf.csRGB, alpha=False)
                            qimg = QImage(pix.samples, pix.width, pix.height, pix.stride,
                                          QImage.Format.Format_RGB888)
                            self.page_loaded.emit(qimg.copy(), process_path, page_num)
                except Exception as e:
                    print(f'Hiba a fájl feldolgozásakor: {file_path} - {e}')
        finally:
            pythoncom.CoUninitialize()


# 2. DRAG & DROP
class DropFilter(QObject):
    def __init__(self, load_callback):
        super().__init__()
        self.load_callback = load_callback

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.DragEnter:
            if event.mimeData().hasUrls():
                event.accept()
                return True
        elif event.type() == QEvent.Type.Drop:
            if event.mimeData().hasUrls():
                urls = event.mimeData().urls()
                allowed_exts = ('.pdf', '.doc', '.docx', '.ppt', '.pptx')
                valid_paths = [u.toLocalFile() for u in urls
                               if u.toLocalFile().lower().endswith(allowed_exts)]
                if valid_paths:
                    self.load_callback(valid_paths)
                    event.accept()
                    return True
        return super().eventFilter(watched, event)


# 3. MAIN APPLICATION
class PDFEditorApp:
    def __init__(self):
        loader = QUiLoader()
        ui_path = get_resource_path('mainwindow.ui')
        ui_file = QFile(ui_path)
        if not ui_file.open(QFile.ReadOnly):
            print(f'HIBA: Nem sikerült megnyitni a UI fájlt: {ui_path}')
            sys.exit(-1)
        self.window = loader.load(ui_file)
        ui_file.close()

        self.window.actionPDF_Hozzaadasa.triggered.connect(self.add_pdf_dialog)
        self.window.actionMentes.triggered.connect(self.save_pdf)
        tomorites_gomb = self.window.menuBar().addAction('Tömörítés')
        tomorites_gomb.triggered.connect(self.compress_and_save_pdf)
        sugo_gomb = self.window.menuBar().addAction('Súgó')
        sugo_gomb.triggered.connect(self.show_help)
        if hasattr(self.window, 'actionKijeloltek_mentese'):
            self.window.actionKijeloltek_mentese.triggered.connect(self.save_selected_pdf)
        self.window.listWidget.setIconSize(QSize(150, 200))
        self.window.listWidget.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.window.listWidget.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.delete_shortcut = QShortcut(QKeySequence(Qt.Key_Delete), self.window.listWidget)
        self.delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_shortcut.activated.connect(self.delete_pages)
        self.drop_filter = DropFilter(self.start_loading)
        self.window.listWidget.installEventFilter(self.drop_filter)
        self.active_threads = []
        self.preview = install_pdf_preview(self.window)
        self.window.listWidget.itemSelectionChanged.connect(self.update_preview)
        self.window.listWidget.currentItemChanged.connect(self.update_preview)

    def show(self):
        self.window.show()

    def update_preview(self, *_):
        selected = self.window.listWidget.selectedItems()
        if not selected:
            self.preview.clear_page()
            return
        item = self.window.listWidget.currentItem()
        if item is None or not item.isSelected():
            item = selected[0]
        file_path, page_num = item.data(Qt.UserRole)
        self.preview.set_page(file_path, page_num, item.data(PAGE_ID_ROLE))

    def delete_pages(self):
        for item in self.window.listWidget.selectedItems():
            self.preview.forget_page(item.data(PAGE_ID_ROLE))
            self.window.listWidget.takeItem(self.window.listWidget.row(item))
        self.update_preview()

    def add_pdf_dialog(self):
        file_paths, _ = QFileDialog.getOpenFileNames(
            self.window, 'Válassz fájl(oka)t', '',
            'Dokumentumok (*.pdf *.doc *.docx *.ppt *.pptx);;PDF fájlok (*.pdf);;Office fájlok (*.doc *.docx *.ppt *.pptx)'
        )
        if file_paths:
            self.start_loading(file_paths)

    def start_loading(self, file_paths):
        thread = PDFLoaderThread(file_paths)
        thread.page_loaded.connect(self.add_thumbnail_to_list)
        thread.finished.connect(lambda t=thread: self.active_threads.remove(t))
        self.active_threads.append(thread)
        thread.start()

    def add_thumbnail_to_list(self, qimg, file_path, page_num):
        icon = QIcon(QPixmap.fromImage(qimg))
        item = QListWidgetItem(icon, f'Oldal {page_num + 1}')
        item.setData(Qt.UserRole, (file_path, page_num))
        item.setData(PAGE_ID_ROLE, uuid4().hex)
        self.window.listWidget.addItem(item)

    def save_pdf(self):
        save_path, _ = QFileDialog.getSaveFileName(
            self.window, 'Mentés másként', '', 'PDF fájlok (*.pdf)'
        )
        if save_path:
            self._execute_save(save_path, only_selected=False)

    def save_selected_pdf(self):
        if not self.window.listWidget.selectedItems():
            return
        save_path, _ = QFileDialog.getSaveFileName(
            self.window, 'Kijelölt lapok mentése', '', 'PDF fájlok (*.pdf)'
        )
        if save_path:
            self._execute_save(save_path, only_selected=True)

    def compress_and_save_pdf(self):
        if self.window.listWidget.count() == 0:
            QMessageBox.warning(self.window, 'Üres lista', 'Előbb tölts be legalább egy PDF-et a tömörítéshez!')
            return
        szintek = [
            'Enyhe (veszteségmentes, csak felesleges adatok törlése)',
            'Közepes (120 DPI, jó minőség)',
            'Erős (kis fájlméret – 96 DPI, webes/e-mail küldéshez)',
        ]
        valasztas, ok = QInputDialog.getItem(
            self.window, 'PDF Tömörítés', 'Válaszd ki a tömörítés erősségét:', szintek, 1, False
        )
        if not ok:
            return
        save_path, _ = QFileDialog.getSaveFileName(
            self.window, 'Tömörített PDF mentése', '', 'PDF fájlok (*.pdf)'
        )
        if save_path:
            self._execute_save(save_path, only_selected=False, compression=szintek.index(valasztas))

    # All three save operations go through this path; no separate ink-free export.
    def _execute_save(self, save_path, only_selected, compression=None):
        widget = self.window.listWidget
        all_items = [widget.item(i) for i in range(widget.count())]
        items = [item for item in all_items if not only_selected or item.isSelected()]
        if not items:
            QMessageBox.warning(self.window, 'Üres lista', 'Nincs menthető oldal.')
            return
        if not save_path.lower().endswith('.pdf'):
            save_path += '.pdf'
        output_path = os.path.normcase(os.path.realpath(save_path))
        for item in all_items:
            source_path, _ = item.data(Qt.UserRole)
            if output_path == os.path.normcase(os.path.realpath(source_path)):
                QMessageBox.warning(self.window, 'Mentés másként',
                                    'A betöltött forrásfájlt ne írd felül. Válassz másik fájlnevet!')
                return
        new_doc = pymupdf.open()
        opened_docs = {}
        try:
            for item in items:
                source_path, page_num = item.data(Qt.UserRole)
                if source_path not in opened_docs:
                    opened_docs[source_path] = pymupdf.open(source_path)
                self.preview.append_page(new_doc, opened_docs[source_path], page_num,
                                         item.data(PAGE_ID_ROLE))
            if compression == 1:
                new_doc.rewrite_images(dpi_threshold=150, dpi_target=120, quality=70)
            elif compression == 2:
                new_doc.rewrite_images(dpi_threshold=100, dpi_target=96, quality=50)
            if compression is None:
                new_doc.save(save_path)
            else:
                new_doc.save(save_path, garbage=4, deflate=True, clean=True)
                size_mb = os.path.getsize(save_path) / (1024 * 1024)
                QMessageBox.information(self.window, 'Kész!',
                    f'A tömörített PDF sikeresen elmentve.\nVégső méret: {size_mb:.2f} MB')
        except Exception as e:
            QMessageBox.critical(self.window, 'Hiba', f'Hiba történt mentés közben:\n{e}')
        finally:
            new_doc.close()
            for doc in opened_docs.values():
                doc.close()

    def show_help(self):
        sugo_szoveg = (
            'Kompakt PDF Szerkesztő - Használati Útmutató\n\n'
            '• PDF, Word és PPT fájlok betöltése: Fájl menü vagy Drag & Drop.\n\n'
            '• Sorrend cseréje: Húzd a lapokat az új helyükre.\n\n'
            '• Lapok törlése: Jelöld ki a lapokat, majd Delete a listában.\n\n'
            '• Előnézet: Ctrl + egérgörgő a nagyításhoz, középső egérgomb a mozgatáshoz.\n\n'
            '• Rajzolás: Válaszd a Rajzolás módot, állítsd be a színt, vastagságot és fedettséget.\n\n'
            '• Szövegkiemelés: Válaszd a Szövegkiemelés módot, majd húzd a bal egérgombot '
            'a kijelölhető szövegen. Szkennelt oldalhoz használj áttetsző tollat. '
            'Ctrl+Z: utolsó jelölés visszavonása az aktuális oldalon.\n\n'
            '• Szövegdoboz: húzz egy téglalapot, majd írd be a megjegyzést. '
            'A Megjegyzésikon eszköznél kattints a helyére. A Nyilas szövegdoboz esetén '
            'először kattints a nyíl hegyének helyére, majd húzd ki a dobozt.\n\n'
            '• Komment szerkesztése: kattintással kijelölés, húzással mozgatás, a jobb alsó '
            'fogantyúval átméretezés, a nyíl hegyénél a célpont mozgatása. Dupla kattintás: '
            'szöveg és stílus módosítása. Delete: kijelölt komment törlése. '
            'Esc: kijelölés vagy folyamatban lévő nyíl megszakítása. Ctrl+Z: visszavonás.\n\n'
            '• Mentés: a teljes dokumentum vagy a kijelölt lapok mentése és tömörítése '
            'a rajzokat, szövegkiemeléseket és natív kommenteket is tartalmazza. '
            'A programmal készült kommentek mentés után újranyitva is szerkeszthetők. '
            'A forrásfájlok változatlanok maradnak.'
        )
        QMessageBox.information(self.window, 'Súgó és Funkciók', sugo_szoveg)


if __name__ == '__main__':
    app = QApplication(sys.argv)
    editor = PDFEditorApp()
    editor.show()
    sys.exit(app.exec())
