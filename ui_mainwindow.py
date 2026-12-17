# -*- coding: utf-8 -*-

################################################################################
## Form generated from reading UI file 'mainwindow.ui'
##
## Created by: Qt User Interface Compiler version 6.11.2
##
## WARNING! All changes made in this file will be lost when recompiling UI file!
################################################################################

from PySide6.QtCore import (QCoreApplication, QDate, QDateTime, QLocale,
    QMetaObject, QObject, QPoint, QRect,
    QSize, QTime, QUrl, Qt)
from PySide6.QtGui import (QAction, QBrush, QColor, QConicalGradient,
    QCursor, QFont, QFontDatabase, QGradient,
    QIcon, QImage, QKeySequence, QLinearGradient,
    QPainter, QPalette, QPixmap, QRadialGradient,
    QTransform)
from PySide6.QtWidgets import (QApplication, QLabel, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMenuBar, QSizePolicy,
    QStatusBar, QWidget)

class Ui_MainWindow(object):
    def setupUi(self, MainWindow):
        if not MainWindow.objectName():
            MainWindow.setObjectName(u"MainWindow")
        MainWindow.resize(800, 600)
        self.actionPDF_Hozzaadasa = QAction(MainWindow)
        self.actionPDF_Hozzaadasa.setObjectName(u"actionPDF_Hozzaadasa")
        self.actionMentes = QAction(MainWindow)
        self.actionMentes.setObjectName(u"actionMentes")
        self.actionKijeloltek_mentese = QAction(MainWindow)
        self.actionKijeloltek_mentese.setObjectName(u"actionKijeloltek_mentese")
        self.centralwidget = QWidget(MainWindow)
        self.centralwidget.setObjectName(u"centralwidget")
        self.listWidget = QListWidget(self.centralwidget)
        self.listWidget.setObjectName(u"listWidget")
        self.listWidget.setGeometry(QRect(11, 11, 256, 531))
        self.lblPreview = QLabel(self.centralwidget)
        self.lblPreview.setObjectName(u"lblPreview")
        self.lblPreview.setGeometry(QRect(350, 10, 361, 531))
        MainWindow.setCentralWidget(self.centralwidget)
        self.statusbar = QStatusBar(MainWindow)
        self.statusbar.setObjectName(u"statusbar")
        MainWindow.setStatusBar(self.statusbar)
        self.menubar = QMenuBar(MainWindow)
        self.menubar.setObjectName(u"menubar")
        self.menubar.setGeometry(QRect(0, 0, 800, 26))
        self.menuFile = QMenu(self.menubar)
        self.menuFile.setObjectName(u"menuFile")
        MainWindow.setMenuBar(self.menubar)

        self.menubar.addAction(self.menuFile.menuAction())
        self.menuFile.addAction(self.actionPDF_Hozzaadasa)
        self.menuFile.addAction(self.actionMentes)
        self.menuFile.addAction(self.actionKijeloltek_mentese)

        self.retranslateUi(MainWindow)

        QMetaObject.connectSlotsByName(MainWindow)
    # setupUi

    def retranslateUi(self, MainWindow):
        MainWindow.setWindowTitle(QCoreApplication.translate("MainWindow", u"MainWindow", None))
        self.actionPDF_Hozzaadasa.setText(QCoreApplication.translate("MainWindow", u"File hozz\u00e1ad\u00e1sa", None))
        self.actionMentes.setText(QCoreApplication.translate("MainWindow", u"Ment\u00e9s", None))
        self.actionKijeloltek_mentese.setText(QCoreApplication.translate("MainWindow", u"Kijel\u00f6ltek ment\u00e9se", None))
        self.lblPreview.setText("")
        self.menuFile.setTitle(QCoreApplication.translate("MainWindow", u"File", None))
    # retranslateUi

