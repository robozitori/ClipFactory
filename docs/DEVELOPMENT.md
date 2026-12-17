# Разработка и сборка

## Окружение

Требуется Windows 10/11 x64 и Python 3.10+. Используйте виртуальное окружение проекта:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Положите `ffmpeg.exe` и `ffprobe.exe` в `vendor/ffmpeg/bin/`. Эти бинарные файлы не версионируются; соблюдайте условия их сборки и распространения (см. `vendor/ffmpeg/LICENSE.txt`).

Запуск исходников: `python main.py`.

## Локальные сервисы

Для распознавания выбранная модель Faster-Whisper загружается по запросу. Для анализа запустите Ollama локально и установите модель, например `ollama pull qwen3:4b`. YouTube-функции требуют OAuth Desktop JSON, YouTube Data API v3 и пользователя с доступом к целевому каналу. Никогда не коммитьте клиентский JSON, токен, базу или медиа.

Путь OAuth JSON на запуск задаётся переменной `CLIPFACTORY_YOUTUBE_CLIENT_JSON`; для PowerShell используйте `$env:CLIPFACTORY_YOUTUBE_CLIENT_JSON='D:\private\client.json'`. Сам проект автоматически `.env` не читает.

## Проверки

Оформленного набора pytest/unittest в проекте нет. Доступны синтаксическая и импортная проверки:

```powershell
python -m compileall -q app main.py
python -c "import PySide6; from app.database.store import Store; from app.services import youtube, transcription, highlight_analysis; print('imports ok')"
```

Для проверки интеграций нужны локальные FFmpeg/FFprobe и Ollama; запуск YouTube OAuth требует реального тестового канала. Не запускайте публикацию в производственный канал для проверки сборки.

## PyInstaller

`build.bat` устанавливает зависимости, проверяет локальные FFmpeg/FFprobe и запускает `ClipFactory.spec`. Сборка `onedir` создаёт `dist/ClipFactory/ClipFactory.exe`. Не добавляйте `build/`, `dist/`, модели, Deno/Ollama/FFmpeg бинарники, видео или AppData в Git. При публикации новой версии повторно проверьте окно приложения на целевой Windows-машине.
