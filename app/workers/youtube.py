from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import logging
import re
import threading

from PySide6.QtCore import QThread, Signal

from app.database.store import Store
from app.services.youtube import (TIMEZONE, file_hash, oauth_and_channel,
                                  schedule_slots, upload_video)
from app.services.video_service import probe_video
from app.services.ollama import OllamaClient

log = logging.getLogger(__name__)


class YouTubeWorker(QThread):
    message = Signal(str)
    progress = Signal(int, int, str)
    connected = Signal(str, str)
    authorization_required = Signal(str)
    finished_scan = Signal(int, int, int)
    row_changed = Signal()
    failed = Signal(str)
    completed = Signal(str)

    def __init__(self, store_path: Path, operation: str, folder: Path | None = None,
                 item_ids: list[int] | None = None, force_reauth=False,
                 channel_id: str = "", token_key: str = "", legacy_folder: Path | None = None):
        super().__init__()
        self.store_path = Path(store_path)
        self.operation = operation
        self.folder = Path(folder) if folder else None
        self.item_ids = item_ids or []
        self.force_reauth = force_reauth
        self.channel_id = str(channel_id or "")
        self.token_key = str(token_key or channel_id or "")
        self.legacy_folder = Path(legacy_folder) if legacy_folder else None
        self._cancel_event = threading.Event()

    def cancel(self):
        """Cancel an active Desktop OAuth wait; other operations remain unchanged."""
        self._cancel_event.set()

    def _store(self):
        return Store(self.store_path)

    def run(self):
        try:
            if self.operation in ("connect", "scan", "publish", "refresh"):
                store = self._store()
                channel = store.youtube_channel(self.channel_id) if self.channel_id else None
                if not channel:
                    raise RuntimeError("Выберите зарегистрированный YouTube-канал перед операцией.")
                if self.operation != "connect" and not channel["authorized"]:
                    raise RuntimeError("Канал отключён или не авторизован. Сначала выполните «Авторизовать».")
                pending = str(channel["channel_id"]).startswith("pending:")
                youtube, title, channel_id = oauth_and_channel(
                    self.force_reauth, self.authorization_required.emit,
                    "" if pending else str(channel["channel_id"]), str(channel["name"]), self.token_key,
                    cancel_event=self._cancel_event,
                )
                if pending:
                    store.promote_youtube_channel(str(channel["channel_id"]), channel_id, title)
                elif channel_id != self.channel_id:
                    raise RuntimeError(f"API вернул другой канал ({channel_id}); целевой {self.channel_id}. Операция отменена.")
                store.set_youtube_channel_auth(channel_id, True)
                self.channel_id = channel_id
                self.connected.emit(title, channel_id)
                if self.operation == "connect":
                    self.completed.emit(f"Канал {title} ({channel_id}) проверен; OAuth сохранён локально с DPAPI.")
                    return
                if self.operation == "scan":
                    self._scan(store, channel_id)
                    return
                if self.operation == "refresh":
                    self._refresh_status(store, youtube, channel_id)
                    return
                self._publish(store, youtube, channel_id)
        except InterruptedError as exc:
            log.info("YouTube worker stopped for channel=%s operation=%s", self.channel_id, self.operation)
            self.completed.emit(str(exc))
        except Exception as exc:
            # Keep provider details in the UI but never persist arbitrary OAuth/HTTP payloads.
            log.error("YouTube worker failed for channel=%s operation=%s error_type=%s",
                      self.channel_id, self.operation, type(exc).__name__)
            try:
                if self.channel_id and not str(self.channel_id).startswith("pending:"):
                    self._store().set_youtube_channel_error(self.channel_id, str(exc))
            except Exception:
                pass
            self.failed.emit(str(exc))

    def _scan(self, store: Store, channel_id: str):
        channel = store.youtube_channel(channel_id)
        if not channel or not channel["authorized"]:
            raise RuntimeError("Этот канал не авторизован через YouTube API.")
        if not self.folder:
            self.folder = Path(channel["folder_path"])
        if not self.folder or not self.folder.is_dir():
            raise RuntimeError(f"Папка Finished не найдена: {self.folder}")
        roots = [self.folder]
        if self.legacy_folder and self.legacy_folder.is_dir() and self.legacy_folder.resolve() != self.folder.resolve():
            roots.append(self.legacy_folder)
        files = sorted({p.resolve() for root in roots for p in root.iterdir()
                        if p.is_file() and p.suffix.casefold() == ".mp4"}, key=lambda p:p.name.casefold())
        finished_rows = {str(Path(row["path"]).resolve()).casefold(): row for row in store.finished_videos()}
        success = failed = 0
        ollama = OllamaClient(timeout=30)
        model = store.get_setting("ollama_model", "qwen3:4b")
        for index, path in enumerate(files, 1):
            self.progress.emit(index - 1, len(files), f"Проверка {path.name}")
            try:
                media = probe_video(path)
                import subprocess
                from app.services.video_service import executable
                probe = subprocess.run([executable("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type",
                                        "-of", "json", str(path)], capture_output=True, timeout=60)
                streams = json.loads(probe.stdout.decode("utf-8", "replace")).get("streams", [])
                if probe.returncode or not any(s.get("codec_type") == "audio" for s in streams):
                    raise RuntimeError("Отсутствует пригодная аудиодорожка либо FFprobe сообщил об ошибке.")
                decode_check = subprocess.run([executable("ffmpeg"), "-hide_banner", "-v", "error", "-xerror",
                                               "-i", str(path), "-f", "null", "-"], capture_output=True, timeout=300)
                if decode_check.returncode:
                    detail = decode_check.stderr.decode("utf-8", "replace")[-600:]
                    raise RuntimeError(f"Полная проверка декодирования выявила повреждение: {detail}")
                digest = file_hash(path)
                row = finished_rows.get(str(path.resolve()).casefold())
                base_title = str(row["title"] if row else path.stem)
                context_title, transcript = store.youtube_context(int(row["id"]) if row else None)
                title, description = self._metadata(ollama, model, base_title, context_title, transcript, store, channel_id, digest)
                store.enqueue_youtube_file(digest, str(path.resolve()), channel_id, title, description,
                                           int(row["id"]) if row else None)
                success += 1
            except Exception as exc:
                failed += 1
                self.message.emit(f"Не пригоден к загрузке: {path.name} — {exc}")
            self.progress.emit(index, len(files), f"Проверено {index} из {len(files)}")
        existing = store.youtube_publications()
        now_local = datetime.now(TIMEZONE)
        first = now_local + timedelta(minutes=5)
        rounded_minute = ((first.minute + 4) // 5) * 5
        first = first.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=rounded_minute)
        dynamic_today = []
        for i in range(3):
            slot = first + timedelta(minutes=30 * i)
            if slot.date() == now_local.date() and slot.hour < 24:
                dynamic_today.append(slot.strftime("%H:%M"))
        slots_today = ",".join(dynamic_today)
        slots_future = store.get_setting(f"youtube_slots_future_{channel_id}",
                                         store.get_setting("youtube_slots_future", "10:00,15:00,20:00"))
        today = [x.strip() for x in slots_today.split(",") if x.strip()]
        future = [x.strip() for x in slots_future.split(",") if x.strip()]
        store.schedule_youtube_queue(channel_id, now_local, today, future)
        pending = sum(1 for x in store.youtube_publications() if x["channel_id"] == channel_id and x["status"] in ("Ожидает загрузки", "Загружен", "Запланирован", "Опубликован"))
        self.finished_scan.emit(success, failed, pending)
        self.row_changed.emit()
        self.completed.emit(f"Сканирование завершено: {success} пригодны, {failed} ошибок; очередь сохранена.")

    def _metadata(self, ollama, model, base_title, context_title, transcript, store, channel_id, digest):
        channel = store.youtube_channel(channel_id)
        try:
            profile = json.loads(channel["brand_profile_json"] or "{}") if channel else {}
        except (ValueError, TypeError):
            profile = {}
        brand = str(profile.get("name") or (channel["name"] if channel else "YouTube"))
        topic = str(profile.get("topic") or "")
        language = str(profile.get("language") or "ru")
        rules = str(profile.get("rules") or "")
        title_style = str(profile.get("title_style") or "")
        description_style = str(profile.get("description_style") or "")
        hashtags = str(profile.get("hashtags") or "")
        if transcript.strip():
            prompt = (f"Подготовь метаданные одного короткого ролика канала {brand}. Тематика: {topic}. Язык: {language}. "
                      f"Стиль заголовка: {title_style}. Стиль описания: {description_style}. Дополнительные правила: {rules}. "
                      f"Хештеги канала: {hashtags}. Используй только подтверждённое "
                      "в расшифровке; не выдумывай исход матча, игроков или события. Русский язык, цепляющий, но точный заголовок; "
                      "уникальный по смыслу. Описание 1-2 предложения, конкретное содержание. "
                      "Не добавляй ссылки или рекламные призывы. Верни JSON title и description.\n"
                      f"Стиль бренда: {store.get_setting('youtube_brand_style','Спокойный, точный CS2-контент')}\n"
                      f"Заголовок из ClipFactory: {base_title}\nМомент: {context_title}\nРасшифровка: {transcript[:10000]}")
            schema = {"type": "object", "properties": {"title": {"type": "string"}, "description": {"type": "string"}},
                      "required": ["title", "description"], "additionalProperties": False}
            try:
                raw = ollama.chat_stream(model, [{"role": "user", "content": prompt}], schema, 4096, lambda: False, num_predict=350)
                data = json.loads(raw)
                title = re.sub(r"\s+", " ", data["title"]).strip()[:100]
                description = re.sub(r"\s+", " ", data["description"]).strip()[:4900]
                if title and description:
                    # prevent exact title collisions already in this channel queue
                    prior = {x["title"].casefold() for x in store.youtube_publications() if x["channel_id"] == channel_id and x["file_hash"] != digest}
                    if title.casefold() in prior:
                        title = f"{title[:88]} · {digest[:6]}"
                    return title, description
            except Exception as exc:
                self.message.emit(f"Локальная Ollama не подготовила метаданные; использован безопасный fallback: {exc}")
        title = re.sub(r"[_]+", " ", context_title or base_title).strip()[:90]
        if not title:
            title = "Момент из CS2"
        suffix = hashtags or ("#CS2 #CounterStrike2" if topic.casefold() == "cs2" else "")
        description = f"{title}. {suffix}".strip()
        return title, description

    def _publish(self, store: Store, youtube, channel_id: str):
        selected = store.youtube_publications(channel_id)
        rows = [r for r in selected if r["channel_id"] == channel_id and r["status"] in
                ("Ожидает загрузки", "Требует повторной попытки", "Ошибка", "Загружается") and not r["video_id"]]
        if self.item_ids:
            rows = [r for r in rows if int(r["id"]) in self.item_ids]
        if not rows:
            self.completed.emit("Нет пригодных записей, ожидающих загрузки.")
            return
        for index, row in enumerate(rows, 1):
            path = Path(row["local_path"])
            if not path.is_file():
                store.youtube_update(row["id"], status="Ошибка", error="Локальный файл не найден; файл не удалялся.")
                self.row_changed.emit(); continue
            if file_hash(path) != row["file_hash"]:
                store.youtube_update(row["id"], status="Ошибка", error="Содержимое MP4 изменилось после проверки; загрузка остановлена.")
                self.row_changed.emit(); continue
            now = datetime.now(timezone.utc)
            try:
                publish_at = datetime.fromisoformat(row["upload_at_utc"]).astimezone(timezone.utc)
            except ValueError:
                publish_at = now - __import__('datetime').timedelta(seconds=1)
            if publish_at <= now:
                store.youtube_update(row["id"], status="Готов к загрузке", upload_at_utc="")
                resched_now = datetime.now(TIMEZONE)
                resched_first = resched_now + timedelta(minutes=5)
                resched_rounded = ((resched_first.minute + 4) // 5) * 5
                resched_first = resched_first.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=resched_rounded)
                store.schedule_youtube_queue(channel_id, resched_now,
                    [ (resched_first + timedelta(minutes=30*i)).strftime("%H:%M") for i in range(3)
                      if (resched_first + timedelta(minutes=30*i)).date() == resched_now.date()],
                    [x.strip() for x in store.get_setting(f"youtube_slots_future_{channel_id}",
                        store.get_setting("youtube_slots_future", "10:00,15:00,20:00")).split(",") if x.strip()])
                row = store.youtube_item(row["id"])
                publish_at = datetime.fromisoformat(row["upload_at_utc"]).astimezone(timezone.utc)
            if not store.youtube_claim_upload(row["id"]):
                self.message.emit(f"Пропуск {path.name}: другой экземпляр ClipFactory уже выполняет загрузку.")
                continue
            self.row_changed.emit()
            try:
                def on_progress(value, uri):
                    store.youtube_update(row["id"], progress=value, resumable_uri=uri or row["resumable_uri"])
                    self.progress.emit(index - 1, len(rows), f"Загрузка {path.name}: {value:.0%}")
                video_id = upload_video(youtube, path, row["title"], row["description"], publish_at,
                                        on_progress, row["resumable_uri"] or None)
                # Persist the ID immediately and transactionally. A later retry can never upload it again.
                store.youtube_mark_uploaded(row["id"], video_id, datetime.now(timezone.utc).isoformat())
                try:
                    found = youtube.videos().list(part="id,snippet,status,processingDetails", id=video_id).execute().get("items", [])
                    if not found or found[0].get("id") != video_id:
                        raise RuntimeError("videos.list не подтвердил созданное видео.")
                    actual_channel = found[0].get("snippet", {}).get("channelId", "")
                    if actual_channel != channel_id:
                        raise RuntimeError(f"Загруженное видео принадлежит каналу {actual_channel}, ожидался {channel_id}. Локальный файл оставлен.")
                    state = found[0].get("processingDetails", {}).get("processingStatus", "processing")
                    privacy = found[0].get("status", {}).get("privacyStatus", "")
                    api_time = found[0].get("status", {}).get("publishAt", "")
                    if privacy != "private" or not api_time:
                        raise RuntimeError("YouTube подтвердил ID, но видео не находится в приватном расписании.")
                    store.youtube_update(row["id"], status="Запланирован", processing_status=state, error="")
                    # Deletion is allowed only after the video ID is durable and verified by videos.list.
                    path.unlink()
                    store.youtube_update(row["id"], error="")
                except Exception as verify_exc:
                    store.youtube_update(row["id"], status="Загружен", processing_status="проверка ожидает повтора",
                                         error=f"ID сохранён ({video_id}), файл оставлен локально: {verify_exc}")
                self.message.emit(f"Загружен и подтверждён: {path.name} · video ID {video_id}")
            except Exception as exc:
                current = store.youtube_item(row["id"])
                # If the server returned an ID it is never safe to re-upload this item.
                status = "Требует повторной попытки" if not current["video_id"] else "Загружен"
                store.youtube_update(row["id"], status=status, error=str(exc)[:1500])
                self.message.emit(f"Ошибка {path.name}: {exc}")
            self.row_changed.emit()
            self.progress.emit(index, len(rows), f"Обработано {index} из {len(rows)}")
        self.completed.emit("Обработка очереди публикаций завершена.")

    def _refresh_status(self, store: Store, youtube, channel_id: str):
        rows = [r for r in store.youtube_publications(channel_id) if r["video_id"]]
        for index, row in enumerate(rows, 1):
            try:
                result = youtube.videos().list(part="id,status,processingDetails", id=row["video_id"]).execute().get("items", [])
                if not result:
                    raise RuntimeError("YouTube не вернул сохранённый video ID.")
                item = result[0]
                process = item.get("processingDetails", {}).get("processingStatus", "processing")
                privacy = item.get("status", {}).get("privacyStatus", "private")
                publish_at = item.get("status", {}).get("publishAt", "")
                if process in ("failed", "terminated"):
                    state = "Ошибка обработки YouTube"
                    error = f"Видео загружено (ID {row['video_id']}), но YouTube сообщает {process}."
                elif privacy == "public":
                    state = "Опубликован"; error = ""
                elif publish_at:
                    state = "Запланирован"; error = ""
                else:
                    state = "Загружен"; error = ""
                store.youtube_update(row["id"], status=state, processing_status=process, error=error)
            except Exception as exc:
                store.youtube_update(row["id"], error=f"Проверка статуса не выполнена: {exc}"[:1500])
            self.progress.emit(index, len(rows), f"Проверка YouTube: {index} из {len(rows)}")
            self.row_changed.emit()
        self.completed.emit(f"Статусы обновлены для {len(rows)} роликов.")
