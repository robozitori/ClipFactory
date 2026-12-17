"""Shared dark theme for every ClipFactory page and dialog."""

APP_STYLE = """
QWidget {
    background: transparent;
    color: #d8dde5;
    font-family: "Segoe UI Variable", "Segoe UI";
    font-size: 13px;
}
QMainWindow { background: #14171c; }
QDialog { background: #171b21; }

#Sidebar {
    background: #101318;
    border-right: 1px solid #252b34;
}
#BrandMark {
    background: #344c6b;
    color: #e5efff;
    border: 1px solid #496487;
    border-radius: 8px;
    font-size: 11px;
    font-weight: 750;
}
#Brand { color: #e3e8ef; font-size: 15px; font-weight: 650; }
#NavSection {
    background: transparent;
    color: #6f7987;
    font-size: 10px;
    font-weight: 700;
    padding: 5px 8px 3px 8px;
}
#NavButton {
    background: transparent;
    color: #9aa4b2;
    border: 1px solid transparent;
    border-left: 3px solid transparent;
    border-radius: 6px;
    text-align: left;
    min-height: 38px;
    padding: 0 10px;
    spacing: 10px;
}
#NavButton:hover { background: #1b2028; color: #e1e7ef; }
#NavButton:checked {
    background: #202a38;
    color: #e4edfb;
    border-color: #263446;
    border-left-color: #7c9dca;
    font-weight: 600;
}
#SidebarFooter {
    background: transparent;
    color: #626d7a;
    font-size: 10px;
    border-top: 1px solid #222831;
    padding-top: 12px;
}

#PageTitle { background: transparent; color: #e5e9ef; font-size: 21px; font-weight: 650; }
#HeaderDivider { background: #262c35; max-height: 1px; min-height: 1px; border: 0; }
#Muted { background: transparent; color: #8e98a6; font-size: 12px; }
#Eyebrow { background: transparent; color: #7f8b9a; font-size: 11px; font-weight: 700; }
#PanelTitle { background: transparent; color: #e0e6ee; font-size: 13px; font-weight: 620; }
#MetricValue { background: transparent; color: #e4eaf2; font-size: 27px; font-weight: 650; }
#MetricDot { background: transparent; color: #7392ba; font-size: 11px; }
#StatusDot { background: transparent; color: #70ad8a; font-size: 11px; }
#Panel {
    background: #191d23;
    border: 1px solid #2b313b;
    border-radius: 8px;
}

QPushButton {
    background: #222831;
    color: #d3dae4;
    border: 1px solid #333c48;
    border-radius: 6px;
    min-height: 36px;
    padding: 0 13px;
}
QPushButton:hover { background: #2a323d; border-color: #465363; color: #edf2f8; }
QPushButton:pressed { background: #1b2027; border-color: #3e4d60; }
QPushButton:focus { border: 1px solid #7192be; }
QPushButton:disabled { background: #1a1e24; color: #596370; border-color: #272d36; }
QPushButton[primary="true"] {
    background: #3c587d;
    color: #f0f5fc;
    border: 1px solid #4b6a93;
    font-weight: 620;
}
QPushButton[primary="true"]:hover { background: #486991; border-color: #6283ad; }
QPushButton[primary="true"]:pressed { background: #314968; }
QPushButton[danger="true"] { color: #e5a4a4; border-color: #624047; }
QPushButton[danger="true"]:hover { background: #38252a; border-color: #83515a; }

QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: #12161b;
    color: #d9dfe8;
    border: 1px solid #303844;
    border-radius: 6px;
    min-height: 36px;
    padding: 0 10px;
    selection-background-color: #456487;
    selection-color: #f4f7fb;
}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover { border-color: #414d5b; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border: 1px solid #6d8fb9; }
QLineEdit:read-only { color: #a1aab6; background: #171b21; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { color: #606a77; background: #171b20; }
QComboBox::drop-down { border: 0; width: 28px; }
QComboBox QAbstractItemView {
    background: #1b2027;
    color: #d9dfe8;
    border: 1px solid #35404d;
    selection-background-color: #30445e;
    outline: 0;
    padding: 4px;
}
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button { width: 18px; border: 0; }
QCheckBox { background: transparent; color: #c4ccd6; spacing: 9px; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #46515f; border-radius: 4px; background: #13171d; }
QCheckBox::indicator:hover { border-color: #718eaf; }
QCheckBox::indicator:checked { background: #52739d; border-color: #6e91bc; }
QCheckBox::indicator:disabled { background: #1c2128; border-color: #303844; }

QTableWidget {
    background: #15191f;
    alternate-background-color: #181d24;
    color: #cfd6df;
    border: 1px solid #2b323d;
    border-radius: 7px;
    gridline-color: #222832;
    outline: 0;
    selection-background-color: #2b3d54;
    selection-color: #f1f5fb;
}
QHeaderView { background: #191e25; }
QHeaderView::section {
    background: #191e25;
    color: #929dad;
    border: 0;
    border-bottom: 1px solid #303844;
    padding: 0 11px;
    min-height: 36px;
    font-size: 11px;
    font-weight: 650;
}
QTableWidget::item { padding: 6px 9px; border-bottom: 1px solid #222832; }
QTableWidget::item:hover { background: #202833; }
QTableWidget::item:selected { background: #2b3d54; }
QTableCornerButton::section { background: #191e25; border: 0; border-bottom: 1px solid #303844; }

QSlider::groove:horizontal { background: #303844; height: 4px; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #6286b4; border-radius: 2px; }
QSlider::add-page:horizontal { background: #303844; border-radius: 2px; }
QSlider::handle:horizontal { background: #a6c1e2; border: 2px solid #1b2634; width: 12px; height: 12px; margin: -5px 0; border-radius: 7px; }
QSlider::handle:horizontal:hover { background: #d5e4f7; }
QSlider:disabled::groove:horizontal, QSlider:disabled::add-page:horizontal { background: #252b34; }
QSlider:disabled::handle:horizontal { background: #535e6b; border-color: #252b34; }
QProgressBar {
    background: #11151a;
    border: 1px solid #2a323d;
    border-radius: 4px;
    min-height: 8px;
    max-height: 8px;
    text-visible: false;
}
QProgressBar::chunk { background: #688bb8; border-radius: 3px; }

QScrollArea { background: transparent; border: 0; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: #343d49; min-height: 28px; border-radius: 4px; }
QScrollBar::handle:vertical:hover { background: #4b596a; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: #343d49; min-width: 28px; border-radius: 4px; }
QScrollBar::handle:horizontal:hover { background: #4b596a; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }

QStatusBar { background: #11151a; color: #8792a0; border-top: 1px solid #252b34; min-height: 26px; }
QStatusBar::item { border: 0; }
QToolTip { background: #202630; color: #e1e7ef; border: 1px solid #3a4655; padding: 5px 8px; }
QMenu { background: #1b2027; color: #d5dce5; border: 1px solid #35404d; padding: 4px; }
QMenu::item { padding: 7px 24px 7px 10px; border-radius: 4px; }
QMenu::item:selected { background: #2b3d54; }
QMenu::separator { height: 1px; background: #303844; margin: 4px 7px; }
QMessageBox, QProgressDialog { background: #171b21; }
QMessageBox QLabel, QProgressDialog QLabel { background: transparent; color: #d8dde5; }
QTabWidget::pane { border: 1px solid #2b323d; border-radius: 6px; top: -1px; }
QTabBar::tab { background: transparent; color: #8994a2; padding: 9px 14px; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: #e0e8f3; border-bottom-color: #7698c2; }
QTabBar::tab:hover:!selected { color: #bec8d5; background: #1b2027; }
"""
