import logging
import json
from pathlib import Path

from PySide6.QtCore import Qt, QUrl, QSize, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QMainWindow, QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton,
    QStackedWidget, QFrame, QTableWidget, QTableWidgetItem, QFileDialog, QMessageBox, QLineEdit,
    QComboBox, QSpinBox, QDoubleSpinBox, QCheckBox, QGridLayout, QHeaderView, QStatusBar,
    QAbstractItemView, QSlider, QDialog, QFormLayout, QDialogButtonBox,
    QProgressDialog, QProgressBar, QInputDialog, QTableWidgetSelectionRange, QScrollArea,
    QAbstractScrollArea, QFontComboBox)

from app.core.paths import app_data_dir, default_folders, ensure_folders
from app.database.store import Store
from app.workers.video_import import VideoImportWorker
from app.workers.transcription import TranscriptionWorker
from app.services.word_alignment import align_existing_words
from app.workers.highlight_analysis import HighlightAnalysisWorker, OllamaStatusWorker
from app.services.transcription import MODEL_CHOICES, cuda_available
from app.services.highlight_analysis import CATEGORIES
from app.services.video_service import bundled_file, make_thumbnail
from app.ui.styles.icons import navigation_icon
from app.workers.clip_render import ClipRenderWorker, ClipBatchWorker
from app.workers.montage import AsmrPreparationWorker, MontageWorker, probe_media
from app.workers.montage_queue import MontageQueueWorker
from app.workers.alternate_montage import AlternateMontageQueueWorker
from app.workers.url_shorts import UrlVideoDownloadWorker, DirectShortsMontageWorker
from app.workers.youtube import YouTubeWorker
import uuid
import re
import os
from datetime import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

def label(text, object_name=None):
    w = QLabel(text)
    if object_name:
        w.setObjectName(object_name)
    return w


def panel(title=None):
    box = QFrame(); box.setObjectName("Panel")
    layout = QVBoxLayout(box); layout.setContentsMargins(16, 14, 16, 14); layout.setSpacing(11)
    if title:
        layout.addWidget(label(title, "PanelTitle"))
    return box, layout


def button(text, primary=False):
    b = QPushButton(text)
    if primary: b.setProperty("primary", "true")
    return b


class SortItem(QTableWidgetItem):
    def __lt__(self, other):
        return self.data(Qt.ItemDataRole.UserRole) < other.data(Qt.ItemDataRole.UserRole)


class VideoPlayerDialog(QDialog):
    """In-app Qt Multimedia player, including seek, volume and fullscreen controls."""
    def __init__(self, path: Path, parent=None, start_ms=0, auto_play=False,
                 window_title=None, caption=None):
        super().__init__(parent)
        self.setWindowTitle(window_title or path.name)
        self._media_shutdown = False
        self.resize(1000, 680)
        layout = QVBoxLayout(self)
        if caption:
            notice = label(caption, "Muted")
            notice.setWordWrap(True)
            layout.addWidget(notice)
        self.video = QVideoWidget(); self.video.setMinimumSize(640, 360)
        self.video.setStyleSheet("background:#090a0b")
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio); self.player.setVideoOutput(self.video)
        layout.addWidget(self.video, 1)
        controls = QHBoxLayout()
        self.play_button = button("▶ Воспроизвести", True); self.play_button.clicked.connect(self._toggle); controls.addWidget(self.play_button)
        self.seek = QSlider(Qt.Orientation.Horizontal); self.seek.setRange(0, 0); self.seek.sliderMoved.connect(self.player.setPosition); controls.addWidget(self.seek, 1)
        self.clock = label("00:00 / 00:00", "Muted"); controls.addWidget(self.clock)
        controls.addWidget(label("Громкость", "Muted")); self.volume = QSlider(Qt.Orientation.Horizontal); self.volume.setRange(0,100); self.volume.setValue(80); self.audio.setVolume(.8); self.volume.setFixedWidth(95); self.volume.valueChanged.connect(lambda v:self.audio.setVolume(v/100)); controls.addWidget(self.volume)
        fullscreen = button("На весь экран"); fullscreen.clicked.connect(lambda:self.showNormal() if self.isFullScreen() else self.showFullScreen()); controls.addWidget(fullscreen)
        layout.addLayout(controls)
        self.player.positionChanged.connect(self._position)
        self.player.durationChanged.connect(self._duration)
        self.player.playbackStateChanged.connect(lambda state:self.play_button.setText("❚❚ Пауза" if state == QMediaPlayer.PlaybackState.PlayingState else "▶ Воспроизвести"))
        self.player.errorOccurred.connect(self._error)
        self.initial_position_ms = max(0, int(start_ms))
        self.auto_play = auto_play
        self.player.durationChanged.connect(self._start_at_position)
        self.player.mediaStatusChanged.connect(self._start_at_position)
        self.player.setSource(QUrl.fromLocalFile(str(path.resolve())))

    def _start_at_position(self, _status_or_duration):
        # Qt Multimedia reports an initial duration of 0 while loading a source.
        # Seeking (and clearing the pending offset) at that point silently loses
        # the requested candidate timestamp. Wait until the local media is loaded
        # and has a usable duration; either signal can be the last one to arrive.
        if self.player.mediaStatus() not in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ) or self.player.duration() <= 0:
            return
        if self.initial_position_ms:
            self.player.setPosition(min(self.initial_position_ms, self.player.duration()))
            self.initial_position_ms = 0
        if self.auto_play:
            self.auto_play = False
            self.player.play()

    def _toggle(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState: self.player.pause()
        else: self.player.play()

    def _position(self, value):
        if not self.seek.isSliderDown(): self.seek.setValue(value)
        self.clock.setText(f"{self._time(value)} / {self._time(self.player.duration())}")

    def _duration(self, value):
        self.seek.setRange(0, value)
        self._position(self.player.position())

    def _error(self, error, text):
        if error != QMediaPlayer.Error.NoError and not self._media_shutdown:
            QMessageBox.warning(self, "Не удалось воспроизвести видео", text or "Этот кодек не поддерживается установленным медиадвижком.")

    def _shutdown_media(self):
        if self._media_shutdown:
            return
        self._media_shutdown = True
        try:
            self.player.stop()
            self.audio.setMuted(True)
            self.audio.setVolume(0.0)
            self.player.setSource(QUrl())
            self.player.setVideoOutput(None)
            self.player.setAudioOutput(None)
            self.player.deleteLater()
            self.audio.deleteLater()
        except RuntimeError:
            # Qt may already be destroying the dialog and its owned objects.
            pass

    def closeEvent(self, event):
        self._shutdown_media()
        super().closeEvent(event)

    def done(self, result):
        self._shutdown_media()
        super().done(result)

    @staticmethod
    def _time(ms):
        return f"{ms // 60000:02}:{(ms // 1000) % 60:02}"


class TranscriptDialog(QDialog):
    segmentActivated = Signal(float)

    def __init__(self, transcript, segments, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Транскрипция · {transcript['source_title']}")
        self.resize(980, 700)
        layout = QVBoxLayout(self)
        layout.addWidget(label(
            f"Модель: {transcript['model']} · Язык: {transcript['language']} · "
            f"Обработка: {transcript['processing_seconds']:.1f} сек · {transcript['created_at']}",
            "Muted",
        ))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по тексту транскрипции…")
        layout.addWidget(self.search)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Начало", "Конец", "Распознанный текст"])
        self.table.verticalHeader().hide(); self.table.setAlternatingRowColors(True); self.table.setShowGrid(False)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rows = []
        for segment in segments:
            self.rows.append((segment["start"], segment["end"], segment["text"]))
        self._populate(self.rows)
        self.search.textChanged.connect(self._filter)
        self.table.cellClicked.connect(self._activate_row)
        layout.addWidget(self.table, 1)
        layout.addWidget(label("Нажмите на сегмент, чтобы перейти к нему в видео.", "Muted"))

    def _populate(self, rows):
        self.table.setRowCount(len(rows))
        for index, (start, end, text) in enumerate(rows):
            self.table.setItem(index, 0, QTableWidgetItem(self._time(start)))
            self.table.setItem(index, 1, QTableWidgetItem(self._time(end)))
            self.table.setItem(index, 2, QTableWidgetItem(text))

    def _filter(self, text):
        query = text.casefold().strip()
        self._populate([row for row in self.rows if query in row[2].casefold()])

    def _activate_row(self, row, _column):
        item = self.table.item(row, 0)
        if item:
            self.segmentActivated.emit(self._parse_time(item.text()))

    @staticmethod
    def _time(seconds):
        ms = int(seconds * 1000)
        return f"{ms // 3600000:02}:{(ms // 60000) % 60:02}:{(ms // 1000) % 60:02}.{(ms % 1000) // 10:02}"

    @staticmethod
    def _parse_time(value):
        parts = value.split(":")
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])


class MainWindow(QMainWindow):
    sections = ["Главная", "Исходники", "Нарезки", "Монтаж", "Готовые видео", "Настройки", "Другие нарезки", "Автоматические Shorts", "YouTube", "YouTube-каналы"]

    def __init__(self):
        super().__init__()
        self.setWindowTitle("ClipFactory")
        self.setWindowIcon(QIcon(str(bundled_file("assets/icons/clipfactory.ico"))))
        self.resize(1380, 860); self.setMinimumSize(900, 600)
        self.folders = default_folders()
        self.channels_root = Path.home() / "Videos" / "ClipFactory" / "Channels"
        self.ollama_models = []
        self.analysis_worker = None
        self.ollama_status_worker = None
        self.clip_worker = None
        self.batch_clip_worker = None
        self.montage_worker = None
        self.montage_queue_worker = None
        self.alternate_montage_worker = None
        self.shorts_check_worker = None
        self.shorts_download_worker = None
        self.shorts_transcription_worker = None
        self.shorts_analysis_worker = None
        self.shorts_montage_worker = None
        self.youtube_worker = None
        self.shorts_pipeline = None
        self.word_timestamp_worker = None
        self.asmr_worker = None
        self._montage_action = None
        self._pipeline_source_id = None
        self.active_player = None
        self.store = Store(app_data_dir() / "clipfactory.sqlite3")
        with self.store.connect() as db:
            saved = {row["key"][7:]: Path(row["value"]) for row in db.execute("SELECT key,value FROM settings WHERE key LIKE 'folder_%'")}
        self.folders.update(saved)
        ensure_folders(self.folders)
        self.store.seed()
        self._recover_consumed_montage_sources()
        self.stack = QStackedWidget()
        root = QWidget(); row = QHBoxLayout(root); row.setContentsMargins(0, 0, 0, 0); row.setSpacing(0)
        row.addWidget(self._sidebar()); row.addWidget(self._content(), 1)
        self.setCentralWidget(root)
        self.status = QStatusBar(); self.setStatusBar(self.status)
        self.status.showMessage("Локальный проект · готов к работе")
        self.import_worker = None
        self._load_template()
        self._navigate(0)
        from PySide6.QtCore import QTimer
        QTimer.singleShot(350, self._refresh_ollama_models)

    def _sidebar(self):
        side = QFrame(); side.setObjectName("Sidebar"); side.setFixedWidth(216)
        l = QVBoxLayout(side); l.setContentsMargins(16, 20, 16, 14); l.setSpacing(5)
        brand = QHBoxLayout(); brand.setSpacing(10)
        mark = label("CF"); mark.setObjectName("BrandMark"); mark.setFixedSize(32, 32); mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        brand.addWidget(mark); brand.addWidget(label("ClipFactory", "Brand")); brand.addStretch()
        l.addLayout(brand); l.addSpacing(25)
        self.nav_buttons = []
        sections = (("БИБЛИОТЕКА", (0, 1, 2, 6)), ("ПРОИЗВОДСТВО", (3, 4, 7)), ("ПРИЛОЖЕНИЕ", (5, 8, 9)))
        icon_names = ("home", "sources", "clips", "montage", "finished", "settings", "clips", "montage", "finished", "finished")
        for heading, indices in sections:
            l.addWidget(label(heading, "NavSection"))
            for i in indices:
                b = QPushButton(self.sections[i]); b.setObjectName("NavButton"); b.setCheckable(True)
                b.setIcon(QIcon(navigation_icon(icon_names[i]))); b.setIconSize(QSize(18, 18))
                b.clicked.connect(lambda checked=False, n=i: self._navigate(n))
                self.nav_buttons.append((i, b)); l.addWidget(b)
            l.addSpacing(12)
        l.addStretch()
        l.addWidget(label("ЛОКАЛЬНОЕ ХРАНЕНИЕ", "SidebarFooter"))
        return side

    def _content(self):
        wrap = QWidget(); l = QVBoxLayout(wrap); l.setContentsMargins(30, 22, 30, 18); l.setSpacing(14)
        header = QHBoxLayout(); self.title = label("", "PageTitle"); header.addWidget(self.title); header.addStretch()
        self.header_action = button("＋  Добавить исходник", True); self.header_action.clicked.connect(self._import_video); header.addWidget(self.header_action)
        l.addLayout(header)
        divider = QFrame(); divider.setObjectName("HeaderDivider"); l.addWidget(divider)
        l.addWidget(self.stack, 1)
        self.pages = [self._home(), self._sources(), self._clips(), self._editing(),
                      self._finished(), self._settings(), self._alternate_clips(), self._url_shorts(), self._youtube(), self._youtube_channels()]
        self.page_scrolls = []
        for page in self.pages:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            scroll.setWidget(page)
            self.page_scrolls.append(scroll)
            self.stack.addWidget(scroll)
        return wrap

    def _navigate(self, idx):
        self._close_active_player()
        self.stack.setCurrentIndex(idx); self.title.setText(self.sections[idx])
        for page_index, b in self.nav_buttons: b.setChecked(page_index == idx)
        self.header_action.setVisible(idx in (0, 1))
        if idx in (0, 1): self.refresh_sources()
        if idx == 2: self.refresh_clips()
        if idx == 3: self._refresh_montage_clips()
        if idx == 4: self.refresh_finished()
        if idx == 0: self.refresh_home()
        if idx == 6: self._refresh_alternate_clips()
        if idx == 9: self.refresh_youtube_channels()
        if idx == 7: self._refresh_shorts_models()
        if idx == 8: self.refresh_youtube()

    def _save_ollama_model(self, value):
        value=value.strip()
        if value:
            self.store.set_setting("ollama_model",value)
            if hasattr(self,"analysis_model") and self.analysis_model.currentText()!=value:
                self.analysis_model.setCurrentText(value)

    def _refresh_ollama_models(self):
        if self.ollama_status_worker and self.ollama_status_worker.isRunning():
            return
        if hasattr(self,"ollama_check_button"): self.ollama_check_button.setEnabled(False)
        if hasattr(self,"refresh_ollama_button"): self.refresh_ollama_button.setEnabled(False)
        worker=OllamaStatusWorker(self)
        worker.result.connect(self._ollama_models_ready)
        worker.finished.connect(lambda:setattr(self,"ollama_status_worker",None))
        self.ollama_status_worker=worker
        worker.start()

    def _ollama_models_ready(self, models, message):
        self.ollama_models=list(models)
        names=[item.get("name") or item.get("model") for item in self.ollama_models]
        names=[name for name in names if name]
        for combo in (getattr(self,"ollama_model",None),getattr(self,"analysis_model",None),
                      getattr(self,"shorts_ollama_model",None)):
            if combo is None: continue
            current=combo.currentText().strip()
            combo.blockSignals(True); combo.clear(); combo.addItems(names)
            combo.setCurrentText(current or self.store.get_setting("ollama_model","qwen3:4b")); combo.blockSignals(False)
        if not names and "доступна" in message:
            message += ". Модели не установлены; выберите и установите нужную в Ollama вручную."
        for status in (getattr(self,"ollama_status",None),getattr(self,"clip_ollama_status",None),
                       getattr(self,"shorts_ollama_status",None)):
            if status is not None: status.setText(message)
        if hasattr(self,"ollama_check_button"): self.ollama_check_button.setEnabled(True)
        if hasattr(self,"refresh_ollama_button"): self.refresh_ollama_button.setEnabled(True)

    def _analysis_source_changed(self, *_):
        if not hasattr(self,"analysis_transcript"): return
        source_id=self.analysis_source.currentData()
        self.analysis_transcript.blockSignals(True); self.analysis_transcript.clear()
        if source_id is not None:
            for row in self.store.transcripts_for_source(int(source_id)):
                self.analysis_transcript.addItem(
                    f"{row['model']} · {row['created_at']} · {row['language']}", int(row["id"]),
                )
        self.analysis_transcript.blockSignals(False)
        self.analysis_transcript.setEnabled(self.analysis_transcript.count()>0)
        if hasattr(self,"transcript_status"):
            if self.analysis_transcript.count():
                self.transcript_status.setText("Сохранённая транскрипция будет выбрана автоматически.")
            else:
                self.transcript_status.setText("Транскрипции нет · Faster-Whisper запустится автоматически.")

    def _refresh_analysis_sources(self):
        if not hasattr(self,"analysis_source"): return
        previous=self.analysis_source.currentData()
        self.analysis_source.blockSignals(True); self.analysis_source.clear()
        sources=self.store.sources()
        for source in sources: self.analysis_source.addItem(source["title"],int(source["id"]))
        if previous is not None:
            index=self.analysis_source.findData(int(previous))
            if index>=0:self.analysis_source.setCurrentIndex(index)
        self.analysis_source.blockSignals(False)
        self._analysis_source_changed()

    def _home(self):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(0, 0, 0, 0); l.setSpacing(16)
        l.addWidget(label("ЛОКАЛЬНОЕ РАБОЧЕЕ ПРОСТРАНСТВО", "Eyebrow"))
        stats = QHBoxLayout()
        self.home_counts = {}
        for key, title, detail in [("sources", "Исходники", "Локальная библиотека"), ("clips", "Нарезки", "Физические MP4-файлы"), ("finished", "Готовые ролики", "Результаты монтажа")]:
            box, bl = panel(); head = QHBoxLayout(); head.addWidget(label(title)); head.addStretch(); head.addWidget(label("●", "MetricDot")); bl.addLayout(head)
            number = label("0", "MetricValue"); self.home_counts[key] = number; bl.addWidget(number); bl.addWidget(label(detail, "Muted")); stats.addWidget(box)
        l.addLayout(stats)
        lower = QHBoxLayout(); lower.setSpacing(14)
        quick, ql = panel("Быстрый старт")
        ql.addWidget(label("Добавьте исходник, затем запустите автоматический анализ и монтаж.", "Muted"))
        actions = QHBoxLayout(); add = button("Добавить исходник", True); add.clicked.connect(self._import_video); actions.addWidget(add)
        library = button("Открыть библиотеку клипов"); library.clicked.connect(lambda:self._navigate(2)); actions.addWidget(library); actions.addStretch(); ql.addLayout(actions)
        lower.addWidget(quick, 3)
        activity, al = panel("Рабочее состояние")
        status = QHBoxLayout(); status.addWidget(label("●", "StatusDot")); status.addWidget(label("Готово к работе")); status.addStretch(); al.addLayout(status)
        al.addWidget(label("Анализ и рендер выполняются локально на этом компьютере.", "Muted"))
        lower.addWidget(activity, 2); l.addLayout(lower); l.addStretch()
        return w

    def _sources(self):
        w = QWidget(); l = QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        top, tl = panel(); row = QHBoxLayout(); self.source_search=QLineEdit(); self.source_search.setPlaceholderText("Поиск по названию…"); self.source_search.textChanged.connect(self._filter_sources); row.addWidget(self.source_search,1)
        self.sort_sources=QComboBox(); self.sort_sources.addItem("Сначала новые", "date"); self.sort_sources.addItem("Длительность", "duration"); self.sort_sources.addItem("Размер файла", "size"); self.sort_sources.currentIndexChanged.connect(lambda:self.refresh_sources()); row.addWidget(self.sort_sources)
        pick=button("Выбрать видео", True); pick.clicked.connect(self._import_video); row.addWidget(pick); tl.addLayout(row); l.addWidget(top)
        self.source_table = QTableWidget(0,6); self.source_table.setHorizontalHeaderLabels(["Превью", "Название", "Длительность", "Разрешение", "FPS", "Размер"]); self.source_table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch); self.source_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Fixed); self.source_table.verticalHeader().hide(); self.source_table.setAlternatingRowColors(True); self.source_table.setShowGrid(False); self.source_table.setColumnWidth(0,110); self.source_table.setIconSize(QSize(96,54)); self.source_table.setMinimumHeight(260); self.source_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.source_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.source_table.setSortingEnabled(False); self.source_table.doubleClicked.connect(lambda:self._play_selected()); l.addWidget(self.source_table,1)
        l.addWidget(label("Двойной щелчок открывает встроенный плеер.","Muted"))
        actions=QHBoxLayout(); actions.setSpacing(8)
        for text, callback in [("Распознать речь",self._transcribe_selected),("Открыть транскрипцию",self._open_transcript),("Подробности",self._source_details),("Воспроизвести",self._play_selected)]:
            b=button(text, text=="Воспроизвести"); b.clicked.connect(callback); actions.addWidget(b)
        actions.addStretch(); l.addLayout(actions)
        actions=QHBoxLayout(); actions.setSpacing(8)
        for text, callback in [("Убрать из библиотеки",self._remove_source),("Удалить оригинал…",self._delete_original)]:
            b=button(text); b.clicked.connect(callback); actions.addWidget(b)
        openb=button("Папка References"); openb.clicked.connect(lambda:self._open_folder("References")); actions.addWidget(openb); actions.addStretch(); l.addLayout(actions)

        # Analysis is launched from the selected source; the Нарезки page itself
        # remains a library of real MP4 files only.
        pipeline,pl=panel("Автоматическая нарезка")
        self.analysis_source=QComboBox(); self.analysis_source.currentIndexChanged.connect(self._analysis_source_changed)
        self.analysis_source.hide()
        self.analysis_transcript=QComboBox(); self.analysis_transcript.hide()
        pl.addWidget(self.analysis_source); pl.addWidget(self.analysis_transcript)
        channel_line=QHBoxLayout();channel_line.addWidget(label("Канал назначения", "Muted"));self.analysis_channel=QComboBox();self.analysis_channel.addItem("— выберите канал —", "")
        for channel in self.store.youtube_channels():self.analysis_channel.addItem(f"{channel['name']} · {channel['channel_id']}",channel["channel_id"])
        channel_line.addWidget(self.analysis_channel,1);pl.addLayout(channel_line)
        self.transcript_status=label("Выберите исходник: сохранённая транскрипция будет использована автоматически, иначе запустится Faster-Whisper.","Muted")
        pl.addWidget(self.transcript_status)
        model_row=QHBoxLayout(); model_row.addWidget(label("Модель Ollama"))
        self.analysis_model=QComboBox(); self.analysis_model.setEditable(True); self.analysis_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.analysis_model.setCurrentText(self.store.get_setting("ollama_model","qwen3:4b"))
        self.analysis_model.currentTextChanged.connect(lambda value:self.store.set_setting("ollama_model",value.strip()))
        model_row.addWidget(self.analysis_model,1)
        self.refresh_ollama_button=button("Обновить список моделей"); self.refresh_ollama_button.clicked.connect(self._refresh_ollama_models); model_row.addWidget(self.refresh_ollama_button)
        self.analyze_button=button("Нарезать видео",True); self.analyze_button.clicked.connect(self._analyze_transcript); model_row.addWidget(self.analyze_button)
        pl.addLayout(model_row)
        self.clip_ollama_status=label("Проверка локальной Ollama…","Muted"); pl.addWidget(self.clip_ollama_status)
        l.addWidget(pipeline)
        return w

    def _clips(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        l.addWidget(label("Физические MP4-файлы из папки Clips. История анализа хранится отдельно.","Muted"))
        filters=QHBoxLayout(); self.physical_clip_search=QLineEdit(); self.physical_clip_search.setPlaceholderText("Поиск по клипу или исходнику…"); self.physical_clip_search.textChanged.connect(self.refresh_clips); filters.addWidget(self.physical_clip_search,1)
        self.physical_category_filter=QComboBox(); self.physical_category_filter.addItem("Все категории","")
        for category in CATEGORIES:self.physical_category_filter.addItem(category,category)
        self.physical_category_filter.currentIndexChanged.connect(self.refresh_clips); filters.addWidget(self.physical_category_filter)
        self.physical_clip_sort=QComboBox(); self.physical_clip_sort.addItem("Сначала новые","date"); self.physical_clip_sort.addItem("Сначала высокий балл","score"); self.physical_clip_sort.currentIndexChanged.connect(self.refresh_clips); filters.addWidget(self.physical_clip_sort); l.addLayout(filters)
        self.physical_clip_table=QTableWidget(0,8); self.physical_clip_table.setHorizontalHeaderLabels(["Превью","Название","Длительность","Категория","Оценка Ollama","Таймкод исходника","Исходник","Создан"]); self.physical_clip_table.verticalHeader().hide(); self.physical_clip_table.setAlternatingRowColors(True); self.physical_clip_table.setShowGrid(False)
        header=self.physical_clip_table.horizontalHeader(); header.setSectionResizeMode(0,QHeaderView.ResizeMode.Fixed); self.physical_clip_table.setColumnWidth(0,120); self.physical_clip_table.setIconSize(QSize(100,56)); header.setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch); header.setSectionResizeMode(6,QHeaderView.ResizeMode.Stretch)
        self.physical_clip_table.setMinimumHeight(420); self.physical_clip_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.physical_clip_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.physical_clip_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection); self.physical_clip_table.doubleClicked.connect(lambda *_:self._play_physical_clip()); l.addWidget(self.physical_clip_table,1)
        self.physical_clip_status=label("","Muted"); l.addWidget(self.physical_clip_status)
        actions=QHBoxLayout()
        for text,callback in [("Воспроизвести клип",self._play_physical_clip),("Открыть расположение",self._open_physical_clip_folder),("Удалить клип…",self._delete_physical_clip)]:
            b=button(text,text=="Воспроизвести клип"); b.clicked.connect(callback); actions.addWidget(b)
        actions.addStretch(); l.addLayout(actions)
        return w

    def _url_shorts(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        intro,il=panel("Локальная обработка видео по ссылке")
        note=label("Загрузка → Faster-Whisper → Ollama → отбор и дедупликация → монтаж готовых Shorts. Нарезки напрямую передаются FFmpeg по таймкодам; промежуточные MP4 не создаются.","Muted")
        note.setWordWrap(True); il.addWidget(note)
        self.shorts_url=QLineEdit(); self.shorts_url.setPlaceholderText("Вставьте ссылку на отдельное видео…")
        il.addWidget(self.shorts_url)
        channel_row=QHBoxLayout();channel_row.addWidget(label("Канал назначения", "Muted"));self.shorts_channel=QComboBox();self.shorts_channel.addItem("— выберите канал —", "")
        for channel in self.store.youtube_channels():self.shorts_channel.addItem(f"{channel['name']} · {channel['channel_id']}",channel["channel_id"])
        channel_row.addWidget(self.shorts_channel,1);il.addLayout(channel_row)
        options=QGridLayout(); options.setHorizontalSpacing(12); options.setVerticalSpacing(8)
        self.shorts_whisper_model=QComboBox(); self.shorts_whisper_model.addItems(MODEL_CHOICES)
        saved_whisper=self.store.get_setting("shorts_whisper_model",self.store.get_setting("whisper_model","small"))
        self.shorts_whisper_model.setCurrentText(saved_whisper if saved_whisper in MODEL_CHOICES else "small")
        self.shorts_ollama_model=QComboBox(); self.shorts_ollama_model.addItems([str(item.get("name") or item.get("model")) for item in self.ollama_models])
        saved_ollama=self.store.get_setting("shorts_ollama_model",self.store.get_setting("ollama_model","qwen3:4b"))
        self.shorts_ollama_model.setCurrentText(saved_ollama)
        self.shorts_score_threshold=QSpinBox(); self.shorts_score_threshold.setRange(1,10); self.shorts_score_threshold.setValue(int(self.store.get_setting("shorts_score_threshold",6)))
        self.shorts_score_threshold.setToolTip("Кандидаты с итоговой оценкой ниже порога не попадут в монтаж.")
        self.shorts_caption_font=QFontComboBox(); self.shorts_caption_font.setCurrentFont(__import__("PySide6.QtGui",fromlist=["QFont"]).QFont(self.store.get_setting("shorts_caption_font","Arial")))
        self.shorts_caption_size=QSpinBox(); self.shorts_caption_size.setRange(28,96); self.shorts_caption_size.setValue(int(self.store.get_setting("shorts_caption_size",58)))
        self.shorts_caption_position=QSpinBox(); self.shorts_caption_position.setRange(80,1840); self.shorts_caption_position.setValue(int(self.store.get_setting("shorts_caption_position",1450)))
        self.shorts_caption_position.setSuffix(" px")
        self.shorts_caption_color=QComboBox(); self.shorts_caption_color.addItem("Жёлтый","yellow"); self.shorts_caption_color.addItem("Красный","red"); self.shorts_caption_color.addItem("Зелёный","green")
        self.shorts_caption_color.setCurrentIndex(max(0,self.shorts_caption_color.findData(self.store.get_setting("shorts_caption_color","yellow"))))
        controls=[("Faster-Whisper",self.shorts_whisper_model),("Модель Ollama",self.shorts_ollama_model),
                  ("Минимальная оценка",self.shorts_score_threshold),("Шрифт",self.shorts_caption_font),
                  ("Размер титров",self.shorts_caption_size),("Положение по вертикали",self.shorts_caption_position),
                  ("Цвет выделения",self.shorts_caption_color)]
        for index,(title,control) in enumerate(controls):
            row=index//4; col=(index%4)*2
            options.addWidget(label(title,"Muted"),row,col); options.addWidget(control,row,col+1)
        il.addLayout(options)
        model_row=QHBoxLayout(); self.shorts_ollama_status=label("Проверка локальной Ollama при запуске…","Muted"); model_row.addWidget(self.shorts_ollama_status,1)
        self.shorts_refresh_models=button("Проверить Ollama"); self.shorts_refresh_models.clicked.connect(self._refresh_ollama_models); model_row.addWidget(self.shorts_refresh_models)
        il.addLayout(model_row)
        runrow=QHBoxLayout(); self.shorts_start_button=button("Скачать, найти моменты и создать Shorts",True); self.shorts_start_button.clicked.connect(self._start_url_shorts); runrow.addWidget(self.shorts_start_button)
        self.shorts_cancel_button=button("Отменить"); self.shorts_cancel_button.setEnabled(False); self.shorts_cancel_button.clicked.connect(self._cancel_shorts_pipeline); runrow.addWidget(self.shorts_cancel_button); runrow.addStretch(); il.addLayout(runrow)
        l.addWidget(intro)
        status,sl=panel("Ход обработки")
        self.shorts_progress_bar=QProgressBar(); self.shorts_progress_bar.setRange(0,100); self.shorts_progress_bar.setValue(0); self.shorts_progress_bar.setEnabled(False); sl.addWidget(self.shorts_progress_bar)
        self.shorts_progress_status=label("Ожидает ссылку","Muted"); self.shorts_progress_status.setWordWrap(True); sl.addWidget(self.shorts_progress_status)
        l.addWidget(status)
        l.addWidget(label("Готовые ролики сохраняются в папке Finished выбранного канала и в библиотеке «Готовые видео». Перед каждым запуском приложение спросит подтверждение и удалит только результаты прошлых запусков этого конвейера. Исходники, остальные готовые видео и история анализа сохраняются.","Muted"))
        l.addStretch()
        return w

    def _refresh_shorts_models(self):
        if self.ollama_models:
            names=[str(item.get("name") or item.get("model")) for item in self.ollama_models]
            current=self.shorts_ollama_model.currentText() or self.store.get_setting("shorts_ollama_model",self.store.get_setting("ollama_model","qwen3:4b"))
            self.shorts_ollama_model.blockSignals(True); self.shorts_ollama_model.clear(); self.shorts_ollama_model.addItems(names); self.shorts_ollama_model.setCurrentText(current); self.shorts_ollama_model.blockSignals(False)
            self.shorts_ollama_status.setText(f"Ollama доступна · моделей: {len(names)}")
        else:
            self.shorts_ollama_status.setText("Список Ollama пока не загружен; будет проверен перед запуском.")

    def _start_url_shorts(self):
        if self.shorts_pipeline:
            return
        url=self.shorts_url.text().strip()
        if not url.startswith(("https://","http://")):
            QMessageBox.warning(self,"Нужна ссылка на видео","Вставьте полную ссылку, начинающуюся с http:// или https://."); return
        if self.shorts_whisper_model.currentText() not in MODEL_CHOICES:
            QMessageBox.warning(self,"Выберите Faster-Whisper","Выберите доступную модель распознавания."); return
        channel_id=str(self.shorts_channel.currentData() or "")
        channel=self.store.youtube_channel(channel_id) if channel_id else None
        if not channel or not channel["authorized"]:
            QMessageBox.warning(self,"Канал не подключён","Перед запуском выберите и авторизуйте канал назначения в разделе «YouTube-каналы».");return
        try:profile=json.loads(channel["brand_profile_json"] or "{}")
        except Exception:profile={}
        task_id=uuid.uuid4().hex
        settings={"whisper":self.shorts_whisper_model.currentText(),"ollama":self.shorts_ollama_model.currentText(),
            "threshold":self.shorts_score_threshold.value(),"captions":True,"montage":self._montage_settings()}
        self.store.create_processing_task(task_id,channel_id,url,profile,settings)
        self.shorts_pipeline={"id":task_id,"url":url,"channel_id":channel_id,"profile":profile,"channel_folder":channel["folder_path"],"analysis_error":"","candidates":0,"selected":0,"skipped":0}
        self.shorts_start_button.setEnabled(False); self.shorts_cancel_button.setEnabled(True); self.shorts_refresh_models.setEnabled(False)
        self._shorts_progress("Проверка локальной Ollama и выбранной модели…",None)
        worker=OllamaStatusWorker(self); worker.result.connect(lambda models,message,pid=self.shorts_pipeline["id"]:self._shorts_ollama_checked(pid,models,message))
        worker.finished.connect(lambda current=worker:setattr(self,"shorts_check_worker",None) if self.shorts_check_worker is current else None)
        self.shorts_check_worker=worker; worker.start()

    def _shorts_ollama_checked(self,pipeline_id,models,message):
        if not self.shorts_pipeline or self.shorts_pipeline["id"]!=pipeline_id:return
        self.ollama_models=list(models)
        names=[str(item.get("name") or item.get("model")) for item in models]
        current=self.shorts_ollama_model.currentText()
        self.shorts_ollama_model.blockSignals(True); self.shorts_ollama_model.clear(); self.shorts_ollama_model.addItems(names); self.shorts_ollama_model.setCurrentText(current); self.shorts_ollama_model.blockSignals(False)
        self.shorts_ollama_status.setText(message)
        selected=self.shorts_ollama_model.currentText().strip()
        if not names or selected not in names:
            detail=message if not names else f"Модель «{selected or 'не выбрана'}» не установлена в Ollama. Установите нужную модель и нажмите «Проверить Ollama»."
            self._finish_shorts_pipeline(error=f"Локальная Ollama недоступна: {detail}")
            return
        channel_id=self.shorts_pipeline["channel_id"]
        old=[dict(row) for row in self.store.pipeline_finished_videos()
             if row["channel_id"]==channel_id or (self.store.youtube_channel(channel_id)["name"]=="ZONIQ" and not row["channel_id"])]
        if old:
            result=QMessageBox.question(self,"Очистить результаты прошлого запуска?",
                f"Перед новым запуском будут удалены {len(old)} готовых MP4, созданных только этим конвейером, и соответствующие записи библиотеки.\n\n"
                "Исходники, обычные готовые видео, модели и история анализа останутся.\n\nПродолжить?",
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
            if result!=QMessageBox.StandardButton.Yes:
                self._finish_shorts_pipeline(cancelled=True); return
        try:
            self._clear_previous_shorts(old,channel_id)
        except Exception as exc:
            self._finish_shorts_pipeline(error=f"Не удалось безопасно очистить прошлые результаты; новая загрузка не запущена. {exc}")
            return
        self.store.set_setting("shorts_whisper_model",self.shorts_whisper_model.currentText())
        self.store.set_setting("shorts_ollama_model",selected)
        self.store.set_setting("ollama_model",selected)
        self.store.set_setting("shorts_score_threshold",self.shorts_score_threshold.value())
        self.store.set_setting("shorts_caption_font",self.shorts_caption_font.currentFont().family())
        self.store.set_setting("shorts_caption_size",self.shorts_caption_size.value())
        self.store.set_setting("shorts_caption_position",self.shorts_caption_position.value())
        self.store.set_setting("shorts_caption_color",self.shorts_caption_color.currentData())
        self._begin_url_download()

    def _clear_previous_shorts(self,rows,channel_id):
        channel=self.store.youtube_channel(channel_id)
        roots=[Path(channel["folder_path"]).resolve()] if channel and channel["folder_path"] else []
        if channel and channel["name"]=="ZONIQ":roots.append(Path(self.folders["Finished"]).resolve())
        for row in rows:
            path=Path(row["path"]).resolve()
            if not any(path.is_relative_to(root) for root in roots):
                raise RuntimeError(f"Запись #{row['id']} указывает за пределы Finished канала; файл не тронут: {path}")
            if path.suffix.lower()!=".mp4":raise RuntimeError(f"Запись #{row['id']} не является MP4; файл не тронут.")
            if path.exists():
                if not path.is_file():raise RuntimeError(f"Целевой путь не является файлом: {path}")
                path.unlink()
            self.store.delete_pipeline_finished_video(int(row["id"]),str(row["pipeline_id"]))
        self.refresh_finished(); self.refresh_home()

    def _begin_url_download(self):
        pipeline=self.shorts_pipeline
        if not pipeline:return
        root=Path(self.folders["References"])/"URL Sources"
        worker=UrlVideoDownloadWorker(pipeline["url"],root,self.store.path,pipeline["id"])
        worker.progress.connect(self._shorts_download_progress)
        worker.completed.connect(self._shorts_download_complete)
        worker.failed.connect(lambda message:self._finish_shorts_pipeline(error=f"Ошибка загрузки: {message}"))
        worker.cancelled.connect(lambda:self._finish_shorts_pipeline(cancelled=True))
        worker.finished.connect(lambda current=worker:setattr(self,"shorts_download_worker",None) if self.shorts_download_worker is current else None)
        self.shorts_download_worker=worker; self._shorts_progress("Загрузка видео",None); worker.start()

    def _shorts_progress(self,message,value=None):
        self.shorts_progress_status.setText(message)
        self.shorts_progress_bar.setEnabled(value is not None)
        if value is None:self.shorts_progress_bar.setRange(0,0)
        else:self.shorts_progress_bar.setRange(0,100); self.shorts_progress_bar.setValue(max(0,min(100,int(value))))

    def _shorts_download_progress(self,data):
        status={"downloading":"Загрузка","finished":"Проверка загруженного видео","starting":"Подготовка загрузки"}.get(data.get("status"),"Загрузка")
        percent=data.get("percent")
        details=(f"{status}: {data.get('title','Видео')}\n"
                 f"Получено {data.get('downloaded','—')} из {data.get('total','—')} · "
                 f"скорость {data.get('speed','—')} · осталось {data.get('eta','—')}")
        self._shorts_progress(details,percent if percent is not None and percent>=0 else None)

    def _shorts_download_complete(self,source):
        if not self.shorts_pipeline:return
        self.store.set_source_channel(int(source["id"]),self.shorts_pipeline["channel_id"])
        self.store.update_processing_task(self.shorts_pipeline["id"],source_id=int(source["id"]),status="Распознавание речи")
        source=dict(source); source["channel_id"]=self.shorts_pipeline["channel_id"]
        self.shorts_pipeline["source"]=dict(source); self.refresh_sources(); self.refresh_home()
        model=self.shorts_whisper_model.currentText(); preference=self.whisper_device.currentData() if hasattr(self,"whisper_device") else "auto"
        worker=TranscriptionWorker(Path(source["path"]),model,preference,word_timestamps=True)
        worker.progress.connect(lambda value,message:self._shorts_progress(f"Распознавание речи · {message}",value))
        worker.completed.connect(lambda segments,elapsed,language,device:self._shorts_transcription_complete(source,model,segments,elapsed,language,device))
        worker.failed.connect(lambda message:self._finish_shorts_pipeline(error=f"Faster-Whisper: {message}"))
        worker.cancelled.connect(lambda:self._finish_shorts_pipeline(cancelled=True))
        worker.finished.connect(lambda current=worker:setattr(self,"shorts_transcription_worker",None) if self.shorts_transcription_worker is current else None)
        self.shorts_transcription_worker=worker; self._shorts_progress(f"Распознавание речи · Faster-Whisper {model}",0); worker.start()

    def _shorts_transcription_complete(self,source,model,segments,elapsed,language,device):
        try:
            transcript_id=self.store.save_transcript(int(source["id"]),source["title"],source["path"],model,language,elapsed,segments)
            self.shorts_pipeline["transcript_id"]=transcript_id
            transcript,stored_segments=self.store.transcript(transcript_id)
            run_id=self.store.create_analysis_run(int(source["id"]),transcript_id,source["title"],source["path"],self.shorts_ollama_model.currentText(),0,
                self.shorts_pipeline["channel_id"],self.shorts_pipeline["url"],self.shorts_pipeline["profile"],
                {"threshold":self.shorts_score_threshold.value(),"subtitles":True},self.shorts_pipeline["id"])
            self.shorts_pipeline["run_id"]=run_id
            self.store.update_processing_task(self.shorts_pipeline["id"],status="Анализ Ollama")
            worker=HighlightAnalysisWorker(self.store.path,dict(source),dict(transcript),[dict(row) for row in stored_segments],
                self.shorts_ollama_model.currentText(),self.ollama_context.value() if hasattr(self,"ollama_context") else 6000,
                self.ollama_overlap.value() if hasattr(self,"ollama_overlap") else 30,run_id,
                expand_short_context=True)
            worker.progress.connect(lambda value,message:self._shorts_progress(f"Анализ Ollama · {message}",value))
            worker.completed.connect(lambda rid,count,seconds:self._shorts_analysis_complete(rid,count,seconds))
            worker.failed.connect(lambda message,rid,count,seconds:self._shorts_analysis_failed(message,rid,count,seconds))
            worker.cancelled.connect(lambda rid,count,seconds:self._shorts_analysis_cancelled())
            worker.finished.connect(lambda current=worker:setattr(self,"shorts_analysis_worker",None) if self.shorts_analysis_worker is current else None)
            self.shorts_analysis_worker=worker; self._shorts_progress(f"Анализ содержания · {self.shorts_ollama_model.currentText()}",0); worker.start()
        except Exception as exc:
            log.exception("Could not save URL pipeline transcript or start analysis")
            self._finish_shorts_pipeline(error=f"Не удалось сохранить транскрипцию или запустить анализ: {exc}")

    def _shorts_analysis_complete(self,run_id,count,seconds):
        self.shorts_pipeline["candidates"]=int(count); self._shorts_start_direct_montage(run_id)

    def _shorts_analysis_failed(self,message,run_id,count,seconds):
        self.shorts_pipeline["analysis_error"]=str(message)
        self.shorts_pipeline["candidates"]=int(count)
        rows=[dict(row) for row in self.store.analysis_candidates(int(run_id))]
        if rows:self._shorts_start_direct_montage(run_id)
        else:self._finish_shorts_pipeline(error=f"Ollama не завершила анализ: {message}")

    def _shorts_analysis_cancelled(self):
        self._finish_shorts_pipeline(cancelled=True)

    def _shorts_select_candidates(self,candidates,source_duration,threshold):
        chosen=[]; skipped=0
        # Keep the strongest duplicate and make ties stable across runs.
        candidates=sorted(candidates,key=lambda row:(-int(row["score"]),float(row["start_time"]),int(row.get("id",0))))
        for candidate in candidates:
            start,end=float(candidate["start_time"]),float(candidate["end_time"]); duration=end-start
            if int(candidate["score"])<threshold or not (0<=start<end<=source_duration+.05) or not (20<=duration<=60):
                skipped+=1; continue
            # Ollama's second pass checks surrounding ±18 seconds. Here we retain
            # only candidates anchored to real transcript segments and deduplicate
            # overlapping or substantially shared moments, keeping the best score.
            if not any(float(s["end"])>start and float(s["start"])<end for s in self.shorts_pipeline["segments"]):
                skipped+=1; continue
            duplicate=False
            for existing in chosen:
                overlap=max(0.0,min(end,float(existing["end_time"]))-max(start,float(existing["start_time"])))
                union=max(end,float(existing["end_time"]))-min(start,float(existing["start_time"]))
                if overlap/min(duration,float(existing["duration"]))>=.35 or (union>0 and overlap/union>=.25):
                    duplicate=True; break
            if duplicate:skipped+=1
            else:chosen.append(candidate)
        return chosen,skipped

    def _shorts_start_direct_montage(self,run_id):
        pipeline=self.shorts_pipeline
        if not pipeline:return
        source=pipeline["source"]; candidates=[dict(row) for row in self.store.analysis_candidates(int(run_id))]
        transcript_id=int(pipeline["transcript_id"])
        segments,words=self.store.transcript_segments_and_words(transcript_id)
        pipeline["segments"]=segments
        threshold=self.shorts_score_threshold.value()
        selected,skipped=self._shorts_select_candidates(candidates,float(source["duration"]),threshold)
        pipeline["selected"]=len(selected); pipeline["skipped"]=skipped
        if not selected:
            self._finish_shorts_pipeline()
            return
        settings=self._montage_settings(); settings["subtitles"]=True; settings["subtitle_size"]=self.shorts_caption_size.value()-1
        caption_settings={"font":self.shorts_caption_font.currentFont().family(),
                          "highlight_color":self.shorts_caption_color.currentData(),
                          "position_y":self.shorts_caption_position.value()}
        worker=DirectShortsMontageWorker(self.store.path,dict(source),transcript_id,selected,segments,words,
            Path(pipeline["channel_folder"]),Path(self.asmr_dir.text()).resolve(),Path(self.banner_path.text()).resolve(),
            settings,pipeline["id"],caption_settings,pipeline["channel_id"])
        self.store.update_processing_task(pipeline["id"],status="Монтаж")
        worker.progress.connect(self._shorts_montage_progress)
        worker.completed.connect(self._shorts_montage_complete)
        worker.finished.connect(lambda current=worker:setattr(self,"shorts_montage_worker",None) if self.shorts_montage_worker is current else None)
        self.shorts_montage_worker=worker; self._shorts_progress(f"Монтаж · 0 из {len(selected)} роликов",0); worker.start()

    def _shorts_montage_progress(self,done,total,title,pct,message):
        overall=int((done*100+max(0,min(100,pct)))/max(1,total))
        self._shorts_progress(f"Монтаж · {min(done+1,total)} из {total} · {title}\n{message}",overall)

    def _shorts_montage_complete(self,summary):
        if not self.shorts_pipeline:return
        self.shorts_pipeline["created"]=int(summary["created"]); self.shorts_pipeline["failed"]=int(summary["failed"])
        self.shorts_pipeline["cancelled"]=bool(summary["cancelled"])
        self.refresh_finished(); self.refresh_home()
        self._finish_shorts_pipeline()

    def _cancel_shorts_pipeline(self):
        if not self.shorts_pipeline:return
        for worker in (self.shorts_check_worker,self.shorts_download_worker,self.shorts_transcription_worker,
                       self.shorts_analysis_worker,self.shorts_montage_worker):
            if worker and worker.isRunning() and hasattr(worker,"cancel"):
                worker.cancel(); break
        self._shorts_progress("Отмена после безопасной остановки текущего шага…",None)

    def _finish_shorts_pipeline(self,error="",cancelled=False):
        pipeline=self.shorts_pipeline
        self.shorts_pipeline=None
        if pipeline:
            state="Ошибка" if error else ("Отменена" if cancelled or pipeline.get("cancelled") else "Завершена")
            self.store.update_processing_task(pipeline["id"],status=state,error=error)
        self.shorts_start_button.setEnabled(True); self.shorts_cancel_button.setEnabled(False); self.shorts_refresh_models.setEnabled(True)
        self.refresh_finished(); self.refresh_home()
        if error:
            self._shorts_progress("Обработка завершилась с ошибкой. Загруженный исходник и уже сохранённые результаты оставлены.",None)
            QMessageBox.warning(self,"Автоматические Shorts",error)
            return
        if cancelled or (pipeline and pipeline.get("cancelled")):
            self._shorts_progress("Обработка отменена; завершённые готовые ролики сохранены.",None)
            QMessageBox.information(self,"Обработка отменена","Незавершённый результат не добавлен в библиотеку. Уже созданные MP4 и загруженный исходник сохранены.")
            return
        created=int((pipeline or {}).get("created",0)); failed=int((pipeline or {}).get("failed",0))
        found=int((pipeline or {}).get("candidates",0)); selected=int((pipeline or {}).get("selected",0)); skipped=int((pipeline or {}).get("skipped",0))
        analysis_error=(pipeline or {}).get("analysis_error","")
        self._shorts_progress(f"Завершено · создано {created}, ошибок монтажа {failed}",100)
        message=(f"Найдено уникальных моментов: {found}\nПорог оценки: {self.shorts_score_threshold.value()}/10\n"
                 f"Передано в монтаж: {selected}\nСоздано готовых видео: {created}\nПропущено по оценке/границам/дубликатам: {skipped}\nОшибок монтажа: {failed}")
        if analysis_error:message+=f"\n\nАнализ был частичным: {analysis_error}"
        QMessageBox.information(self,"Результат автоматических Shorts",message)

    def _alternate_clips(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        l.addWidget(label("Для видео, подготовленных вне автоматической нарезки ClipFactory. При запуске сначала удаляется водяной знак и финальная заставка, затем выполняется обычный монтаж без дополнительных субтитров.","Muted"))
        info,il=panel("Папка входящих нарезок")
        il.addWidget(label(str(self.folders["Clips"]),"Muted"))
        channel_row=QHBoxLayout();channel_row.addWidget(label("Канал назначения", "Muted"));self.alternate_channel=QComboBox();self.alternate_channel.addItem("— выберите канал —", "")
        for channel in self.store.youtube_channels():self.alternate_channel.addItem(f"{channel['name']} · {channel['channel_id']}",channel["channel_id"])
        channel_row.addWidget(self.alternate_channel,1);il.addLayout(channel_row)
        row=QHBoxLayout()
        self.alternate_refresh_button=button("Обновить список из Clips"); self.alternate_refresh_button.clicked.connect(self._refresh_alternate_clips); row.addWidget(self.alternate_refresh_button)
        self.alternate_open_source_button=button("Открыть Clips"); self.alternate_open_source_button.clicked.connect(lambda:self._open_folder("Clips")); row.addWidget(self.alternate_open_source_button)
        row.addStretch(); il.addLayout(row); l.addWidget(info)
        self.alternate_clip_table=QTableWidget(0,4)
        self.alternate_clip_table.setHorizontalHeaderLabels(["Превью","Название","Длительность","Статус"])
        self.alternate_clip_table.verticalHeader().hide(); self.alternate_clip_table.setAlternatingRowColors(True); self.alternate_clip_table.setShowGrid(False)
        header=self.alternate_clip_table.horizontalHeader(); header.setSectionResizeMode(0,QHeaderView.ResizeMode.Fixed); self.alternate_clip_table.setColumnWidth(0,120); self.alternate_clip_table.setIconSize(QSize(100,56)); header.setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch); header.setSectionResizeMode(3,QHeaderView.ResizeMode.Stretch)
        self.alternate_clip_table.setMinimumHeight(360); self.alternate_clip_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.alternate_clip_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.alternate_clip_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection); self.alternate_clip_table.doubleClicked.connect(lambda *_:self._play_alternate_clip()); l.addWidget(self.alternate_clip_table,1)
        self.alternate_clip_status=label("","Muted"); self.alternate_clip_status.setWordWrap(True); l.addWidget(self.alternate_clip_status)
        self.alternate_montage_progress=QProgressBar(); self.alternate_montage_progress.setRange(0,100); self.alternate_montage_progress.setValue(0); self.alternate_montage_progress.setTextVisible(False); self.alternate_montage_progress.setEnabled(False); l.addWidget(self.alternate_montage_progress)
        self.alternate_montage_status=label("Выберите канал перед монтажом. Готовые ролики сохраняются в его папке Finished; оригиналы сохраняются.","Muted"); self.alternate_montage_status.setWordWrap(True); l.addWidget(self.alternate_montage_status)
        actions=QHBoxLayout()
        self.alternate_play_button=button("Открыть выбранное видео"); self.alternate_play_button.clicked.connect(self._play_alternate_clip); actions.addWidget(self.alternate_play_button)
        self.alternate_location_button=button("Открыть расположение"); self.alternate_location_button.clicked.connect(self._open_alternate_clip_folder); actions.addWidget(self.alternate_location_button)
        actions.addStretch()
        self.alternate_start_button=button("Убрать водяные знаки и смонтировать",True); self.alternate_start_button.clicked.connect(self._start_alternate_montage_queue); actions.addWidget(self.alternate_start_button)
        self.alternate_cancel_button=button("Отменить"); self.alternate_cancel_button.setEnabled(False); self.alternate_cancel_button.clicked.connect(self._cancel_alternate_montage); actions.addWidget(self.alternate_cancel_button)
        l.addLayout(actions)
        return w

    def _refresh_alternate_clips(self):
        if not hasattr(self,"alternate_clip_table"): return
        clips_root=Path(self.folders["Clips"])
        clips_root.mkdir(parents=True,exist_ok=True)
        registered={os.path.normcase(os.path.abspath(str(path))) for path in self.store.paths_of_registered_physical_clips()}
        for path in sorted(clips_root.glob("*.mp4"),key=lambda p:p.name.casefold()):
            normalized=os.path.normcase(os.path.abspath(str(path)))
            if normalized in registered: continue
            try:
                info=probe_media(path)
                self.store.register_alternate_clip(path,float(info["duration"]))
            except Exception as exc:
                try:
                    clip_id=self.store.register_alternate_clip(path,0.0)
                    self.store.update_alternate_clip(clip_id,status="Ошибка",error=str(exc))
                except Exception:
                    log.exception("Could not register alternate clip %s",path)
        rows=[dict(row) for row in self.store.alternate_clips()]
        missing=0
        for row in rows:
            if row["status"]=="Готово" and not Path(row["finished_path"]).is_file():
                self.store.update_alternate_clip(int(row["id"]),status="Ожидает монтажа",error="Готовый MP4 не найден; его можно создать повторно.")
                row["status"]="Ожидает монтажа"
            if not Path(row["source_path"]).is_file(): missing+=1
        self.alternate_clip_table.setRowCount(len(rows))
        for index,row in enumerate(rows):
            source=Path(row["source_path"])
            preview_path=Path(row["prepared_path"]) if row["prepared_path"] and Path(row["prepared_path"]).is_file() else source
            icon=QTableWidgetItem(); icon.setData(Qt.ItemDataRole.UserRole,int(row["id"]))
            if preview_path.is_file() and float(row["duration"] or 0)>0:
                try:
                    thumb=make_thumbnail(preview_path,float(row["duration"]))
                    icon.setIcon(QIcon(str(thumb)))
                except Exception as exc: log.warning("Alternate thumbnail unavailable for %s: %s",preview_path,exc); icon.setText("—")
            else: icon.setText("—")
            self.alternate_clip_table.setItem(index,0,icon); self.alternate_clip_table.setRowHeight(index,68)
            title=QTableWidgetItem(str(row["title"])); title.setData(Qt.ItemDataRole.UserRole,int(row["id"])); title.setToolTip(str(row["source_path"]))
            duration=QTableWidgetItem(f"{float(row['duration']):.2f} сек" if float(row["duration"] or 0)>0 else "—")
            status=QTableWidgetItem(str(row["status"])); status.setToolTip(str(row["error"] or row["finished_path"] or row["prepared_path"] or row["source_path"]))
            self.alternate_clip_table.setItem(index,1,title); self.alternate_clip_table.setItem(index,2,duration); self.alternate_clip_table.setItem(index,3,status)
        pending=sum(row["status"]!="Готово" for row in rows if Path(row["source_path"]).is_file())
        self.alternate_clip_status.setText(f"В библиотеке: {len(rows)} · ожидают монтажа: {pending}"+(f" · исходники не найдены: {missing}" if missing else ""))

    def _selected_alternate_clip(self):
        row=self.alternate_clip_table.currentRow()
        if row<0 or not self.alternate_clip_table.item(row,1):
            self.status.showMessage("Сначала выберите видео из списка",3000); return None
        clip_id=int(self.alternate_clip_table.item(row,1).data(Qt.ItemDataRole.UserRole))
        clip=self.store.alternate_clip(clip_id)
        return dict(clip) if clip else None

    def _play_alternate_clip(self):
        clip=self._selected_alternate_clip()
        if not clip:return
        path=Path(clip["prepared_path"]) if clip["prepared_path"] and Path(clip["prepared_path"]).is_file() else Path(clip["source_path"])
        if not path.is_file():
            QMessageBox.warning(self,"Видео не найдено",f"Файл недоступен:\n{path}");return
        self._open_video_player(path,auto_play=True,window_title=f"Другая нарезка · {clip['title']}",
                                caption="Оригинал или очищенная версия до монтажа.")

    def _open_alternate_clip_folder(self):
        clip=self._selected_alternate_clip()
        if not clip:return
        path=Path(clip["source_path"])
        if not path.parent.is_dir():
            QMessageBox.warning(self,"Папка недоступна",f"Папка не найдена:\n{path.parent}");return
        try:os.startfile(str(path.parent))
        except OSError as exc:QMessageBox.warning(self,"Не удалось открыть папку",str(exc))

    def _start_alternate_montage_queue(self):
        if self.alternate_montage_worker and self.alternate_montage_worker.isRunning():
            QMessageBox.information(self,"Очередь уже выполняется","Дождитесь завершения текущей обработки.");return
        if self.montage_queue_worker and self.montage_queue_worker.isRunning():
            QMessageBox.information(self,"Очередь уже выполняется","Дождитесь завершения обычного монтажа.");return
        if self.montage_worker and self.montage_worker.isRunning():
            QMessageBox.information(self,"Монтаж уже выполняется","Дождитесь завершения текущего монтажа.");return
        self._refresh_alternate_clips()
        banner=Path(self.banner_path.text()).resolve(); asmr=Path(self.asmr_dir.text()).resolve()
        if not banner.is_file():
            QMessageBox.warning(self,"Баннер не найден",f"Файл баннера недоступен:\n{banner}");return
        if not asmr.is_dir():
            QMessageBox.warning(self,"Папка ASMR не найдена",f"Папка недоступна:\n{asmr}");return
        rows=[dict(row) for row in self.store.alternate_clips()]
        jobs=[]
        channel_id=str(self.alternate_channel.currentData() or "")
        channel=self.store.youtube_channel(channel_id) if channel_id else None
        if not channel or not channel["authorized"]:
            QMessageBox.warning(self,"Канал не авторизован","Выберите авторизованный YouTube-канал в поле «Канал назначения» перед монтажом.");return
        for row in rows:
            if not Path(row["source_path"]).is_file():continue
            if row.get("channel_id") and row["channel_id"]!=channel_id:continue
            finished=Path(row["finished_path"]) if row["finished_path"] else None
            if row["status"]=="Готово" and finished and finished.is_file():continue
            self.store.update_alternate_clip(int(row["id"]),channel_id=channel_id)
            row["channel_id"]=channel_id
            jobs.append(row)
        if not jobs:
            QMessageBox.information(self,"Другие нарезки","Нет ожидающих обработки видео.");return
        settings=self._montage_settings(); settings["subtitles"]=False
        try:self._save_template()
        except Exception:log.exception("Could not save template before alternate montage")
        finished_folder=Path(channel["folder_path"]) if channel["folder_path"] else self.channels_root/channel["name"]
        finished_folder.mkdir(parents=True,exist_ok=True)
        worker=AlternateMontageQueueWorker(self.store.path,jobs,Path(self.folders["AlternateClips"])/"Prepared",
            finished_folder,asmr,banner,settings)
        worker.progress.connect(self._alternate_montage_progress)
        worker.item_finished.connect(self._alternate_montage_item_finished)
        worker.completed.connect(self._alternate_montage_completed)
        worker.finished.connect(lambda current=worker:setattr(self,"alternate_montage_worker",None) if self.alternate_montage_worker is current else None)
        self.alternate_montage_worker=worker
        self.alternate_start_button.setEnabled(False); self.alternate_refresh_button.setEnabled(False)
        self.alternate_cancel_button.setEnabled(True); self.alternate_montage_progress.setEnabled(True); self.alternate_montage_progress.setValue(0)
        self.alternate_montage_status.setText(f"Подготовка и монтаж без субтитров · 0 из {len(jobs)}")
        worker.start()

    def _alternate_montage_progress(self,done,total,title,pct,message):
        self.alternate_montage_progress.setValue(min(100,int((done*100+max(0,min(100,pct)))/max(1,total))))
        self.alternate_montage_status.setText(f"{done+1} из {total} · {title}\n{message}")

    def _alternate_montage_item_finished(self,clip_id,message,success):
        self.status.showMessage(message,5000)

    def _alternate_montage_completed(self,summary):
        self.alternate_start_button.setEnabled(True); self.alternate_refresh_button.setEnabled(True)
        self.alternate_cancel_button.setEnabled(False); self.alternate_montage_progress.setEnabled(False)
        self.alternate_montage_progress.setValue(100 if not summary["cancelled"] else self.alternate_montage_progress.value())
        self.alternate_montage_status.setText("Обработка отменена; завершённые MP4 сохранены." if summary["cancelled"] else "Очередь очистки и монтажа завершена.")
        self._refresh_alternate_clips(); self.refresh_finished(); self.refresh_home()
        details=[f"Смонтировано: {summary['mounted']}",f"Ошибок: {summary['failed']}",f"Уже было готово: {summary['already_mounted']}"]
        if summary["cancelled"]:details.append("Очередь отменена; оригиналы и завершённые результаты сохранены.")
        errors=[str(item.get("error")) for item in summary["results"] if item.get("status")=="error" and item.get("error")]
        if errors:details.extend(["",*errors[:8]])
        QMessageBox.information(self,"Обработка других нарезок","\n".join(details))

    def _cancel_alternate_montage(self):
        worker=self.alternate_montage_worker
        if worker and worker.isRunning():
            self.alternate_cancel_button.setEnabled(False); self.alternate_montage_status.setText("Отмена после остановки текущего шага…")
            worker.cancel()

    def _editing(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        l.addWidget(label("Соберите вертикальный ролик из выбранной нарезки, случайного беззвучного ASMR-видео и сохранённой транскрипции.","Muted"))
        source,sl=panel("1 · Выберите клип из библиотеки «Нарезки»")
        row=QHBoxLayout(); self.montage_clip=QComboBox(); self.montage_clip.setMinimumWidth(420); self.montage_clip.currentIndexChanged.connect(self._montage_clip_changed); row.addWidget(self.montage_clip,1)
        refresh=button("Обновить библиотеку"); refresh.clicked.connect(self._refresh_montage_clips); row.addWidget(refresh); sl.addLayout(row)
        self.montage_clip_info=label("Выберите физический MP4.","Muted"); self.montage_clip_info.setWordWrap(True); sl.addWidget(self.montage_clip_info)
        l.addWidget(source)
        controls=QGridLayout(); controls.setSpacing(12)
        asmr,al=panel("2 · Видео ASMR")
        self.asmr_dir=QLineEdit(self.store.get_setting("montage_asmr_dir",str(self.folders["Backgrounds"]))); self.asmr_dir.setReadOnly(True); al.addWidget(self.asmr_dir)
        ar=QHBoxLayout(); prep=button("Подготовить ASMR · удалить звук",True); prep.clicked.connect(self._prepare_asmr); ar.addWidget(prep)
        open_asmr=button("Открыть папку"); open_asmr.clicked.connect(lambda:self._open_path(Path(self.asmr_dir.text()))); ar.addWidget(open_asmr); al.addLayout(ar); controls.addWidget(asmr,0,0)
        banner,bl=panel("3 · Баннер с оригинальным звуком")
        self.banner_path=label(self.store.get_setting("montage_banner_path",""),"Muted"); self.banner_path.setWordWrap(True); bl.addWidget(self.banner_path)
        choose=button("Выбрать видео баннера"); choose.clicked.connect(self._choose_banner); bl.addWidget(choose); controls.addWidget(banner,0,1)
        l.addLayout(controls)
        options,ol=panel("Компоновка и субтитры")
        line=QHBoxLayout(); line.addWidget(label("Высота верхней части")); self.top_share=QSlider(Qt.Orientation.Horizontal); self.top_share.setRange(30,70); self.top_share.setValue(50); self.top_share.valueChanged.connect(lambda v:self.top_share_value.setText(f"{v}%")); line.addWidget(self.top_share,1); self.top_share_value=label("50%","Muted"); line.addWidget(self.top_share_value); self.subs=QCheckBox("Субтитры"); self.subs.setChecked(True); line.addWidget(self.subs); ol.addLayout(line)
        line=QHBoxLayout(); line.addWidget(label("Размер шрифта")); self.subtitle_font=QSpinBox(); self.subtitle_font.setRange(22,64); self.subtitle_font.setValue(42); line.addWidget(self.subtitle_font); line.addWidget(label("Обводка")); self.subtitle_outline=QSpinBox(); self.subtitle_outline.setRange(2,10); self.subtitle_outline.setValue(4); line.addWidget(self.subtitle_outline); line.addWidget(label("Смещение субтитров от границы, px")); self.subtitle_position=QSpinBox(); self.subtitle_position.setRange(-240,240); self.subtitle_position.setValue(0); line.addWidget(self.subtitle_position); line.addStretch(); ol.addLayout(line)
        l.addWidget(options)
        self.montage_progress=QProgressBar(); self.montage_progress.setRange(0,100); self.montage_progress.setValue(0); self.montage_progress.setTextVisible(False); self.montage_progress.setEnabled(False); l.addWidget(self.montage_progress)
        self.montage_status=label("Готово к монтажу.","Muted"); self.montage_status.setWordWrap(True); l.addWidget(self.montage_status)
        saved_asmr=self.store.get_setting("asmr_preparation_last_run")
        if saved_asmr:
            try:
                state=json.loads(saved_asmr)
                self.montage_status.setText(f"Последняя подготовка ASMR: обработано {state.get('processed',0)}, без звука уже было {state.get('already_silent',0)}; перед монтажом дорожки проверяются заново.")
            except (ValueError,TypeError):pass
        actions=QHBoxLayout(); self.preview_button=button("Предпросмотр монтажа"); self.preview_button.clicked.connect(lambda:self._start_montage(preview=True)); actions.addWidget(self.preview_button)
        self.export_button=button("Смонтировать и сохранить",True); self.export_button.clicked.connect(lambda:self._start_montage(preview=False)); actions.addWidget(self.export_button)
        self.batch_montage_button=button("Смонтировать"); self.batch_montage_button.clicked.connect(self._start_montage_queue); actions.addWidget(self.batch_montage_button)
        self.cancel_montage_button=button("Отменить"); self.cancel_montage_button.setEnabled(False); self.cancel_montage_button.clicked.connect(self._cancel_montage); actions.addWidget(self.cancel_montage_button)
        actions.addStretch(); open_finished=button("Папка Finished"); open_finished.clicked.connect(lambda:self._open_folder("Finished")); actions.addWidget(open_finished); save=button("Сохранить настройки"); save.clicked.connect(self._save_template); actions.addWidget(save); l.addLayout(actions); l.addStretch()
        self._refresh_montage_clips()
        return w

    def _finished(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        l.addWidget(label("Финальные ролики после монтажа. Автоматически нарезанные фрагменты доступны в разделе «Нарезки».","Muted"))
        filter_row=QHBoxLayout();filter_row.addWidget(label("Канал", "Muted"));self.finished_channel_filter=QComboBox();self.finished_channel_filter.addItem("Все каналы","")
        for channel in self.store.youtube_channels():self.finished_channel_filter.addItem(f"{channel['name']} · {channel['channel_id']}",channel["channel_id"])
        self.finished_channel_filter.currentIndexChanged.connect(self.refresh_finished);filter_row.addWidget(self.finished_channel_filter,1);l.addLayout(filter_row)
        self.finished_table=QTableWidget(0,6); self.finished_table.setHorizontalHeaderLabels(["Название","Длительность","Разрешение","Дата создания","Канал","Файл"]); self.finished_table.verticalHeader().hide(); self.finished_table.setAlternatingRowColors(True); self.finished_table.setShowGrid(False)
        self.finished_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch); self.finished_table.horizontalHeader().setSectionResizeMode(5,QHeaderView.ResizeMode.Stretch)
        self.finished_table.setMinimumHeight(360); self.finished_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.finished_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.finished_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection); self.finished_table.doubleClicked.connect(self._play_finished); l.addWidget(self.finished_table,1)
        openb=button("Папка Finished"); openb.clicked.connect(lambda:self._open_folder("Finished")); l.addWidget(openb,0,Qt.AlignmentFlag.AlignRight)
        return w

    def _youtube_channels(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        intro,il=panel("Управление каналами YouTube")
        note=label("Подключение считается активным только после проверки Channel ID через YouTube API. OAuth-токены хранятся отдельно для каждого канала и защищаются Windows DPAPI.","Muted"); note.setWordWrap(True); il.addWidget(note)
        actions=QHBoxLayout()
        for text,callback in (("Добавить канал",self._youtube_add_channel),):
            b=button(text); b.clicked.connect(callback); actions.addWidget(b)
        self.youtube_authorize_button=button("Авторизовать",True);self.youtube_authorize_button.clicked.connect(self._youtube_authorize_selected);actions.addWidget(self.youtube_authorize_button)
        self.youtube_check_button=button("Проверить подключение");self.youtube_check_button.clicked.connect(self._youtube_check_selected);actions.addWidget(self.youtube_check_button)
        for text,callback in (("Открыть папку",self._youtube_open_channel_folder),("Отключить канал",self._youtube_disconnect_selected)):
            b=button(text); b.clicked.connect(callback); actions.addWidget(b)
        self.youtube_cancel_auth_button=button("Отменить авторизацию");self.youtube_cancel_auth_button.setEnabled(False)
        self.youtube_cancel_auth_button.clicked.connect(self._youtube_cancel_authorization);actions.addWidget(self.youtube_cancel_auth_button)
        actions.addStretch(); il.addLayout(actions); l.addWidget(intro)
        self.youtube_channels_table=QTableWidget(0,9)
        self.youtube_channels_table.setHorizontalHeaderLabels(["Канал","Channel ID","Google-аккаунт","Авторизация","Готово","В очереди","Запланировано","Папка Finished","Последняя ошибка"])
        self.youtube_channels_table.verticalHeader().hide(); self.youtube_channels_table.setAlternatingRowColors(True); self.youtube_channels_table.setShowGrid(False)
        self.youtube_channels_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.ResizeToContents)
        for col in (1,2,7,8): self.youtube_channels_table.horizontalHeader().setSectionResizeMode(col,QHeaderView.ResizeMode.Stretch)
        self.youtube_channels_table.setMinimumHeight(250); self.youtube_channels_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.youtube_channels_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.youtube_channels_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.youtube_channels_table.itemSelectionChanged.connect(self._youtube_channel_form_load); l.addWidget(self.youtube_channels_table,1)
        box,bl=panel("Профиль бренда выбранного канала")
        fields=(('name','Название'),('google_account','Google-аккаунт'),('description','Описание канала'),('topic','Тематика'),
                ('language','Язык'),('title_style','Стиль заголовков'),('description_style','Стиль описаний'),('hashtags','Хештеги'),('rules','Правила метаданных'))
        self.youtube_profile_fields={}; form=QGridLayout(); form.setHorizontalSpacing(12); form.setVerticalSpacing(8)
        for idx,(key,title) in enumerate(fields):
            edit=QLineEdit(); self.youtube_profile_fields[key]=edit
            row=idx//2; col=(idx%2)*2
            form.addWidget(label(title,"Muted"),row,col); form.addWidget(edit,row,col+1)
        bl.addLayout(form)
        save=button("Сохранить профиль",True); save.clicked.connect(self._youtube_channel_save_profile); bl.addWidget(save,0,Qt.AlignmentFlag.AlignRight)
        l.addWidget(box); return w

    def _youtube(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12)
        channel,cl=panel("Публикации YouTube")
        self.youtube_channel_combo=QComboBox(); self.youtube_channel_combo.currentIndexChanged.connect(self._youtube_queue_channel_changed); cl.addWidget(self.youtube_channel_combo)
        self.youtube_channel=label("Канал не подключён","PanelTitle"); cl.addWidget(self.youtube_channel)
        self.youtube_channel_status=label("OAuth Desktop · токен хранится в AppData с шифрованием Windows DPAPI.","Muted"); cl.addWidget(self.youtube_channel_status)
        self.youtube_auth_url=QLineEdit(); self.youtube_auth_url.setReadOnly(True); self.youtube_auth_url.setPlaceholderText("При первой авторизации здесь появится ссылка Google для открытия в системном браузере."); self.youtube_auth_url.setVisible(False); cl.addWidget(self.youtube_auth_url)
        actions=QHBoxLayout(); self.youtube_connect_button=button("Авторизовать / переподключить",True); self.youtube_connect_button.clicked.connect(self._youtube_connect); actions.addWidget(self.youtube_connect_button)
        self.youtube_scan_button=button("Сканировать Finished"); self.youtube_scan_button.clicked.connect(self._youtube_scan); actions.addWidget(self.youtube_scan_button)
        self.youtube_upload_button=button("Загрузить и запланировать",True); self.youtube_upload_button.clicked.connect(self._youtube_publish); actions.addWidget(self.youtube_upload_button)
        self.youtube_refresh_button=button("Обновить статусы"); self.youtube_refresh_button.clicked.connect(lambda:self._youtube_start_worker("refresh")); actions.addWidget(self.youtube_refresh_button)
        self.youtube_retry_button=button("Повторить выбранное"); self.youtube_retry_button.clicked.connect(self._youtube_retry); actions.addWidget(self.youtube_retry_button); actions.addStretch(); cl.addLayout(actions)
        self.youtube_counts=label("Готовые ролики: 0 · пригодны: 0 · в очереди: 0","Muted"); cl.addWidget(self.youtube_counts)
        l.addWidget(channel)
        schedule,sl=panel("Расписание и метаданные")
        r=QHBoxLayout(); r.addWidget(label("Слоты следующих дней (Europe/Moscow)")); self.youtube_slots=QLineEdit(self.store.get_setting("youtube_slots_future","10:00,15:00,20:00")); r.addWidget(self.youtube_slots,1); sl.addLayout(r)
        r=QHBoxLayout(); r.addWidget(label("Стиль бренда выбранного канала")); self.youtube_brand=QLineEdit(); r.addWidget(self.youtube_brand,1); save=button("Сохранить"); save.clicked.connect(self._youtube_save_settings); r.addWidget(save); sl.addLayout(r)
        sl.addWidget(label("Лимит — 3 публикации в сутки на канал; часовой пояс Europe/Moscow. На следующие дни применяются индивидуальные часы канала.","Muted")); l.addWidget(schedule)
        queue,ql=panel("Очередь и история публикаций")
        self.youtube_table=QTableWidget(0,6); self.youtube_table.setHorizontalHeaderLabels(["Название","Запланировано · MSK","Статус","Загрузка","YouTube ID / ошибка","Локальный файл"]); self.youtube_table.verticalHeader().hide(); self.youtube_table.setAlternatingRowColors(True); self.youtube_table.setShowGrid(False); self.youtube_table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch); self.youtube_table.horizontalHeader().setSectionResizeMode(4,QHeaderView.ResizeMode.Stretch); self.youtube_table.horizontalHeader().setSectionResizeMode(5,QHeaderView.ResizeMode.Stretch); self.youtube_table.setMinimumHeight(300); self.youtube_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers); self.youtube_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows); self.youtube_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection); ql.addWidget(self.youtube_table,1)
        self.youtube_progress=QProgressBar(); self.youtube_progress.setRange(0,100); self.youtube_progress.setValue(0); ql.addWidget(self.youtube_progress)
        self.youtube_message=label("OAuth required before inventory or upload.","Muted"); self.youtube_message.setWordWrap(True); ql.addWidget(self.youtube_message)
        l.addWidget(queue,1); return w

    def _youtube_save_settings(self):
        channel_id=self.youtube_channel_combo.currentData()
        if not channel_id:return
        self.store.set_setting(f"youtube_slots_future_{channel_id}",self.youtube_slots.text().strip())
        self.store.set_setting(f"youtube_brand_style_{channel_id}",self.youtube_brand.text().strip())
        row=self.store.youtube_channel(str(channel_id))
        if row:
            try:profile=json.loads(row["brand_profile_json"] or "{}")
            except Exception:profile={}
            profile["rules"]=self.youtube_brand.text().strip()
            self.store.update_youtube_channel_profile(str(channel_id),row["name"],row["google_account"],row["folder_path"],profile)
        self.status.showMessage("Настройки канала сохранены",4000)

    def _selected_youtube_channel(self, manager=False):
        if manager and hasattr(self,"youtube_channels_table"):
            row=self.youtube_channels_table.currentRow()
            if row>=0 and self.youtube_channels_table.item(row,0):
                return str(self.youtube_channels_table.item(row,0).data(Qt.ItemDataRole.UserRole) or "")
        return str(self.youtube_channel_combo.currentData() or "") if hasattr(self,"youtube_channel_combo") else ""

    def _youtube_queue_channel_changed(self,*_):
        channel_id=self._selected_youtube_channel(); row=self.store.youtube_channel(channel_id) if channel_id else None
        self.youtube_slots.setText(self.store.get_setting(f"youtube_slots_future_{channel_id}",self.store.get_setting("youtube_slots_future","10:00,15:00,20:00")))
        self.youtube_brand.setText(self.store.get_setting(f"youtube_brand_style_{channel_id}",""))
        if row and row["brand_profile_json"]:
            try:self.youtube_brand.setText(json.loads(row["brand_profile_json"]).get("rules",self.youtube_brand.text()))
            except Exception:pass
        self.refresh_youtube()

    def _youtube_start_worker(self, operation, force_reauth=False, item_ids=None, channel_id=None, manager=False):
        if self.youtube_worker and self.youtube_worker.isRunning():
            self.status.showMessage("Операция YouTube уже выполняется",4000); return
        channel_id=str(channel_id or self._selected_youtube_channel(manager))
        channel=self.store.youtube_channel(channel_id) if channel_id else None
        if not channel:
            QMessageBox.warning(self,"YouTube","Выберите канал."); return
        folder=Path(channel["folder_path"]); folder.mkdir(parents=True,exist_ok=True)
        legacy_folder=self.folders["Finished"] if channel["name"]=="ZONIQ" else None
        self.youtube_worker=YouTubeWorker(self.store.path,operation,folder,item_ids,force_reauth,
                                          channel_id,str(channel["token_key"] or channel_id),legacy_folder)
        worker=self.youtube_worker
        worker.message.connect(self._youtube_message)
        worker.progress.connect(self._youtube_progress)
        worker.connected.connect(self._youtube_connected)
        worker.authorization_required.connect(self._youtube_authorization_required)
        worker.finished_scan.connect(self._youtube_scan_finished)
        worker.row_changed.connect(self.refresh_youtube)
        worker.failed.connect(self._youtube_failed)
        worker.completed.connect(self._youtube_completed)
        for control in (self.youtube_connect_button,self.youtube_scan_button,self.youtube_upload_button,self.youtube_refresh_button,self.youtube_retry_button): control.setEnabled(False)
        if operation=="connect":
            if hasattr(self,"youtube_authorize_button"):self.youtube_authorize_button.setEnabled(False)
            if hasattr(self,"youtube_check_button"):self.youtube_check_button.setEnabled(False)
            if hasattr(self,"youtube_cancel_auth_button"):self.youtube_cancel_auth_button.setEnabled(False)
        self.youtube_message.setText("Подготовка YouTube API…")
        worker.finished.connect(self._youtube_worker_done)
        worker.start()

    def _youtube_connect(self): self._youtube_start_worker("connect",True)
    def _youtube_scan(self): self._youtube_start_worker("scan")
    def _youtube_publish(self): self._youtube_start_worker("publish")

    def _youtube_retry(self):
        row=self.youtube_table.currentRow()
        if row<0 or not self.youtube_table.item(row,0): return
        item_id=self.youtube_table.item(row,0).data(Qt.ItemDataRole.UserRole)
        item=self.store.youtube_item(int(item_id))
        if item and item["channel_id"] != self._selected_youtube_channel():
            QMessageBox.warning(self,"YouTube","Выбран другой канал. Переключите канал в списке публикаций."); return
        if not item or item["video_id"]:
            QMessageBox.information(self,"Повторная загрузка","Уже подтверждённое видео не будет загружено повторно."); return
        self.store.youtube_update(item_id,status="Требует повторной попытки",error="")
        self._youtube_start_worker("publish",item_ids=[int(item_id)])

    def _youtube_connected(self,title,channel_id):
        self.youtube_channel.setText(f"{title} · {channel_id}")
        self.youtube_channel_status.setText("Канал подтверждён YouTube API; загрузка разрешена.")
        self.youtube_auth_url.hide()
        self.refresh_youtube_channels()
        if hasattr(self,"youtube_channel_combo"):
            index=self.youtube_channel_combo.findData(channel_id)
            if index<0:
                index=next((i for i in range(self.youtube_channel_combo.count())
                            if self.youtube_channel_combo.itemText(i).split(" · ",1)[0].casefold()==title.casefold()),-1)
            if index>=0:self.youtube_channel_combo.setCurrentIndex(index)
    def _youtube_authorization_required(self,url):
        if hasattr(self,"youtube_cancel_auth_button") and str(url).startswith("Ожидается"):
            self.youtube_cancel_auth_button.setEnabled(True)
            self.youtube_message.setText(str(url) + " Если Google покажет 400, запишите только код/описание ошибки из «Подробностей» и нажмите «Отменить авторизацию». Не отправляйте полный адрес браузера.")
            return
        if str(url).startswith("https://"):
            self.youtube_auth_url.setText(url); self.youtube_auth_url.setVisible(True)
            self.youtube_message.setText("Откройте ссылку Google и завершите вход/согласие вручную; приложение ждёт callback.")
        else:
            self.youtube_auth_url.hide()
            self.youtube_message.setText(str(url))
    def _youtube_message(self,message): self.youtube_message.setText(message)
    def _youtube_progress(self,current,total,text):
        self.youtube_message.setText(text); self.youtube_progress.setValue(int(100*current/max(1,total)))
    def _youtube_scan_finished(self,found,failed,pending):
        self.youtube_counts.setText(f"Проверено: {found+failed} · пригодны: {found} · в очереди или опубликовано: {pending} · ошибки проверки: {failed}")
    def _youtube_failed(self,message):
        self.youtube_message.setText(message); QMessageBox.warning(self,"YouTube",message)
    def _youtube_completed(self,message): self.youtube_message.setText(message); self.refresh_youtube()
    def _youtube_worker_done(self):
        for control in (self.youtube_connect_button,self.youtube_scan_button,self.youtube_upload_button,self.youtube_refresh_button,self.youtube_retry_button): control.setEnabled(True)
        if hasattr(self,"youtube_authorize_button"):self.youtube_authorize_button.setEnabled(True)
        if hasattr(self,"youtube_check_button"):self.youtube_check_button.setEnabled(True)
        if hasattr(self,"youtube_cancel_auth_button"):self.youtube_cancel_auth_button.setEnabled(False)
        self.refresh_youtube()
        self.refresh_youtube_channels()

    def _youtube_cancel_authorization(self):
        worker=self.youtube_worker
        if worker and worker.isRunning():
            self.youtube_cancel_auth_button.setEnabled(False)
            self.youtube_message.setText("Отменяем OAuth и закрываем локальный callback…")
            worker.cancel()
            self.status.showMessage("Авторизация отменяется; после закрытия callback можно сразу выбрать другой канал.",5000)

    def refresh_youtube(self):
        if not hasattr(self,"youtube_table"): return
        channels=self.store.youtube_channels(); current=self._selected_youtube_channel()
        if not current and channels:current=str(channels[0]["channel_id"])
        if self.youtube_channel_combo.count()==0 or all(self.youtube_channel_combo.itemData(i)!=c["channel_id"] for i in range(self.youtube_channel_combo.count()) for c in channels):
            self.youtube_channel_combo.blockSignals(True); self.youtube_channel_combo.clear()
            for channel_row in channels:self.youtube_channel_combo.addItem(f"{channel_row['name']} · {channel_row['channel_id']}",channel_row["channel_id"])
            ix=self.youtube_channel_combo.findData(current)
            if ix>=0:self.youtube_channel_combo.setCurrentIndex(ix)
            self.youtube_channel_combo.blockSignals(False)
        channel=self.store.youtube_channel(current) if current else None
        title=channel["name"] if channel else ""; channel_id=current
        self.youtube_channel.setText(f"{title} · {channel_id}" if channel_id else "Канал не выбран")
        self.youtube_channel_status.setText("Канал подтверждён YouTube API; загрузка разрешена." if channel and channel["authorized"] else "Не авторизован · авторизуйте выбранный канал.")
        rows=self.store.youtube_publications(current) if current else []; self.youtube_table.setRowCount(len(rows))
        for index,row in enumerate(rows):
            try: scheduled=datetime.fromisoformat(row["upload_at_utc"]).astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M") if row["upload_at_utc"] else "—"
            except ValueError: scheduled="—"
            error=row["error"] or row["video_id"] or row["processing_status"] or "—"
            values=(row["title"],scheduled,row["status"],f"{float(row['progress']):.0%}",error,Path(row["local_path"]).name)
            for col,value in enumerate(values):
                cell=QTableWidgetItem(str(value)); cell.setToolTip(str(value))
                if col==0: cell.setData(Qt.ItemDataRole.UserRole,row["id"])
                self.youtube_table.setItem(index,col,cell)
            self.youtube_table.setRowHeight(index,38)
        output=Path(channel["folder_path"]) if channel and channel["folder_path"] else self.folders["Finished"]
        output_folders=[output]+([self.folders["Finished"]] if channel and channel["name"]=="ZONIQ" else [])
        on_disk=sum(1 for folder in output_folders if folder.is_dir() for path in folder.glob("*.mp4") if path.is_file())
        queued=sum(1 for row in rows if row["status"] in ("Ожидает загрузки","Загружается","Запланирован","Загружен","Опубликован"))
        if not self.youtube_counts.text().startswith("Проверено:"):
            ready=sum(1 for row in rows if row["status"] in ("Готов к загрузке","Ожидает загрузки","Требует повторной попытки") and not row["video_id"])
            self.youtube_counts.setText(f"Готовые ролики: {on_disk} · пригодны: {ready} · в очереди/опубликовано: {queued}")

    def refresh_youtube_channels(self):
        if not hasattr(self,"youtube_channels_table"):return
        rows=self.store.youtube_channels(); table=self.youtube_channels_table
        table.setRowCount(len(rows))
        for i,row in enumerate(rows):
            channel_id=str(row["channel_id"]); pubs=self.store.youtube_publications(channel_id)
            output=Path(row["folder_path"]) if row["folder_path"] else Path()
            ready=sum(1 for p in output.glob("*.mp4") if p.is_file()) if output.is_dir() else 0
            queued=sum(1 for p in pubs if p["status"] in ("Ожидает загрузки","Загружается","Требует повторной попытки","Загружен"))
            scheduled=sum(1 for p in pubs if p["status"]=="Запланирован")
            values=(row["name"],channel_id,row["google_account"],"Подключён" if row["authorized"] else "Не подключён",ready,queued,scheduled,row["folder_path"],row["last_error"] or "—")
            for col,value in enumerate(values):
                cell=QTableWidgetItem(str(value)); cell.setToolTip(str(value))
                if col==0:cell.setData(Qt.ItemDataRole.UserRole,channel_id)
                table.setItem(i,col,cell)
            table.setRowHeight(i,38)
        if not rows:return
        current=self._selected_youtube_channel()
        table_row=next((i for i,row in enumerate(rows) if row["channel_id"]==current),0)
        if table.currentRow()!=table_row:table.selectRow(table_row)
        if hasattr(self,"youtube_channel_combo"):
            selected=self.youtube_channel_combo.currentData()
            if self.youtube_channel_combo.count()!=len(rows) or any(self.youtube_channel_combo.itemData(i)!=rows[i]["channel_id"] for i in range(min(self.youtube_channel_combo.count(),len(rows)))):
                self.youtube_channel_combo.blockSignals(True);self.youtube_channel_combo.clear()
                for row in rows:self.youtube_channel_combo.addItem(f"{row['name']} · {row['channel_id']}",row["channel_id"])
                ix=self.youtube_channel_combo.findData(selected)
                if ix<0 and self.youtube_worker and self.youtube_worker.isRunning():
                    ix=self.youtube_channel_combo.findText(f"{self.youtube_worker._store().youtube_channel(self.youtube_worker.channel_id)['name']} · {self.youtube_worker.channel_id}")
                self.youtube_channel_combo.setCurrentIndex(max(0,ix));self.youtube_channel_combo.blockSignals(False)
        if hasattr(self,"finished_channel_filter"):
            selected=self.finished_channel_filter.currentData()
            if self.finished_channel_filter.count()!=len(rows)+1 or any(self.finished_channel_filter.itemData(i+1)!=row["channel_id"] for i,row in enumerate(rows)):
                self.finished_channel_filter.blockSignals(True);self.finished_channel_filter.clear();self.finished_channel_filter.addItem("Все каналы","")
                for row in rows:self.finished_channel_filter.addItem(f"{row['name']} · {row['channel_id']}",row["channel_id"])
                ix=self.finished_channel_filter.findData(selected)
                self.finished_channel_filter.setCurrentIndex(max(0,ix));self.finished_channel_filter.blockSignals(False)

    def _youtube_channel_form_load(self):
        row=self.youtube_channels_table.currentRow()
        if row<0 or not self.youtube_channels_table.item(row,0):return
        data=self.store.youtube_channel(str(self.youtube_channels_table.item(row,0).data(Qt.ItemDataRole.UserRole)))
        if not data:return
        try:profile=json.loads(data["brand_profile_json"] or "{}")
        except Exception:profile={}
        values={"name":data["name"],"google_account":data["google_account"],**profile}
        for key,edit in self.youtube_profile_fields.items():edit.setText(str(values.get(key,"")))

    def _youtube_channel_save_profile(self):
        selected=self._selected_youtube_channel(manager=True)
        row=self.store.youtube_channel(selected) if selected else None
        if not row:return
        profile={key:edit.text().strip() for key,edit in self.youtube_profile_fields.items() if key not in ("name","google_account")}
        self.store.update_youtube_channel_profile(selected,self.youtube_profile_fields["name"].text().strip() or row["name"],
            self.youtube_profile_fields["google_account"].text().strip(),row["folder_path"],profile)
        self.refresh_youtube_channels();self.status.showMessage("Профиль канала сохранён",4000)

    def _youtube_add_channel(self):
        name,ok=QInputDialog.getText(self,"Добавить YouTube-канал","Название для списка каналов:")
        if not ok or not name.strip():return
        slug=re.sub(r"[^a-z0-9]+","-",name.strip().casefold()).strip("-") or uuid.uuid4().hex[:8]
        pending=f"pending:{slug}"
        if self.store.youtube_channel(pending) or any(r["name"].casefold()==name.strip().casefold() for r in self.store.youtube_channels()):
            QMessageBox.information(self,"YouTube-каналы","Канал с таким названием уже есть.");return
        folder=self.channels_root/name.strip()/"Finished";folder.mkdir(parents=True,exist_ok=True)
        profile={"name":name.strip(),"description":"","topic":"","language":"ru","title_style":"","description_style":"","hashtags":"","rules":""}
        self.store.save_youtube_channel(pending,name.strip(),"",str(folder),pending,profile,False)
        self.refresh_youtube_channels()

    def _youtube_authorize_selected(self):
        channel_id=self._selected_youtube_channel(manager=True)
        if channel_id:self._youtube_start_worker("connect",True,channel_id=channel_id,manager=True)

    def _youtube_check_selected(self):
        channel_id=self._selected_youtube_channel(manager=True)
        if channel_id:self._youtube_start_worker("connect",False,channel_id=channel_id,manager=True)

    def _youtube_open_channel_folder(self):
        channel=self.store.youtube_channel(self._selected_youtube_channel(manager=True))
        if channel and channel["folder_path"]:
            from PySide6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(channel["folder_path"]).resolve())))

    def _youtube_disconnect_selected(self):
        channel_id=self._selected_youtube_channel(manager=True);channel=self.store.youtube_channel(channel_id) if channel_id else None
        if not channel:return
        reply=QMessageBox.question(self,"Отключить канал",f"Отключить авторизацию канала {channel['name']}? История, расписание и видео останутся без изменений.")
        if reply!=QMessageBox.StandardButton.Yes:return
        self.store.set_youtube_channel_auth(channel_id,False,"")
        from app.services.youtube import channel_token_file, TOKEN_FILE
        token=channel_token_file(channel["token_key"])
        try:
            if token.exists():token.unlink()
            if channel["name"]=="ZONIQ" and TOKEN_FILE.exists():TOKEN_FILE.unlink()
        except OSError as exc:
            QMessageBox.warning(self,"Отключение",f"Статус изменён, но локальный токен не удалён: {exc}")
        self.refresh_youtube_channels();self.refresh_youtube()

    def _settings(self):
        w=QWidget(); l=QVBoxLayout(w); l.setContentsMargins(0,0,0,0); l.setSpacing(12); l.addWidget(label("Все данные хранятся локально на этом компьютере.","Muted"))
        box,bl=panel("Рабочие папки")
        self.folder_fields={}
        for key,path in self.folders.items():
            row=QHBoxLayout(); row.addWidget(label(key)); field=QLineEdit(str(path)); field.setReadOnly(True); self.folder_fields[key]=field; row.addWidget(field,1); b=button("Изменить"); b.clicked.connect(lambda checked=False,k=key:self._change_folder(k)); row.addWidget(b); openb=button("Открыть"); openb.clicked.connect(lambda checked=False,k=key:self._open_folder(k)); row.addWidget(openb); bl.addLayout(row)
        l.addWidget(box)
        perf,pl=panel("Производительность"); rr=QHBoxLayout(); rr.addWidget(label("Параллельные задачи")); self.jobs=QSpinBox(); self.jobs.setRange(1,16); self.jobs.setValue(int(self.store.get_setting("performance_jobs",2))); self.jobs.valueChanged.connect(lambda v:self.store.set_setting("performance_jobs",v)); rr.addWidget(self.jobs); rr.addStretch(); pl.addLayout(rr); l.addWidget(perf)
        speech,sl=panel("Локальное распознавание речи · Faster-Whisper")
        modelrow=QHBoxLayout(); modelrow.addWidget(label("Модель")); self.whisper_model=QComboBox()
        for name in MODEL_CHOICES: self.whisper_model.addItem(name, name)
        saved_model=self.store.get_setting("whisper_model","small"); self.whisper_model.setCurrentIndex(max(0,self.whisper_model.findData(saved_model)))
        self.whisper_model.currentIndexChanged.connect(lambda:self.store.set_setting("whisper_model",self.whisper_model.currentData()))
        modelrow.addWidget(self.whisper_model); modelrow.addStretch(); sl.addLayout(modelrow)
        devrow=QHBoxLayout(); devrow.addWidget(label("Вычисления")); self.whisper_device=QComboBox()
        self.whisper_device.addItem("Авто · GPU если доступна, иначе CPU int8", "auto")
        self.whisper_device.addItem("CPU · int8", "cpu")
        self.has_cuda=cuda_available()
        self.whisper_device.addItem("NVIDIA GPU · CUDA", "cuda")
        cuda_index=self.whisper_device.findData("cuda")
        self.whisper_device.model().item(cuda_index).setEnabled(self.has_cuda)
        devrow.addWidget(self.whisper_device); devrow.addStretch(); sl.addLayout(devrow)
        saved_device=self.store.get_setting("whisper_device","auto")
        if saved_device=="cuda" and not self.has_cuda:
            saved_device="auto"
            self.store.set_setting("whisper_device",saved_device)
        self.whisper_device.setCurrentIndex(max(0,self.whisper_device.findData(saved_device)))
        self.whisper_device.currentIndexChanged.connect(lambda:self.store.set_setting("whisper_device",self.whisper_device.currentData()))
        self.whisper_device_status=label(
            "CUDA доступна." if self.has_cuda else "CUDA не обнаружена. Будет использоваться CPU с int8.", "Muted")
        sl.addWidget(self.whisper_device_status)
        sl.addWidget(label("Модель скачивается бесплатно при первом распознавании и хранится в AppData. Обработка выполняется локально.","Muted"))
        l.addWidget(speech)
        ollama,ol=panel("Локальный ИИ-анализ · Ollama")
        row=QHBoxLayout(); row.addWidget(label("Модель")); self.ollama_model=QComboBox(); self.ollama_model.setEditable(True); self.ollama_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert); self.ollama_model.setCurrentText(self.store.get_setting("ollama_model","qwen3:4b")); self.ollama_model.currentTextChanged.connect(self._save_ollama_model); row.addWidget(self.ollama_model,1)
        self.ollama_check_button=button("Проверить Ollama и модели"); self.ollama_check_button.clicked.connect(self._refresh_ollama_models); row.addWidget(self.ollama_check_button); ol.addLayout(row)
        self.ollama_status=label("Проверка локального сервера…","Muted"); ol.addWidget(self.ollama_status)
        row=QHBoxLayout(); row.addWidget(label("Размер части, токены")); self.ollama_context=QSpinBox(); self.ollama_context.setRange(2048,64000); self.ollama_context.setSingleStep(512); self.ollama_context.setValue(int(self.store.get_setting("ollama_context_tokens",6000))); self.ollama_context.valueChanged.connect(lambda value:self.store.set_setting("ollama_context_tokens",value)); row.addWidget(self.ollama_context)
        row.addWidget(label("Перекрытие, сек")); self.ollama_overlap=QSpinBox(); self.ollama_overlap.setRange(0,120); self.ollama_overlap.setValue(int(self.store.get_setting("ollama_overlap_seconds",30))); self.ollama_overlap.valueChanged.connect(lambda value:self.store.set_setting("ollama_overlap_seconds",value)); row.addWidget(self.ollama_overlap); row.addStretch(); ol.addLayout(row)
        ol.addWidget(label("Часть ограничена выбранным контекстом модели; соседние блоки перекрываются. Модели не скачиваются автоматически.","Muted")); l.addWidget(ollama)
        modules,ml=panel("Другие модули"); ml.addWidget(label("Faster-Whisper · локальная транскрипция подключена","Muted")); ml.addWidget(label("FFmpeg / FFprobe · импорт и миниатюры подключены","Muted")); l.addWidget(modules); l.addStretch(); l.addWidget(label("ClipFactory · версия 0.4.0 · локальная сборка","Muted")); return w

    def refresh_sources(self):
        if not hasattr(self,"source_table"): return
        rows=list(self.store.sources())
        key=self.sort_sources.currentData() if hasattr(self,"sort_sources") else "date"
        rows.sort(key=lambda x: (x["added_at"] if key=="date" else x[key] or 0), reverse=True)
        self.source_table.setRowCount(len(rows))
        for r,item in enumerate(rows):
            thumb=QTableWidgetItem(); thumb.setData(Qt.ItemDataRole.UserRole,item["id"])
            thumb.setToolTip(item["title"])
            if item["thumbnail"] and Path(item["thumbnail"]).is_file(): thumb.setIcon(QIcon(item["thumbnail"]))
            self.source_table.setItem(r,0,thumb); self.source_table.setRowHeight(r,64)
            title=SortItem(item["title"]); title.setToolTip(item["title"]); title.setData(Qt.ItemDataRole.UserRole,item["id"]); self.source_table.setItem(r,1,title)
            values=[(2,self._time(item["duration"])),(3,f'{item["width"]} × {item["height"]}'),(4,f'{item["fps"]:.2f}'),(5,self._size(item["size"]))]
            for col,value in values:
                cell=SortItem(value); cell.setToolTip(value); cell.setData(Qt.ItemDataRole.UserRole,item["id"]); self.source_table.setItem(r,col,cell)
            for col in range(2,6): self.source_table.item(r,col).setData(Qt.ItemDataRole.UserRole, {2:item["duration"],3:item["width"]*10000+item["height"],4:item["fps"],5:item["size"]}[col])
        self._filter_sources()
        self._refresh_analysis_sources()
        self.refresh_home()

    def _filter_sources(self, *_):
        if not hasattr(self,"source_table"): return
        query=self.source_search.text().strip().casefold()
        for row in range(self.source_table.rowCount()):
            self.source_table.setRowHidden(row, bool(query and query not in self.source_table.item(row,1).text().casefold()))

    def _selected_source(self):
        row=self.source_table.currentRow()
        if row<0:
            self.status.showMessage("Выберите видео в библиотеке",3000); return None
        return self.store.source(int(self.source_table.item(row,1).data(Qt.ItemDataRole.UserRole)))

    def _play_selected(self):
        item=self._selected_source()
        if item:
            path=Path(item["path"])
            if not path.is_file(): QMessageBox.warning(self,"Видео не найдено","Исходный файл перемещён или удалён."); return
            self._open_video_player(path, window_title=item["title"])

    def _open_video_player(self, path: Path, *, start_ms=0, auto_play=False,
                           window_title=None, caption=None, modal=True, parent=None):
        self._close_active_player()
        player=VideoPlayerDialog(path,parent or self,start_ms=start_ms,auto_play=auto_play,
                                 window_title=window_title,caption=caption)
        self.active_player=player
        player.finished.connect(lambda _result,p=player:self._player_finished(p))
        if modal:
            player.exec()
            self._player_finished(player)
        else:
            player.setWindowModality(Qt.WindowModality.NonModal)
            player.show(); player.raise_(); player.activateWindow()
        return player

    def _player_finished(self, player):
        player._shutdown_media()
        if self.active_player is player:
            self.active_player=None
        player.deleteLater()

    def _close_active_player(self):
        player=self.active_player
        if player is None:
            return
        self.active_player=None
        player._shutdown_media()
        player.close()
        player.deleteLater()

    def _transcribe_selected(self):
        item=self._selected_source()
        if not item:return
        if self._pipeline_source_id == int(item["id"]):
            QMessageBox.information(self,"Исходник уже обрабатывается","Дождитесь завершения текущей автоматической нарезки."); return
        if not Path(item["path"]).is_file():
            QMessageBox.warning(self,"Видео не найдено","Исходный файл перемещён или удалён."); return
        previous=self.store.transcripts_for_source(item["id"])
        if previous:
            answer=QMessageBox.question(
                self,"Транскрипция уже существует",
                f"Для этого исходника уже сохранено транскрипций: {len(previous)}.\n"
                "Создать ещё одну транскрипцию? Старые результаты останутся в базе.",
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer!=QMessageBox.StandardButton.Yes:return
        if getattr(self,"transcription_worker",None) and self.transcription_worker.isRunning():
            QMessageBox.information(self,"Распознавание уже выполняется","Дождитесь завершения текущей задачи."); return
        model=self.whisper_model.currentData()
        worker=TranscriptionWorker(Path(item["path"]),model,self.whisper_device.currentData())
        progress=QProgressDialog(f"Источник: {item['title']}\nМодель: {model}","Отменить",0,100,self)
        progress.setWindowTitle("Распознавание речи")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0); progress.setValue(0); progress.setAutoClose(False); progress.setAutoReset(False)
        worker.progress.connect(lambda value,text:(progress.setValue(value),progress.setLabelText(
            f"Источник: {item['title']}\nМодель: {model}\n{text}")))
        worker.completed.connect(lambda segments,elapsed,language,device:
            self._transcription_complete(item,model,segments,elapsed,language,device,progress))
        worker.failed.connect(lambda reason:self._transcription_failed(reason,progress))
        worker.cancelled.connect(lambda:self._transcription_cancelled(progress))
        progress.canceled.connect(worker.cancel)
        worker.finished.connect(lambda: setattr(self,"transcription_worker",None))
        self.transcription_worker=worker
        progress.show(); worker.start()

    def _transcription_complete(self,item,model,segments,elapsed,language,device,progress):
        try:
            transcript_id=self.store.save_transcript(
                item["id"],item["title"],item["path"],model,language,elapsed,segments)
            progress.setValue(100); progress.close()
            self.status.showMessage(
                f"Распознавание завершено · {len(segments)} сегм. · {elapsed/60:.1f} мин · {device}",10000)
            answer=QMessageBox.information(
                self,"Транскрипция сохранена",
                f"{item['title']}\nМодель: {model} · язык: {language}\n"
                f"Сегментов: {len(segments)} · обработка: {elapsed/60:.1f} мин · {device}",
                QMessageBox.StandardButton.Open|QMessageBox.StandardButton.Close,
                QMessageBox.StandardButton.Open)
            if answer==QMessageBox.StandardButton.Open:self._show_transcript(transcript_id)
        except Exception as exc:
            log.exception("Could not store transcription")
            progress.close()
            QMessageBox.critical(self,"Ошибка сохранения транскрипции",str(exc))

    def _transcription_failed(self,reason,progress):
        progress.close()
        QMessageBox.warning(self,"Распознавание не выполнено",reason)

    def _transcription_cancelled(self,progress):
        progress.close()
        self.status.showMessage("Распознавание отменено; незавершённый результат не сохранён",6000)

    def _open_transcript(self):
        item=self._selected_source()
        if not item:return
        transcripts=self.store.transcripts_for_source(item["id"])
        if not transcripts:
            QMessageBox.information(self,"Нет транскрипции","Для выбранного видео ещё не выполнено распознавание речи."); return
        labels=[f"{row['model']} · {row['created_at']} · {row['language']} · {row['source_title']}" for row in transcripts]
        selected,ok=QInputDialog.getItem(self,"Открыть транскрипцию","Сохранённые результаты:",labels,0,False)
        if ok:self._show_transcript(transcripts[labels.index(selected)]["id"])

    def _show_transcript(self,transcript_id):
        transcript,segments=self.store.transcript(transcript_id)
        if transcript is None:return
        dialog=TranscriptDialog(transcript,segments,self)
        path=Path(transcript["source_path"])
        def jump(seconds):
            if not path.is_file():
                QMessageBox.warning(dialog,"Видео не найдено","Транскрипция сохранена, но исходное видео больше недоступно."); return
            self._open_video_player(path,start_ms=round(seconds*1000),auto_play=True,
                                    window_title=f"Предпросмотр · {transcript['source_title']}",
                                    caption="Исходное видео · переход к выбранному сегменту транскрипции.",
                                    modal=False,parent=dialog)
        dialog.segmentActivated.connect(jump)
        dialog.finished.connect(lambda _result:self._close_active_player())
        dialog.exec()

    def _source_details(self):
        item=self._selected_source()
        if not item:return
        info=(f'<b>{item["title"]}</b><br><br>Продолжительность: {self._time(item["duration"])}<br>'
              f'Разрешение: {item["width"]} × {item["height"]}<br>FPS: {item["fps"]:.3f}<br>'
              f'Размер: {self._size(item["size"])}<br>Формат: {item["format_name"] or "—"}<br>'
              f'Видеокодек: {item["codec"] or "—"}<br>Добавлено: {item["added_at"]}<br><br>{item["path"]}')
        QMessageBox.information(self,"Информация о видео",info)

    def _remove_source(self):
        item=self._selected_source()
        if not item:return
        result=QMessageBox.question(self,"Убрать из библиотеки?",f'Удалить запись «{item["title"]}» из библиотеки?\n\nИсходный файл останется на диске.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)
        if result==QMessageBox.StandardButton.Yes:
            self.store.delete_source(item["id"]); self.refresh_sources(); self.status.showMessage("Запись удалена; оригинал сохранён",4000)

    def _delete_original(self):
        item=self._selected_source()
        if not item:return
        path=Path(item["path"])
        result=QMessageBox.warning(self,"Удалить оригинал безвозвратно?",f'Будет удалён файл:\n{path}\n\nЭто действие удалит исходное видео с диска и уберёт его из библиотеки.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.Cancel,QMessageBox.StandardButton.Cancel)
        if result!=QMessageBox.StandardButton.Yes:return
        # A second, explicit confirmation protects the only original copy.
        confirm=QMessageBox.question(self,"Подтвердите удаление файла",f'Окончательно удалить «{path.name}»?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
        if confirm!=QMessageBox.StandardButton.Yes:return
        try:
            if path.exists(): path.unlink()
            self.store.delete_source(item["id"]); self.refresh_sources(); self.status.showMessage("Оригинал и запись библиотеки удалены",5000)
        except OSError as exc:
            QMessageBox.critical(self,"Не удалось удалить файл",str(exc))

    def refresh_clips(self):
        if not hasattr(self,"physical_clip_table"): return
        rows=[dict(row) for row in self.store.physical_clips()]
        # Only files that exist are presented as library entries. Keep stale
        # SQLite history intact so a missing file can be recovered by re-render.
        missing=sum(not Path(row["path"]).is_file() for row in rows)
        rows=[row for row in rows if Path(row["path"]).is_file()]
        category=self.physical_category_filter.currentData() or ""
        query=self.physical_clip_search.text().strip().casefold()
        if category: rows=[row for row in rows if row["category"]==category]
        if query:
            rows=[row for row in rows if query in " ".join((row["title"],row["category"],row.get("source_title") or "",str(row["path"]))).casefold()]
        if self.physical_clip_sort.currentData()=="score": rows.sort(key=lambda row:(row["score"],row["created_at"]),reverse=True)
        else: rows.sort(key=lambda row:(row["created_at"],row["id"]),reverse=True)
        self.physical_clip_table.setRowCount(len(rows))
        for index,item in enumerate(rows):
            preview=QTableWidgetItem(); preview.setData(Qt.ItemDataRole.UserRole,int(item["id"]))
            try:
                thumb=make_thumbnail(Path(item["path"]),float(item["duration"]))
                preview.setIcon(QIcon(str(thumb)))
            except Exception as exc:
                log.warning("Clip thumbnail unavailable for %s: %s",item["path"],exc)
                preview.setText("—")
            self.physical_clip_table.setItem(index,0,preview); self.physical_clip_table.setRowHeight(index,68)
            start=self._time(item["start_time"]); end=self._time(item["end_time"])
            values=[item["title"],f"{item['duration']:.2f} сек",item["category"],f"{item['score']} / 10",
                    f"{start} — {end}",item.get("source_title") or "Исходник удалён из библиотеки",item["created_at"]]
            for column,value in enumerate(values,1):
                cell=QTableWidgetItem(str(value)); cell.setToolTip(str(value))
                if column==1:cell.setData(Qt.ItemDataRole.UserRole,int(item["id"]))
                self.physical_clip_table.setItem(index,column,cell)
        self.physical_clip_status.setText(f"Файлов: {len(rows)}"+(f" · записей с отсутствующими файлами: {missing}" if missing else ""))
        self.refresh_home()

    def _filter_candidates(self, *_):
        self.refresh_clips()

    def _selected_candidate(self):
        row=self.highlight_table.currentRow()
        if row<0 or not self.highlight_table.item(row,0):
            self.status.showMessage("Сначала выберите момент из списка",3000); return None
        candidate_id=int(self.highlight_table.item(row,0).data(Qt.ItemDataRole.UserRole))
        return next((dict(item) for item in self.store.analysis_candidates() if int(item["id"])==candidate_id),None)

    def _candidate_selected(self):
        item=self._selected_candidate()
        if not item:return
        transcript,segments=self.store.transcript(int(item["transcript_id"])) if item["transcript_id"] is not None else (None,[])
        ids=set(json.loads(item["segment_ids_json"]))
        segment_text=" ".join(s["text"] for s in segments if s["segment_index"] in ids)
        physical=self.store.physical_clip_for_candidate(int(item["id"]))
        if physical and Path(physical["path"]).is_file():
            self.play_candidate_button.setText("Открыть готовый клип · 00:00")
            self.create_candidate_button.setText("Клип уже создан")
            self.create_candidate_button.setEnabled(False)
            clip_state=f"Готовый MP4: {physical['path']}"
        elif physical:
            self.play_candidate_button.setText("Предпросмотр исходника")
            self.create_candidate_button.setText("Создать клип заново")
            self.create_candidate_button.setEnabled(True)
            clip_state="Запись MP4 найдена, но физический файл отсутствует."
        else:
            self.play_candidate_button.setText("Предпросмотр исходника")
            self.create_candidate_button.setText("Создать клип")
            self.create_candidate_button.setEnabled(True)
            clip_state="Это кандидат: отдельный файл ещё не создан."
        self.candidate_details.setText(
            f"{item['source_title']} · {item['model']} · {item['duration']:.1f} сек · {item['score']}/10\n"
            f"{clip_state}\n{item['reason']}\nТранскрипция: {segment_text}"
        )

    def _candidate_item_changed(self,item):
        if item.column()!=0:return
        candidate_id=item.data(Qt.ItemDataRole.UserRole)
        if candidate_id is not None:
            self.store.update_candidate(int(candidate_id),is_favorite=int(item.checkState()==Qt.CheckState.Checked))
            self.status.showMessage("Избранное обновлено",2000)

    def _set_candidate_status(self,status):
        item=self._selected_candidate()
        if not item:return
        self.store.update_candidate(int(item["id"]),user_status=status)
        self.refresh_clips(); self.status.showMessage("Статус момента обновлён",3000)

    def _toggle_candidate_favorite(self):
        item=self._selected_candidate()
        if not item:return
        self.store.update_candidate(int(item["id"]),is_favorite=0 if item["is_favorite"] else 1)
        self.refresh_clips()

    def _play_candidate(self):
        item=self._selected_candidate()
        if not item:return
        physical=self.store.physical_clip_for_candidate(int(item["id"]))
        if physical:
            path=Path(physical["path"])
            if path.is_file():
                self._open_video_player(path,auto_play=True,window_title=f"Готовый клип · {physical['title']}",
                                        caption=f"Отдельный MP4-клип · {physical['duration']:.2f} сек · воспроизведение с 00:00.")
                return
            QMessageBox.warning(self,"Файл клипа недоступен",f"MP4-клип удалён или перемещён:\n{path}\n\nСоздайте его заново или откройте предпросмотр исходника.")
            return
        path=Path(item["source_path"])
        if not path.is_file():
            QMessageBox.warning(self,"Видео не найдено","Исходное видео перемещено или удалено."); return
        self._open_video_player(path,start_ms=round(item["start_time"]*1000),auto_play=True,
                                window_title=f"Предпросмотр кандидата · {item['hook'][:72]}",
                                caption="Предпросмотр кандидата в исходном видео · это не отдельный готовый MP4.")

    @staticmethod
    def _safe_filename_part(value: str, limit=64) -> str:
        value=re.sub(r'[<>:"/\\|?*\x00-\x1f]+',"_",str(value))
        value=re.sub(r"\s+"," ",value).strip(" ._")[:limit].rstrip(" .")
        if not value or value.upper() in {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))}:
            value="Clip"
        return value

    def _create_candidate_clip(self):
        item=self._selected_candidate()
        if not item:return
        existing=self.store.physical_clip_for_candidate(int(item["id"]))
        if existing and Path(existing["path"]).is_file():
            QMessageBox.information(self,"Клип уже создан",f"Файл уже существует:\n{existing['path']}")
            return
        source=Path(item["source_path"])
        if not source.is_file():
            QMessageBox.warning(self,"Исходное видео недоступно",f"Не найден исходник:\n{source}")
            return
        if self.clip_worker and self.clip_worker.isRunning():
            QMessageBox.information(self,"Создание уже выполняется","Дождитесь завершения текущего клипа.")
            return
        folder=Path(self.folders["Clips"]); folder.mkdir(parents=True,exist_ok=True)
        source_part=self._safe_filename_part(source.stem,36)
        hook_part=self._safe_filename_part(item["hook"],54)
        name=f"{source_part}_{item['start_time']:.2f}-{item['end_time']:.2f}_{hook_part}_{uuid.uuid4().hex[:8]}.mp4"
        output=folder/name
        worker=ClipRenderWorker(source,output,item["start_time"],item["end_time"])
        progress=QProgressDialog("Создание отдельного MP4-клипа…","Отменить",0,100,self)
        progress.setWindowTitle("Создание клипа")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0); progress.setAutoClose(False); progress.setAutoReset(False)
        progress.canceled.connect(worker.cancel)
        worker.progress.connect(lambda value,text:(progress.setValue(value),progress.setLabelText(text)))
        worker.completed.connect(lambda result:self._clip_render_complete(item,result,progress))
        worker.failed.connect(lambda error:self._clip_render_failed(error,progress))
        worker.cancelled.connect(lambda:self._clip_render_cancelled(progress))
        worker.finished.connect(lambda:setattr(self,"clip_worker",None))
        self.clip_worker=worker
        progress.show(); worker.start()

    def _clip_render_complete(self,candidate,result,progress):
        path=Path(result["path"])
        try:
            self.store.save_physical_clip(candidate,path,float(result["duration"]))
        except Exception as exc:
            try:path.unlink(missing_ok=True)
            except OSError:log.exception("Could not remove MP4 after SQLite insert failed")
            progress.close()
            log.exception("Could not save completed clip record")
            QMessageBox.critical(self,"Клип создан, запись не сохранена",f"Не удалось записать результат в SQLite. Файл удалён, чтобы не оставлять клип без записи.\n\n{exc}")
            return
        progress.setValue(100); progress.close()
        self.refresh_clips(); self.refresh_finished(); self.refresh_home()
        self.status.showMessage(f"Клип создан · {path.name}",8000)
        QMessageBox.information(self,"Клип создан",f"MP4 проверен через FFprobe.\nДлительность: {result['duration']:.2f} сек\nРазмер кадра: {result['width']} × {result['height']}\nФайл:\n{path}")

    def _clip_render_failed(self,message,progress):
        progress.close(); self.refresh_clips()
        log.error("Clip rendering failed: %s",message)
        QMessageBox.warning(self,"Не удалось создать клип",message)

    def _clip_render_cancelled(self,progress):
        progress.close(); self.status.showMessage("Создание клипа отменено; временный файл удалён",5000)

    def _selected_physical_clip(self):
        row=self.physical_clip_table.currentRow()
        if row<0 or not self.physical_clip_table.item(row,1):
            self.status.showMessage("Выберите MP4 из библиотеки нарезок",3000); return None
        clip_id=self.physical_clip_table.item(row,1).data(Qt.ItemDataRole.UserRole)
        return self.store.physical_clip(int(clip_id)) if clip_id is not None else None

    def refresh_finished(self):
        if not hasattr(self,"finished_table"):return
        channel_id=self.finished_channel_filter.currentData() if hasattr(self,"finished_channel_filter") else ""
        rows=self.store.finished_videos(str(channel_id) if channel_id else None)
        self.finished_table.setRowCount(len(rows))
        for row,video in enumerate(rows):
            values=[video["title"],f"{video['duration']:.2f} сек",video["resolution"],video["created_at"],video["channel_name"] or "—",
                    str(video["path"]) if Path(video["path"]).is_file() else f"Файл недоступен · {video['path']}"]
            for col,value in enumerate(values):
                cell=QTableWidgetItem(str(value)); cell.setToolTip(str(value))
                if col==5:cell.setData(Qt.ItemDataRole.UserRole,str(video["path"]))
                self.finished_table.setItem(row,col,cell)
            self.finished_table.setRowHeight(row,38)

    def _play_physical_clip(self):
        clip=self._selected_physical_clip()
        if not clip:return
        path=Path(clip["path"])
        if not path.is_file():
            QMessageBox.warning(self,"Файл клипа недоступен",f"Файл удалён или перемещён вручную:\n{path}\n\nЗапись сохранена в библиотеке.")
            return
        self._open_video_player(path,auto_play=True,window_title=f"Нарезка · {clip['title']}",
                                caption=f"Отдельный MP4 · {clip['duration']:.2f} сек · начало 00:00.")

    def _open_physical_clip_folder(self):
        clip=self._selected_physical_clip()
        if not clip:return
        folder=Path(clip["path"]).parent
        if not folder.is_dir():
            QMessageBox.warning(self,"Папка недоступна",f"Папка клипа не найдена:\n{folder}"); return
        try:os.startfile(str(folder))
        except OSError as exc:QMessageBox.warning(self,"Не удалось открыть папку",str(exc))

    def _delete_physical_clip(self):
        clip=self._selected_physical_clip()
        if not clip:return
        path=Path(clip["path"])
        prompt=QMessageBox(self); prompt.setWindowTitle("Удаление клипа")
        prompt.setText(f"Выберите действие для «{clip['title']}».")
        prompt.setInformativeText(f"Файл: {path}\nИстория анализа останется в базе.")
        keep=prompt.addButton("Убрать только из библиотеки",QMessageBox.ButtonRole.AcceptRole)
        delete=prompt.addButton("Удалить запись и MP4…",QMessageBox.ButtonRole.DestructiveRole)
        prompt.addButton(QMessageBox.StandardButton.Cancel); prompt.setDefaultButton(QMessageBox.StandardButton.Cancel); prompt.exec()
        clicked=prompt.clickedButton()
        if clicked not in (keep,delete):return
        if clicked==delete and path.exists():
            try:path.unlink()
            except OSError as exc:
                QMessageBox.critical(self,"Не удалось удалить MP4",str(exc)); return
        self.store.delete_physical_clip(int(clip["id"]))
        self.refresh_clips(); self.refresh_home()

    def _show_candidate_transcript(self):
        item=self._selected_candidate()
        if not item:return
        transcript,segments=self.store.transcript(int(item["transcript_id"])) if item["transcript_id"] is not None else (None,[])
        ids=set(json.loads(item["segment_ids_json"]))
        text="\n\n".join(f"{self._time(s['start'])}–{self._time(s['end'])}  {s['text']}" for s in segments if s["segment_index"] in ids)
        QMessageBox.information(self,"Транскрипция фрагмента",text or "Связанные сегменты транскрипции недоступны.")

    def _edit_candidate_bounds(self):
        item=self._selected_candidate()
        if not item:return
        transcript,segments=self.store.transcript(int(item["transcript_id"])) if item["transcript_id"] is not None else (None,[])
        maximum=max((float(s["end"]) for s in segments),default=float(item["end_time"]))
        start,ok=QInputDialog.getDouble(self,"Начало момента, сек","Начало",float(item["start_time"]),0.0,maximum,2)
        if not ok:return
        end,ok=QInputDialog.getDouble(self,"Конец момента, сек","Конец",float(item["end_time"]),start,maximum,2)
        if not ok:return
        if not 20.0<=end-start<=60.0:
            QMessageBox.warning(self,"Недопустимая длительность","Момент должен длиться от 20 до 60 секунд."); return
        ids=[int(s["segment_index"]) for s in segments if s["end"]>start and s["start"]<end]
        if not ids:
            QMessageBox.warning(self,"Сегменты не найдены","Границы должны пересекать сегменты транскрипции."); return
        try:
            self.store.update_candidate(int(item["id"]),start_time=start,end_time=end,segment_ids_json=json.dumps(ids))
            self.refresh_clips(); self.status.showMessage("Границы и связанные сегменты обновлены",3000)
        except ValueError as exc:
            QMessageBox.warning(self,"Не удалось изменить границы",str(exc))

    def _analyze_transcript(self):
        if (self.analysis_worker and self.analysis_worker.isRunning()) or (self.batch_clip_worker and self.batch_clip_worker.isRunning()):
            QMessageBox.information(self,"Обработка уже выполняется","Дождитесь завершения текущей нарезки."); return
        transcription_worker=getattr(self,"transcription_worker",None)
        if transcription_worker and transcription_worker.isRunning():
            QMessageBox.information(self,"Распознавание уже выполняется","Дождитесь завершения текущего распознавания речи."); return
        source=self._selected_source()
        if source is None:
            QMessageBox.information(self,"Нет исходника","Сначала импортируйте и выберите исходное видео в разделе «Исходники»."); return
        source_id=int(source["id"])
        combo_index=self.analysis_source.findData(source_id)
        if combo_index>=0:self.analysis_source.setCurrentIndex(combo_index)
        if source is None or not Path(source["path"]).is_file():
            QMessageBox.warning(self,"Исходник недоступен","Файл выбранного видео не найден. Повторно импортируйте исходник."); return
        channel_id=str(self.analysis_channel.currentData() or "")
        channel=self.store.youtube_channel(channel_id) if channel_id else None
        if not channel or not channel["authorized"]:
            QMessageBox.warning(self,"Канал не подключён","Перед запуском нарезки выберите и авторизуйте канал назначения в разделе «YouTube-каналы».");return
        try:profile=json.loads(channel["brand_profile_json"] or "{}")
        except Exception:profile={}
        model=self.analysis_model.currentText().strip()
        if not model:
            QMessageBox.warning(self,"Не выбрана модель","Укажите установленную локальную модель Ollama в настройках."); return
        if self._pipeline_source_id == int(source_id):
            QMessageBox.information(self,"Исходник уже обрабатывается","Для этого исходника уже запущена автоматическая нарезка."); return
        task_id=uuid.uuid4().hex; task_settings={"ollama_model":model,"whisper_model":self.whisper_model.currentData() if hasattr(self,"whisper_model") else ""}
        self.store.create_processing_task(task_id,channel_id,"",profile,task_settings)
        self.store.set_source_channel(source_id,channel_id);source=dict(source);source["channel_id"]=channel_id
        self._active_processing_task_id=task_id;self._active_processing_channel_id=channel_id;self._active_processing_profile=profile
        self._pipeline_source_id=int(source_id)
        progress=QProgressDialog("Подготовка исходника…","Отменить",0,100,self)
        progress.setWindowTitle("Нарезать видео"); progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setAutoClose(False); progress.setAutoReset(False); progress.setMinimumDuration(0)
        progress.setValue(0); progress.show()
        previous=self.store.transcripts_for_source(int(source_id))
        transcript_id=None
        source_path=os.path.normcase(str(Path(source["path"]).resolve()))
        for saved in previous:
            saved_path=os.path.normcase(str(Path(saved["source_path"]).resolve())) if saved["source_path"] else ""
            if saved_path != source_path: continue
            transcript,segments=self.store.transcript(int(saved["id"]))
            if transcript and segments:
                transcript_id=int(saved["id"]); break
        if transcript_id is not None:
            self.transcript_status.setText("Используется последняя сохранённая транскрипция.")
            progress.setValue(24)
            self._start_ollama_analysis(source,transcript_id,model,progress)
            return
        model_name=self.whisper_model.currentData(); device=self.whisper_device.currentData()
        self.transcript_status.setText("Транскрипция не найдена · запуск Faster-Whisper.")
        worker=TranscriptionWorker(Path(source["path"]),model_name,device)
        worker.progress.connect(lambda value,text:self._pipeline_transcription_progress(value,text,source["title"],progress))
        worker.completed.connect(lambda seg,elapsed,lang,actual:self._pipeline_transcription_complete(source,model_name,seg,elapsed,lang,actual,model,progress))
        worker.failed.connect(lambda reason:self._pipeline_transcription_failed(reason,progress))
        worker.cancelled.connect(lambda:self._pipeline_transcription_cancelled(progress))
        progress.canceled.connect(worker.cancel); worker.finished.connect(lambda:setattr(self,"transcription_worker",None))
        self.transcription_worker=worker; worker.start()

    @staticmethod
    def _pipeline_transcription_progress(value,text,title,progress):
        percent=min(23,int(value*.23))
        progress.setValue(percent)
        progress.setLabelText(f"Распознавание речи · {title}\n{text}")

    def _pipeline_transcription_failed(self,reason,progress):
        if getattr(self,"_active_processing_task_id",None):self.store.update_processing_task(self._active_processing_task_id,status="Ошибка",error=reason)
        self._pipeline_source_id=None; progress.close()
        QMessageBox.warning(self,"Распознавание не завершено",reason)

    def _pipeline_transcription_cancelled(self,progress):
        self._pipeline_source_id=None; progress.close()
        self.status.showMessage("Нарезка отменена на этапе распознавания речи",5000)

    def _pipeline_transcription_complete(self,source,whisper_model,segments,elapsed,language,device,model,progress):
        try:
            transcript_id=self.store.save_transcript(int(source["id"]),source["title"],source["path"],whisper_model,language,elapsed,segments)
        except Exception as exc:
            self._pipeline_source_id=None; progress.close(); QMessageBox.critical(self,"Не удалось сохранить транскрипцию",str(exc)); return
        self._refresh_analysis_sources()
        self._start_ollama_analysis(source,transcript_id,model,progress)

    def _start_ollama_analysis(self,source,transcript_id,model,progress=None):
        transcript,segments=self.store.transcript(int(transcript_id))
        self.store.set_setting("ollama_model",model)
        channel_id=getattr(self,"_active_processing_channel_id",source.get("channel_id",""))
        task_id=getattr(self,"_active_processing_task_id","")
        profile=getattr(self,"_active_processing_profile",{})
        run_id=self.store.create_analysis_run(int(source["id"]),int(transcript_id),source["title"],source["path"],model,0,
            channel_id,profile=profile,settings={"model":model},processing_task_id=task_id)
        if task_id:self.store.update_processing_task(task_id,status="Анализ Ollama")
        if progress is None:
            progress=QProgressDialog("Подготовка локального анализа…","Отменить",0,100,self)
            progress.setWindowTitle("Поиск моментов и создание клипов"); progress.setWindowModality(Qt.WindowModality.WindowModal); progress.setAutoClose(False); progress.setAutoReset(False); progress.setMinimumDuration(0)
        progress.setLabelText(f"Анализ Ollama · {source['title']}")
        worker=HighlightAnalysisWorker(
            self.store.path,dict(source),dict(transcript),[dict(s) for s in segments],model,
            self.ollama_context.value(),self.ollama_overlap.value(),run_id,
        )
        progress.canceled.connect(worker.cancel)
        worker.progress.connect(lambda value,text:self._pipeline_analysis_progress(value,text,progress))
        worker.candidate_saved.connect(self.refresh_clips)
        worker.completed.connect(lambda rid,count,elapsed:self._analysis_completed(rid,count,elapsed,progress))
        worker.cancelled.connect(lambda rid,count,elapsed:self._analysis_cancelled(rid,count,elapsed,progress))
        worker.failed.connect(lambda message,rid,count,elapsed:self._analysis_failed(message,rid,count,elapsed,progress))
        worker.finished.connect(lambda:setattr(self,"analysis_worker",None))
        self.analysis_worker=worker; progress.show(); worker.start()

    @staticmethod
    def _pipeline_analysis_progress(value,text,progress):
        percent=24+int(min(100,max(0,value))*.44)
        stage="Отбор интересных моментов" if value>=75 else "Анализ Ollama"
        progress.setValue(percent); progress.setLabelText(f"{stage}\n{text}")

    def _analysis_completed(self,run_id,count,elapsed,progress):
        self.refresh_clips(); self.refresh_home()
        progress.setValue(70); progress.setLabelText("Отбор интересных моментов · проверка кандидатов")
        self._start_automatic_clips(run_id,count,elapsed,progress)

    def _analysis_cancelled(self,run_id,count,elapsed,progress):
        self.refresh_clips(); self.refresh_home()
        self._start_automatic_clips(run_id,count,elapsed,progress,analysis_cancelled=True)

    def _analysis_failed(self,message,run_id,count,elapsed,progress):
        self.refresh_clips(); self.refresh_home()
        self._start_automatic_clips(run_id,count,elapsed,progress,analysis_error=message)

    def _start_automatic_clips(self,run_id,count,elapsed,progress,analysis_cancelled=False,analysis_error=""):
        candidates=[dict(row) for row in self.store.analysis_candidates(int(run_id))]
        if not candidates:
            progress.close(); self.refresh_clips(); self.refresh_home()
            self._pipeline_source_id=None
            if getattr(self,"_active_processing_task_id",None):self.store.update_processing_task(self._active_processing_task_id,status="Завершена")
            if analysis_error: QMessageBox.warning(self,"Анализ не завершён",f"{analysis_error}\n\nКандидаты не найдены.")
            else: QMessageBox.information(self,"Анализ завершён",f"Подходящих моментов: 0\nОбработано частей: кандидатов нет.")
            return
        worker=ClipBatchWorker(self.store.path,candidates,Path(self.folders["Clips"]))
        if getattr(self,"_active_processing_task_id",None):self.store.update_processing_task(self._active_processing_task_id,status="Создание нарезок")
        progress.setLabelText(f"Создание клипов · найдено моментов: {count}")
        progress.setValue(70); progress.setMaximum(100)
        worker.progress.connect(lambda done,total,text:(progress.setValue(70+int(29*done/max(1,total))),progress.setLabelText(f"{'Проверка готовых файлов' if 'Проверка' in text else 'Создание клипов'}\n{text}")))
        worker.item_status.connect(lambda cid,status,error:self.refresh_clips())
        worker.completed.connect(lambda summary:self._automatic_clips_finished(run_id,count,elapsed,summary,progress,analysis_error))
        worker.cancelled.connect(lambda summary:self._automatic_clips_finished(run_id,count,elapsed,summary,progress,analysis_error,True))
        progress.canceled.connect(worker.cancel)
        worker.finished.connect(lambda:setattr(self,"batch_clip_worker",None))
        self.batch_clip_worker=worker; worker.start()

    def _automatic_clips_finished(self,run_id,count,elapsed,summary,progress,analysis_error="",cancelled=False):
        progress.setValue(100); progress.setLabelText("Завершено")
        progress.close(); self._pipeline_source_id=None; self.refresh_clips(); self.refresh_finished(); self.refresh_home()
        task_id=getattr(self,"_active_processing_task_id",None)
        if task_id:self.store.update_processing_task(task_id,status="Нарезки готовы · ожидают монтажа",error=analysis_error)
        self._active_processing_task_id=None;self._active_processing_channel_id=None;self._active_processing_profile={}
        message=(f"Найдено моментов: {count}\nСоздано новых MP4: {summary['created']}\n"
                 f"Уже существовало или пропущено как дубликат: {summary['skipped']}\nОшибок создания: {summary['failed']}")
        try:
            diagnostics=self.store.analysis_run_diagnostics(int(run_id))
            run=diagnostics["run"]; chunks=diagnostics["chunks"]; candidates=diagnostics["candidates"]
            message+=(f"\n\nАнализ: {run.get('status','—')} · частей успешно "
                f"{chunks.get('completed') or 0}/{run.get('total_chunks') or 0} · ошибок частей {chunks.get('errors') or 0}"
                f"\nКандидатов после дедупликации: {candidates.get('unique_candidates') or 0} "
                f"(валидных ответов модели: {candidates.get('reported') or 0}) · "
                f"оценка 4+: {candidates.get('quality_candidates') or 0}")
        except Exception:
            log.exception("Could not build analysis diagnostics for run %s",run_id)
        if cancelled: message += "\n\nОбработка отменена. Уже готовые клипы сохранены."
        if analysis_error: message += f"\n\nОшибка Ollama: {analysis_error}\nРанее сохранённые кандидаты обработаны."
        self.status.showMessage(f"Автообработка завершена · создано {summary['created']} · ошибок {summary['failed']}",10000)
        QMessageBox.information(self,"Результат автоматической нарезки",message)

    def _clip_selection_changed(self, item):
        if item.column() != 0:
            return
        rows = self.store.clips()
        if item.row() < len(rows):
            with self.store.connect() as db:
                db.execute("UPDATE clips SET selected=? WHERE id=?", (int(item.checkState() == Qt.CheckState.Checked), rows[item.row()]["id"]))

    def refresh_home(self):
        if not hasattr(self, "home_counts"):
            return
        with self.store.connect() as db:
            self.home_counts["sources"].setText(str(db.execute("SELECT COUNT(*) FROM source_videos").fetchone()[0]))
            self.home_counts["clips"].setText(str(db.execute("SELECT COUNT(*) FROM physical_clips").fetchone()[0]))
            self.home_counts["finished"].setText(str(db.execute("SELECT COUNT(*) FROM finished_videos").fetchone()[0]))

    @staticmethod
    def _size(size):
        if size < 1024**3: return f"{size/1024**2:.1f} МБ"
        return f"{size/1024**3:.2f} ГБ"

    @staticmethod
    def _time(seconds):
        seconds=int(seconds); return f"{seconds//3600:02}:{(seconds//60)%60:02}:{seconds%60:02}" if seconds>=3600 else f"{seconds//60:02}:{seconds%60:02}"

    def _import_video(self):
        filenames,_=QFileDialog.getOpenFileNames(self,"Добавить исходные видео","","Видео (*.mp4 *.mov *.mkv *.webm *.avi *.m4v)")
        if not filenames:return
        self.import_workers=getattr(self,"import_workers",[])
        for filename in filenames:
            worker=VideoImportWorker(Path(filename),self.folders["References"])
            worker.completed.connect(self._import_complete); worker.failed.connect(self._import_failed)
            worker.finished.connect(lambda w=worker:self.import_workers.remove(w) if w in self.import_workers else None)
            self.import_workers.append(worker); worker.start()
        self.status.showMessage(f"Импорт и анализ: {len(filenames)} видео…")

    def _import_complete(self,path,metadata,thumbnail):
        try:
            self.store.add_source(Path(path),metadata,Path(thumbnail)); self.refresh_sources()
            self.status.showMessage(f"Импортировано: {Path(path).name} · {self._time(metadata['duration'])}",6000)
        except Exception as exc:
            log.exception("Saving video metadata failed"); QMessageBox.critical(self,"Ошибка базы видео",str(exc))

    def _import_failed(self,name,reason):
        log.error("Video import failed for %s: %s",name,reason)
        self.status.showMessage(f"Не удалось импортировать {name}",5000)
        QMessageBox.warning(self,"Видео не импортировано",f"{name}\n\n{reason}")

    def _open_folder(self,key):
        import os
        try: os.startfile(str(self.folders[key]))
        except Exception as exc: QMessageBox.warning(self,"Не удалось открыть папку",str(exc))

    def _change_folder(self,key):
        selected=QFileDialog.getExistingDirectory(self,"Выберите папку для "+key,str(self.folders[key]))
        if not selected: return
        path=Path(selected); path.mkdir(parents=True,exist_ok=True); self.folders[key]=path; self.folder_fields[key].setText(str(path))
        self.store.set_setting("folder_"+key,str(path))
        self.status.showMessage(f"Путь для {key} изменён. Существующие файлы не перемещались.",6000)

    def _choose_banner(self):
        filename,_=QFileDialog.getOpenFileName(self,"Выберите видео баннера","","Видео (*.mp4 *.mov *.mkv *.webm *.m4v)")
        if filename: self.banner_path.setText(filename)

    def _open_path(self, path):
        path=Path(path)
        if not path.exists():
            QMessageBox.warning(self,"Папка не найдена",f"Путь не существует:\n{path}"); return
        os.startfile(str(path))

    def _refresh_montage_clips(self):
        if not hasattr(self,"montage_clip"): return
        previous=self.montage_clip.currentData()
        self.montage_clip.blockSignals(True); self.montage_clip.clear()
        for item in self.store.physical_clips():
            path=Path(item["path"])
            if path.is_file():
                self.montage_clip.addItem(f"{item['title']} · {float(item['duration']):.1f} сек",int(item["id"]))
        if previous is not None:
            index=self.montage_clip.findData(previous)
            if index>=0:self.montage_clip.setCurrentIndex(index)
        self.montage_clip.blockSignals(False)
        self._montage_clip_changed()

    def _montage_clip_changed(self,*_):
        if not hasattr(self,"montage_clip_info"):return
        clip_id=self.montage_clip.currentData()
        if clip_id is None:
            self.montage_clip_info.setText("Нет доступных физических MP4. Создайте клип в разделе «Нарезки».")
            return
        clip=self.store.physical_clip(int(clip_id)); transcript,segments=self.store.transcript_for_physical_clip(int(clip_id))
        path=Path(clip["path"])
        self.montage_clip_info.setText(f"{path.name} · {float(clip['duration']):.2f} сек · " +
            (f"транскрипция {transcript['model']} · {len(segments)} сегментов" if transcript else "ТРАНСКРИПЦИЯ ОТСУТСТВУЕТ — сначала распознайте речь в «Исходниках»."))
        self.montage_clip_info.setStyleSheet("color:#a9d18e" if transcript else "color:#e8b65a")

    def _prepare_asmr(self):
        if self.asmr_worker and self.asmr_worker.isRunning():return
        folder=Path(self.asmr_dir.text())
        if not folder.is_dir():
            QMessageBox.warning(self,"Папка ASMR не найдена",f"Создайте или выберите папку с видео ASMR:\n{folder}"); return
        answer=QMessageBox.question(self,"Удалить звук у видео ASMR?",
            "Будут обработаны видеофайлы в этой папке. После проверки беззвучная версия заменит каждый исходник. "
            "При сбое оригинал будет восстановлен. Продолжить?",QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)
        if answer!=QMessageBox.StandardButton.Yes:return
        self.asmr_worker=AsmrPreparationWorker(folder)
        self.asmr_worker.progress.connect(self._asmr_progress)
        self.asmr_worker.completed.connect(self._asmr_done)
        self.asmr_worker.cancelled.connect(self._asmr_cancelled)
        self.montage_status.setText("Подготовка ASMR · проверка файлов…")
        self.cancel_montage_button.setEnabled(True); self.cancel_montage_button.setText("Отменить подготовку")
        self.asmr_worker.start()

    def _asmr_progress(self,current,total,message):
        self.montage_progress.setEnabled(True); self.montage_progress.setValue(int(current*100/max(1,total)))
        self.montage_status.setText(message)

    def _asmr_done(self,summary):
        self.cancel_montage_button.setEnabled(False); self.cancel_montage_button.setText("Отменить")
        self.montage_progress.setValue(100); self.montage_progress.setEnabled(False)
        msg=(f"Всего видео: {summary['total']}\nУже без звука: {summary['already_silent']}\n"
             f"Успешно обработано: {summary['processed']}\nПропущено: {summary['skipped']}\nОшибок: {len(summary['errors'])}")
        self.store.set_setting("asmr_preparation_last_run",json.dumps(summary,ensure_ascii=False))
        if summary["errors"]:msg += "\n\n"+"\n".join(summary["errors"][:8])
        self.montage_status.setText("Подготовка ASMR завершена. Видео будут перепроверяться перед монтажом.")
        QMessageBox.information(self,"Результат подготовки ASMR",msg)

    def _asmr_cancelled(self,summary):
        self.cancel_montage_button.setEnabled(False); self.cancel_montage_button.setText("Отменить")
        self.montage_progress.setEnabled(False)
        QMessageBox.information(self,"Подготовка отменена",f"Обработано: {summary['processed']}; ошибок: {len(summary['errors'])}. Уже завершённые файлы сохранены, незавершённый исходник оставлен.")

    def _montage_settings(self):
        return {"top_share":self.top_share.value(),"subtitles":self.subs.isChecked(),
                "subtitle_size":self.subtitle_font.value(),"subtitle_outline":self.subtitle_outline.value(),
                "subtitle_position":self.subtitle_position.value()}

    def _recover_consumed_montage_sources(self):
        """Finish filesystem cleanup after a crash between verified export and clip removal."""
        root=Path(self.folders["Clips"]).resolve()
        try: rows=self.store.montage_consumed_clips()
        except Exception:
            log.exception("Could not load clips awaiting post-montage cleanup")
            return
        if not rows:return
        from app.workers.montage import probe_media
        for raw in rows:
            clip=dict(raw); clip_id=int(clip["id"]); source=Path(clip["path"]).resolve()
            try:
                try:source.relative_to(root)
                except ValueError:
                    self.store.reset_montage_consumed(clip_id)
                    log.error("Refused cleanup outside Clips folder: clip_id=%s path=%s",clip_id,source)
                    continue
                finished=self.store.finished_for_clip(clip_id)
                if not finished or not Path(finished["path"]).is_file():
                    self.store.reset_montage_consumed(clip_id)
                    log.warning("Retained consumed source without a finished output record: clip_id=%s",clip_id)
                    continue
                info=probe_media(Path(finished["path"]))
                if not info["has_audio"] or (info["width"],info["height"])!=(1080,1920):
                    self.store.reset_montage_consumed(clip_id)
                    log.warning("Retained source because its finished output failed validation: clip_id=%s",clip_id)
                    continue
                if source.exists():source.unlink()
                self.store.delete_physical_clip(clip_id)
                log.info("Recovered post-montage cleanup: clip_id=%s",clip_id)
            except Exception:
                log.exception("Post-montage cleanup remains pending: clip_id=%s",clip_id)

    def _start_montage_queue(self):
        if self.montage_queue_worker and self.montage_queue_worker.isRunning():
            QMessageBox.information(self,"Очередь уже выполняется","Дождитесь завершения текущей очереди."); return
        if self.alternate_montage_worker and self.alternate_montage_worker.isRunning():
            QMessageBox.information(self,"Обработка уже выполняется","Дождитесь завершения очереди других нарезок."); return
        if self.montage_worker and self.montage_worker.isRunning():
            QMessageBox.information(self,"Монтаж уже выполняется","Дождитесь завершения текущего монтажа."); return
        if self.word_timestamp_worker and self.word_timestamp_worker.isRunning():
            QMessageBox.information(self,"Получение таймкодов выполняется","Дождитесь завершения текущей задачи."); return

        clips_root=Path(self.folders["Clips"]).resolve()
        banner=Path(self.banner_path.text()).resolve()
        asmr_folder=Path(self.asmr_dir.text()).resolve()
        settings=self._montage_settings()
        jobs=[]; already_mounted=0; missing=0; unsafe=0
        stamp=__import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
        for raw in self.store.physical_clips():
            clip=dict(raw); clip_id=int(clip["id"]); path=Path(clip["path"]).resolve()
            if not path.is_file():
                missing+=1
                continue
            try:
                path.relative_to(clips_root)
                if path.suffix.lower()!=".mp4": raise ValueError("не MP4")
            except ValueError:
                unsafe+=1
                continue

            existing=self.store.finished_for_clip(clip_id)
            if existing and Path(existing["path"]).is_file():
                try:
                    finished_info=__import__("app.workers.montage",fromlist=["probe_media"]).probe_media(Path(existing["path"]))
                    if finished_info["has_audio"] and (finished_info["width"],finished_info["height"])==(1080,1920):
                        already_mounted+=1
                        continue
                except Exception:
                    log.warning("Existing montage failed validation; queueing source clip %s",clip_id,exc_info=True)

            transcript,segments=self.store.transcript_for_physical_clip(clip_id)
            preflight_error=""
            if not transcript: preflight_error="Для клипа не найдена сохранённая транскрипция. Исходник сохранён."
            elif not segments: preflight_error="В транскрипции клипа нет сегментов. Исходник сохранён."
            words=(transcript or {}).get("word_timestamps",[])
            if not preflight_error and settings.get("subtitles",True) and not words:
                preflight_error="Для субтитров не найдены точные таймкоды слов; исходник сохранён."
            if not banner.is_file(): preflight_error=preflight_error or "Не найден видеофайл баннера."
            if not asmr_folder.is_dir(): preflight_error=preflight_error or "Не найдена папка ASMR."

            signature=""
            try:
                stat=path.stat(); bstat=banner.stat() if banner.is_file() else None
                signature_data={"version":5,"clip_id":clip_id,"main_size":stat.st_size,
                    "main_mtime":stat.st_mtime_ns,"banner_size":bstat.st_size if bstat else 0,
                    "banner_mtime":bstat.st_mtime_ns if bstat else 0,
                    "transcript_id":int(transcript["id"]) if transcript else 0,"settings":settings}
                signature=__import__("hashlib").sha256(json.dumps(signature_data,sort_keys=True).encode()).hexdigest()
            except Exception as exc:
                preflight_error=preflight_error or f"Не удалось подготовить данные клипа: {exc}"
            safe=re.sub(r"[^A-Za-z0-9А-Яа-я_-]+","_",str(clip["title"]))[:48].strip("_.") or "montage"
            channel_id=str(clip.get("channel_id") or "")
            channel=self.store.youtube_channel(channel_id) if channel_id else None
            finished_root=Path(channel["folder_path"]) if channel and channel["folder_path"] else Path(self.folders["Finished"])
            finished_root.mkdir(parents=True,exist_ok=True)
            output=finished_root/f"{safe}_CF{clip_id}_{stamp}_{uuid.uuid4().hex[:6]}.mp4"
            jobs.append({"clip":clip,"segments":[dict(s) for s in segments],
                "word_timestamps":[dict(w) for w in words],"settings":dict(settings),
                "banner_path":banner,"asmr_folder":asmr_folder,"output_path":output,
                "signature":signature,"channel_id":channel_id,"preflight_error":preflight_error})

        if not jobs:
            self.montage_status.setText("Нет ожидающих клипов.")
            QMessageBox.information(self,"Очередь монтажа",
                f"Ожидающих монтажа клипов: 0\nУже смонтировано: {already_mounted}\n"
                f"Записей без физического файла: {missing}\nЗаписей вне папки Clips: {unsafe}")
            return
        try:self._save_template()
        except Exception:log.exception("Could not save montage settings before queue")
        self.batch_montage_button.setEnabled(False)
        self.preview_button.setEnabled(False); self.export_button.setEnabled(False); self.montage_clip.setEnabled(False)
        self.cancel_montage_button.setEnabled(True); self.cancel_montage_button.setText("Отменить очередь")
        self.montage_progress.setEnabled(True); self.montage_progress.setValue(0)
        self.montage_status.setText(f"Очередь монтажа · 0 из {len(jobs)}")
        worker=MontageQueueWorker(self.store.path,clips_root,jobs)
        worker.progress.connect(self._montage_queue_progress)
        worker.item_finished.connect(self._montage_queue_item_finished)
        worker.completed.connect(lambda summary,already=already_mounted,miss=missing,bad=unsafe:
                                 self._montage_queue_completed(summary,already,miss,bad))
        worker.finished.connect(lambda current=worker:
            setattr(self,"montage_queue_worker",None) if self.montage_queue_worker is current else None)
        self.montage_queue_worker=worker
        worker.start()

    def _montage_queue_progress(self,done,total,title,pct,message):
        self.montage_progress.setValue(min(100,int((done*100+max(0,min(100,pct)))/max(1,total))))
        item_number=done if pct>=100 else done+1
        self.montage_status.setText(f"{item_number} из {total} · {title}\n{message}")

    def _montage_queue_item_finished(self,clip_id,message,success):
        self.status.showMessage(f"Клип #{clip_id}: {message}",10000)

    def _montage_queue_completed(self,summary,already_mounted,missing,unsafe):
        self.preview_button.setEnabled(True); self.export_button.setEnabled(True); self.batch_montage_button.setEnabled(True)
        self.montage_clip.setEnabled(True); self.cancel_montage_button.setEnabled(False); self.cancel_montage_button.setText("Отменить")
        self.montage_progress.setEnabled(False); self.montage_progress.setValue(100 if not summary["cancelled"] else self.montage_progress.value())
        self.montage_status.setText("Очередь завершена" if not summary["cancelled"] else "Очередь отменена; необработанные клипы сохранены.")
        self.refresh_clips(); self.refresh_finished(); self.refresh_home(); self._refresh_montage_clips()
        message=(f"Смонтировано: {summary['mounted']}\nОшибок: {summary['failed']}\n"
                 f"Уже смонтировано ранее: {already_mounted}\nЗаписей без физического MP4: {missing}\n"
                 f"Небезопасные пути (пропущено): {unsafe}\nУспешно удалённых исходных нарезок: {summary['removed_files']}")
        if summary["cancelled"]: message+="\n\nОчередь отменена. Успешные результаты сохранены, остальные клипы оставлены без изменений."
        failures=[r for r in summary["results"] if r["status"]=="error"]
        if failures:
            message+="\n\nОшибки:\n"+"\n".join(f"• {r['title']}: {r['error'][:180]}" for r in failures[:8])
        QMessageBox.information(self,"Итог массового монтажа",message)

    def _start_montage(self,preview=False):
        if self.montage_queue_worker and self.montage_queue_worker.isRunning():
            QMessageBox.information(self,"Очередь монтажа выполняется","Дождитесь завершения очереди или отмените её.");return
        if self.alternate_montage_worker and self.alternate_montage_worker.isRunning():
            QMessageBox.information(self,"Обработка уже выполняется","Дождитесь завершения очереди других нарезок.");return
        if self.montage_worker and self.montage_worker.isRunning():
            QMessageBox.information(self,"Монтаж уже выполняется","Дождитесь завершения текущей задачи."); return
        if self.word_timestamp_worker and self.word_timestamp_worker.isRunning():
            QMessageBox.information(self,"Получение таймкодов слов выполняется","Дождитесь завершения текущей задачи."); return
        clip_id=self.montage_clip.currentData()
        if clip_id is None:
            QMessageBox.warning(self,"Нет клипа","Сначала создайте физический клип в библиотеке «Нарезки».");return
        clip=self.store.physical_clip(int(clip_id)); main_path=Path(clip["path"])
        transcript,segments=self.store.transcript_for_physical_clip(int(clip_id))
        if not transcript:
            QMessageBox.warning(self,"Нет транскрипции","Сначала выберите исходник в разделе «Исходники» и выполните локальное распознавание Faster-Whisper. Монтаж без сохранённой транскрипции не запускается.");return
        if not segments:
            QMessageBox.warning(self,"Транскрипция пуста","Для выбранного фрагмента не найдено сегментов речи.");return
        banner=Path(self.banner_path.text())
        if not main_path.is_file() or not banner.is_file():
            QMessageBox.warning(self,"Не найдены входные файлы","Проверьте файл клипа и видео баннера.");return
        asmr_folder=Path(self.asmr_dir.text())
        if not asmr_folder.is_dir():
            QMessageBox.warning(self,"Папка ASMR не найдена",str(asmr_folder));return
        if self.subs.isChecked() and not transcript.get("word_timestamps"):
            self._request_clip_word_timestamps(int(clip_id),dict(clip),dict(transcript),
                                                [dict(s) for s in segments],main_path,preview)
            return
        from app.workers.montage import probe_media
        try:
            main_info=probe_media(main_path); banner_info=probe_media(banner)
            if not main_info["has_audio"]:raise RuntimeError("У выбранного клипа отсутствует звук.")
            if not banner_info["has_audio"]:raise RuntimeError("У рекламного видео отсутствует звук.")
            banner_count=max(1,__import__("math").ceil(main_info["duration"]/60))
            if banner_info["duration"] >= main_info["duration"]/banner_count:
                raise RuntimeError("Длительность баннера не позволяет корректно разместить вставки с требуемой частотой.")
        except Exception as exc:
            QMessageBox.warning(self,"Проверка входных файлов",str(exc));return
        settings=self._montage_settings()
        try:self._save_template()
        except Exception:log.exception("Could not save montage settings before render")
        if preview:
            output=app_data_dir()/"Previews"/f"preview_{clip_id}.mp4"
        else:
            stamp=__import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
            safe=re.sub(r"[^A-Za-z0-9А-Яа-я_-]+","_",clip["title"])[:48].strip("_.") or "montage"
            channel_id=str(clip.get("channel_id") or "")
            channel=self.store.youtube_channel(channel_id) if channel_id else None
            finished_root=Path(channel["folder_path"]) if channel and channel["folder_path"] else Path(self.folders["Finished"])
            finished_root.mkdir(parents=True,exist_ok=True)
            output=finished_root/f"{safe}_CF{clip_id}_{stamp}.mp4"
        if not preview:
            import hashlib
            stat=main_path.stat(); bstat=banner.stat()
            # Bump for the seam captions without a background and one-point font increase.
            signature_data={"version":5,"clip_id":int(clip_id),"main_size":stat.st_size,"main_mtime":stat.st_mtime_ns,
                "banner_size":bstat.st_size,"banner_mtime":bstat.st_mtime_ns,"transcript_id":int(transcript["id"]),
                "settings":settings}
            signature=hashlib.sha256(json.dumps(signature_data,sort_keys=True).encode()).hexdigest()
            old=self.store.finished_by_signature(signature)
            if old and Path(old["path"]).is_file():
                try:
                    info=probe_media(Path(old["path"]))
                    if info["has_audio"] and (info["width"],info["height"])==(1080,1920):
                        QMessageBox.information(self,"Монтаж уже сохранён",f"Этот клип с текущими настройками уже смонтирован:\n{old['path']}");return
                except Exception:pass
            self._current_montage={"preview":False,"clip_id":int(clip_id),"title":clip["title"],"signature":signature}
            self._current_montage={"preview":False,"clip_id":int(clip_id),"title":clip["title"],"signature":signature,"channel_id":channel_id}
        else:self._current_montage={"preview":True,"clip_id":int(clip_id)}
        self._montage_action="preview" if preview else "export"
        self.montage_worker=MontageWorker(main_path=main_path,asmr_folder=asmr_folder,banner_path=banner,
            output_path=output,segments=[dict(s) for s in segments],settings=settings,preview=preview,
            word_timestamps=[dict(w) for w in transcript["word_timestamps"]])
        self.montage_worker.progress.connect(self._montage_progress)
        self.montage_worker.completed.connect(self._montage_done)
        self.montage_worker.failed.connect(self._montage_failed)
        self.montage_worker.cancelled.connect(self._montage_cancelled)
        self.preview_button.setEnabled(False);self.export_button.setEnabled(False);self.cancel_montage_button.setEnabled(True)
        self.montage_progress.setEnabled(True);self.montage_progress.setValue(0)
        self.montage_status.setText("Предпросмотр монтажа…" if preview else "Экспорт итогового ролика…")
        self.montage_worker.start()

    def _request_clip_word_timestamps(self,clip_id,clip,transcript,segments,main_path,preview):
        """Refresh word-level times for legacy transcripts without changing their text."""
        model=str(transcript.get("model") or "small")
        preference=self.whisper_device.currentData() if hasattr(self,"whisper_device") else "auto"
        worker=TranscriptionWorker(main_path,model,preference,word_timestamps=True)
        self.word_timestamp_worker=worker
        progress=QProgressDialog(
            f"Клип: {clip['title']}\nМодель: {model}\nПолучение точных таймкодов слов…",
            "Отменить",0,100,self)
        progress.setWindowTitle("Синхронизация субтитров")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0);progress.setValue(0);progress.setAutoClose(False);progress.setAutoReset(False)
        worker.progress.connect(lambda value,message:(progress.setValue(value),progress.setLabelText(
            f"Клип: {clip['title']}\nМодель: {model}\n{message}")))
        worker.completed.connect(lambda recognized,elapsed,language,device:
            self._clip_word_timestamps_complete(clip_id,clip,transcript,segments,recognized,elapsed,device,preview,progress))
        worker.failed.connect(lambda message:self._clip_word_timestamps_failed(message,progress))
        worker.cancelled.connect(lambda:self._clip_word_timestamps_cancelled(progress))
        progress.canceled.connect(worker.cancel)
        self.montage_clip.setEnabled(False)
        self.preview_button.setEnabled(False);self.export_button.setEnabled(False)
        self.cancel_montage_button.setEnabled(True)
        self.montage_progress.setEnabled(True);self.montage_progress.setValue(0)
        self.montage_status.setText("Получение точных таймкодов слов для старой транскрипции…")
        progress.show();worker.start()

    def _clip_word_timestamps_complete(self,clip_id,clip,transcript,segments,recognized,elapsed,device,preview,progress):
        worker=self.word_timestamp_worker
        if worker:worker.wait()
        try:
            from app.services.word_alignment import align_existing_words
            recognized_words=[word for segment in recognized for word in segment.get("words",[])]
            local_words=align_existing_words(segments,recognized_words)
            offset=float(clip["start_time"])
            stored=[{"start":offset+word["start"],"end":offset+word["end"],"text":word["text"]}
                    for word in local_words]
            self.store.save_transcript_words(int(transcript["id"]),stored)
            progress.setValue(100);progress.close()
            self.word_timestamp_worker=None;self.montage_clip.setEnabled(True)
            self.montage_status.setText(f"Получены точные таймкоды для {len(local_words)} слов · {elapsed:.1f} сек · {device}")
            self._start_montage(preview=preview)
        except Exception as exc:
            progress.close();self.word_timestamp_worker=None;self.montage_clip.setEnabled(True)
            self._montage_controls_reset()
            self.montage_status.setText("Не удалось надёжно синхронизировать слова. Монтаж не запущен.")
            QMessageBox.warning(self,"Не удалось синхронизировать субтитры",str(exc))

    def _clip_word_timestamps_failed(self,message,progress):
        worker=self.word_timestamp_worker
        if worker:worker.wait()
        progress.close();self.word_timestamp_worker=None;self.montage_clip.setEnabled(True)
        self._montage_controls_reset();self.montage_status.setText("Не удалось получить точные таймкоды слов.")
        QMessageBox.warning(self,"Ошибка таймкодов субтитров",message)

    def _clip_word_timestamps_cancelled(self,progress):
        worker=self.word_timestamp_worker
        if worker:worker.wait()
        progress.close();self.word_timestamp_worker=None;self.montage_clip.setEnabled(True)
        self._montage_controls_reset();self.montage_status.setText("Получение таймкодов слов отменено.")

    def _montage_progress(self,value,message):
        self.montage_progress.setValue(value);self.montage_status.setText(message)

    def _montage_controls_reset(self):
        self.preview_button.setEnabled(True);self.export_button.setEnabled(True);self.cancel_montage_button.setEnabled(False)
        self.cancel_montage_button.setText("Отменить");self.montage_progress.setEnabled(False)
        if hasattr(self,"batch_montage_button"):self.batch_montage_button.setEnabled(True)
        if hasattr(self,"montage_clip"):self.montage_clip.setEnabled(True)

    def _montage_done(self,result):
        self._montage_controls_reset();self.montage_progress.setValue(100)
        if self._montage_action=="preview":
            self.montage_status.setText(f"Предпросмотр проверен · ASMR: {Path(result['asmr_path']).name} · баннеров: {result['banner_count']}")
            self._open_video_player(Path(result["path"]),auto_play=True,window_title="Предпросмотр смонтированного ролика")
            return
        info=self._current_montage
        try:
            self.store.save_finished_montage(info["title"],Path(result["path"]),result["duration"],info["clip_id"],info["signature"],channel_id=info.get("channel_id",""))
            task_id=self.store.processing_task_for_clip(int(info["clip_id"]))
            if task_id:self.store.update_processing_task(task_id,status="Завершена")
        except Exception as exc:
            log.exception("Could not save completed montage")
            QMessageBox.critical(self,"Файл готов, но запись не сохранена",f"MP4 сохранён и проверен, но SQLite не обновлена:\n{exc}\n\n{result['path']}");return
        self.refresh_finished();self.refresh_home()
        self.montage_status.setText(f"Готово · {result['resolution']} · {result['video_codec']} + {', '.join(result['audio_codecs'])} · {result['duration']:.2f} сек")
        QMessageBox.information(self,"Монтаж завершён",f"Итоговый MP4 проверен через FFprobe.\nДлительность: {result['duration']:.2f} сек\nРазмер: {result['resolution']}\nASMR: {Path(result['asmr_path']).name}\nБаннеров: {result['banner_count']}\nФайл:\n{result['path']}")

    def _montage_failed(self,message):
        self._montage_controls_reset();self.montage_status.setText("Ошибка монтажа. Исходные файлы сохранены.")
        log.error("Montage failed: %s",message);QMessageBox.warning(self,"Не удалось выполнить монтаж",message)

    def _montage_cancelled(self):
        self._montage_controls_reset();self.montage_status.setText("Монтаж отменён; неполный файл удалён.")

    def _cancel_montage(self):
        if self.asmr_worker and self.asmr_worker.isRunning():self.asmr_worker.cancel();return
        if self.word_timestamp_worker and self.word_timestamp_worker.isRunning():self.word_timestamp_worker.cancel();return
        if self.montage_queue_worker and self.montage_queue_worker.isRunning():self.montage_queue_worker.cancel();return
        if self.montage_worker and self.montage_worker.isRunning():self.montage_worker.cancel()

    def _play_finished(self,*_):
        row=self.finished_table.currentRow()
        if row<0:return
        path=Path(self.finished_table.item(row,5).data(Qt.ItemDataRole.UserRole) or self.finished_table.item(row,5).text())
        if path.is_file():self._open_video_player(path,auto_play=True,window_title="Готовое видео")
        else:QMessageBox.warning(self,"Файл недоступен",str(path))

    def _save_template(self):
        try:data=json.loads(self.store.get_setting("montage_template","{}"))
        except (ValueError,TypeError):data={}
        data.update({"top_share":self.top_share.value(),"subtitles":self.subs.isChecked(),
              "subtitle_font":self.subtitle_font.value(),"subtitle_outline":self.subtitle_outline.value(),
              "subtitle_position":self.subtitle_position.value(),"subtitle_layout_version":2,
              "banner_path":self.banner_path.text(),
              "asmr_dir":self.asmr_dir.text()})
        self.store.set_setting("montage_template",json.dumps(data,ensure_ascii=False))
        self.store.set_setting("montage_banner_path",self.banner_path.text())
        self.store.set_setting("montage_asmr_dir",self.asmr_dir.text())
        self.status.showMessage("Настройки шаблона сохранены",4000)

    def _load_template(self):
        raw=self.store.get_setting("montage_template")
        if raw:
            try:
                data=json.loads(raw)
                if "top_share" in data:self.top_share.setValue(int(data["top_share"]))
                self.subs.setChecked(bool(data.get("subtitles",True)))
                self.subtitle_font.setValue(int(data.get("subtitle_font",42)))
                self.subtitle_outline.setValue(int(data.get("subtitle_outline",4)))
                # Older templates stored a percent position inside the upper
                # video. The current control is a pixel offset from the seam.
                if int(data.get("subtitle_layout_version",0)) == 2:
                    self.subtitle_position.setValue(int(data.get("subtitle_position",0)))
                else:
                    self.subtitle_position.setValue(0)
                self.banner_path.setText(data.get("banner_path") or self.store.get_setting("montage_banner_path",""))
                self.asmr_dir.setText(data.get("asmr_dir") or self.store.get_setting("montage_asmr_dir",str(self.folders["Backgrounds"])))
                self.top_share_value.setText(f"{self.top_share.value()}%")
                self._refresh_montage_clips()
            except (ValueError, TypeError, json.JSONDecodeError):
                log.exception("Saved montage settings are invalid")

    def _delete_clip(self):
        row=self.clip_table.currentRow()
        if row<0: self.status.showMessage("Сначала выберите фрагмент",3000); return
        title=self.clip_table.item(row,1).text()
        answer=QMessageBox.question(self,"Удалить фрагмент?",f"Убрать «{title}» из списка?",QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)
        if answer==QMessageBox.StandardButton.Yes:
            item=self.store.clips()[row]
            with self.store.connect() as db: db.execute("DELETE FROM clips WHERE id=?",(item['id'],))
            self.refresh_clips(); self.status.showMessage("Фрагмент удалён",3000)

    def closeEvent(self, event):
        self._close_active_player()
        clip_worker=getattr(self,"clip_worker",None)
        if clip_worker and clip_worker.isRunning():
            clip_worker.cancel()
            clip_worker.wait()
        analysis_worker=getattr(self,"analysis_worker",None)
        if analysis_worker and analysis_worker.isRunning():
            analysis_worker.cancel()
            analysis_worker.wait()
        worker=getattr(self,"transcription_worker",None)
        if worker and worker.isRunning():
            worker.cancel()
            worker.wait()
        word_worker=getattr(self,"word_timestamp_worker",None)
        if word_worker and word_worker.isRunning():
            word_worker.cancel();word_worker.wait()
        for worker in getattr(self,"import_workers",[]):
            if worker.isRunning(): worker.wait()
        for worker in (getattr(self,"montage_worker",None),getattr(self,"asmr_worker",None)):
            if worker and worker.isRunning():worker.cancel();worker.wait()
        queue=getattr(self,"montage_queue_worker",None)
        if queue and queue.isRunning():queue.cancel();queue.wait()
        alternate_queue=getattr(self,"alternate_montage_worker",None)
        if alternate_queue and alternate_queue.isRunning():alternate_queue.cancel();alternate_queue.wait()
        for worker in (getattr(self,"shorts_check_worker",None),getattr(self,"shorts_download_worker",None),
                       getattr(self,"shorts_transcription_worker",None),getattr(self,"shorts_analysis_worker",None),
                       getattr(self,"shorts_montage_worker",None)):
            if worker and worker.isRunning():
                try:worker.cancel()
                except Exception:log.exception("Could not cancel URL Shorts worker on exit")
                worker.wait()
        super().closeEvent(event)
