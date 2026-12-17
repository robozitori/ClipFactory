# Архитектура ClipFactory

## Слои проекта

- `main.py` запускает QApplication, подключает тему и открывает `MainWindow`.
- `app/ui/main_window.py` собирает навигацию и рабочие страницы. Тяжёлые задачи делегируются workers.
- `app/workers/` содержит `QThread`-задачи для импорта, Faster-Whisper, Ollama-анализа, рендеринга/очередей монтажа, обработки URL и YouTube.
- `app/services/` реализует медиа-проверки/миниатюры, распознавание, сегментацию и оценку кандидатов, запросы к Ollama и YouTube OAuth/API.
- `app/database/store.py` инкапсулирует SQLite, миграции схемы и методы чтения/записи.
- `app/core/` отвечает за постоянные пути и конфигурацию логирования; `app/ui/styles/` — тема и SVG-навигация.
- `assets/icons/` содержит иконку приложения; `vendor/ffmpeg/LICENSE.txt` хранит лицензионный текст FFmpeg. Бинарники FFmpeg локальны и исключены из Git.

## Поток данных

```text
PySide6 UI
  ├─ импортер/yt-dlp worker ──> FFprobe + FFmpeg ──> SQLite + thumbnails
  ├─ transcription worker ──> Faster-Whisper ──> transcripts/segments/words
  ├─ analysis worker ──> локальная Ollama ──> analysis_runs/candidates
  ├─ montage workers ──> FFmpeg ──> Finished library + physical files
  └─ YouTube worker ──> OAuth + YouTube Data API ──> publication queue
```

Вызовы передают workers путь к SQLite и сериализуемые данные, а UI получает сигналы прогресса/завершения. Пользовательские медиа не упаковываются в PyInstaller runtime.

## Хранение

`QStandardPaths.AppLocalDataLocation` задаёт постоянную локальную директорию. Там находятся `clipfactory.sqlite3`, журнал, кэш миниатюр, загруженные модели и Windows DPAPI OAuth-токены. Рабочие папки по умолчанию создаются под `Videos/ClipFactory`, а пути можно сохранить в настройках. OAuth Desktop JSON задаётся через `CLIPFACTORY_YOUTUBE_CLIENT_JSON` или размещается в AppData.

## База

Основные сущности SQLite: `source_videos`, `transcripts`, `transcript_segments`, `transcript_words`, `analysis_runs`, `highlight_candidates`, `physical_clips`, `alternate_clips`, `finished_videos`, `youtube_channels`, `youtube_publications`, `processing_tasks`, `settings`. Создание таблиц и эволюция схемы выполняются `Store`; до некоторых миграций используется резервное копирование через SQLite backup API. Физические MP4 и пользовательские данные не удаляются миграцией.

## Интеграционные границы

- FFmpeg/FFprobe запускаются локально как процессы.
- Faster-Whisper скачивает только выбранную модель и исполняется локально.
- Ollama вызывается по localhost.
- yt-dlp использует сеть только для получения исходного материала.
- YouTube OAuth/API передаёт запросы Google только после настройки пользователя. Credentials и идентификаторы каналов привязаны к отдельным профилям; фактический Channel ID сверяется с API.
