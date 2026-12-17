"""Official YouTube API integration. OAuth material stays under AppData and is DPAPI protected."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time as time_module
import webbrowser
from datetime import datetime, timedelta, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from app.core.paths import app_data_dir

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]
TIMEZONE = ZoneInfo("Europe/Moscow")
_oauth_client_path = os.environ.get("CLIPFACTORY_YOUTUBE_CLIENT_JSON", "").strip()
CLIENT_JSON = (Path(_oauth_client_path).expanduser() if _oauth_client_path
               else app_data_dir() / "youtube_client_secret.json")
TOKEN_FILE = app_data_dir() / "youtube_token.dpapi"
log = logging.getLogger(__name__)


def _safe_oauth_detail(value) -> str:
    """Keep provider error text useful without retaining URLs or OAuth values."""
    value = " ".join(str(value or "").split())
    value = re.sub(r"https?://\S+", "[URL redacted]", value, flags=re.IGNORECASE)
    value = re.sub(r"(?i)(authorization_code|code|state|client_secret|access_token|refresh_token|"
                   r"code_verifier|code_challenge)=([^&\s]+)", r"\1=[redacted]", value)
    return value[:300]


class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Loopback callback that records only the URI in memory and never logs its query."""
    def do_GET(self):
        parsed = urlsplit(self.path)
        params = parse_qs(parsed.query, keep_blank_values=True)
        state_values = params.get("state", [])
        expected = str(getattr(self.server, "expected_state", ""))
        received = str(state_values[0]) if len(state_values) == 1 else ""
        if parsed.path != "/" or not expected or not hmac.compare_digest(received, expected):
            self._reply(400, "Authorization callback rejected", "The local authorization state did not match.")
            log.warning("OAuth callback rejected: invalid path or state")
            return
        self.server.authorization_response = f"http://127.0.0.1:{self.server.server_port}{self.path}"
        self.server.callback_event.set()
        if params.get("error"):
            error = str(params["error"][0])[:80]
            description = _safe_oauth_detail(params.get("error_description", [""])[0])
            self.server.provider_error = error
            self.server.provider_error_description = description
            self._reply(200, "Authorization canceled", "Return to ClipFactory to retry or choose another channel.")
            log.warning("OAuth callback returned error=%s description=%s", error,
                        description or "unavailable")
            return
        self._reply(200, "Authorization received", "Return to ClipFactory. You can close this window.")
        log.info("OAuth callback received and state verified")

    def _reply(self, status, title, message):
        body = ("<!doctype html><meta charset='utf-8'><title>" + title + "</title>"
                + "<h2>" + title + "</h2><p>" + message + "</p>").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler includes the full path, which contains OAuth code/state.
        log.debug("OAuth loopback callback request received")


def _run_desktop_oauth(flow, channel_name: str, authorization_callback=None,
                       cancel_event=None, timeout_seconds: int = 300):
    """Run one cancellable, state-checked Desktop OAuth flow on IPv4 loopback."""
    # google-auth-oauthlib logs the complete authorization URL at INFO from
    # run_local_server(). We build the flow explicitly, but keep that logger
    # quiet as a guard against future callers reintroducing secret-bearing URLs.
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
    server = HTTPServer(("127.0.0.1", 0), _OAuthCallbackHandler)
    server.timeout = 0.2
    server.callback_event = __import__("threading").Event()
    server.authorization_response = ""
    server.provider_error = ""
    server.provider_error_description = ""
    try:
        # Google documents a loopback IP URI with a dynamically selected port
        # and no path. A trailing slash is a different URI and can be rejected
        # after account selection as a malformed/mismatched redirect.
        flow.redirect_uri = f"http://127.0.0.1:{server.server_port}"
        server.oauth_redirect_uri = flow.redirect_uri
        auth_url, expected_state = flow.authorization_url(prompt="consent", access_type="offline")
        server.expected_state = str(expected_state)
        auth_parts = urlsplit(auth_url)
        params = parse_qs(auth_parts.query, keep_blank_values=True, strict_parsing=True)
        required = {"client_id", "redirect_uri", "response_type", "scope", "state",
                    "code_challenge", "code_challenge_method", "access_type", "prompt"}
        missing = sorted(required.difference(params))
        if missing:
            raise RuntimeError("OAuth-запрос не содержит обязательные параметры: " + ", ".join(missing))
        expected_client_id = getattr(flow, "client_config", {}).get("client_id", "")
        if (auth_parts.scheme != "https" or auth_parts.hostname != "accounts.google.com"
                or auth_parts.path not in ("/o/oauth2/auth", "/o/oauth2/v2/auth")
                or (expected_client_id and params.get("client_id") != [expected_client_id])):
            raise RuntimeError("Google OAuth endpoint или идентификатор Desktop-клиента некорректен.")
        if any(len(params.get(name, [])) != 1 for name in required):
            raise RuntimeError("OAuth-запрос содержит повторяющиеся или пустые обязательные параметры.")
        if (params.get("response_type") != ["code"] or params.get("access_type") != ["offline"]
                or params.get("prompt") != ["consent"]
                or params.get("redirect_uri") != [flow.redirect_uri]
                or params.get("code_challenge_method") != ["S256"]):
            raise RuntimeError("Параметры Desktop OAuth запроса некорректны; авторизация не запущена.")
        if set(params["scope"][0].split()) != set(SCOPES):
            raise RuntimeError("OAuth-запрос не содержит требуемые YouTube permissions.")
        template = "|".join((auth_parts.hostname or "", auth_parts.path,
                              hashlib.sha256(params["client_id"][0].encode("utf-8")).hexdigest(),
                              ",".join(sorted(params["scope"][0].split())), "code", "offline",
                              "consent", "S256"))
        template_id = hashlib.sha256(template.encode("utf-8")).hexdigest()[:16]
        log.info("OAuth request validated channel=%s client_type=installed endpoint=%s://%s%s "
                 "redirect_uri=%s response_type=code scopes=%s access_type=offline prompt=consent "
                 "state_length=%d pkce=S256 challenge_length=%d template_id=%s auth_url_logged=false",
                 channel_name, auth_parts.scheme, auth_parts.hostname, auth_parts.path,
                 flow.redirect_uri, ",".join(sorted(params["scope"][0].split())),
                 len(expected_state), len(params["code_challenge"][0]), template_id)
        log.info("OAuth browser phase started channel=%s", channel_name)
        if authorization_callback:
            authorization_callback(f"Ожидается вход Google для канала «{channel_name}»; локальный callback запущен.")
        try:
            opened = webbrowser.open(auth_url, new=1, autoraise=True)
        except Exception as exc:
            raise RuntimeError(f"Не удалось открыть браузер авторизации ({type(exc).__name__}).") from exc
        log.info("OAuth browser open requested for channel=%s result=%s", channel_name, bool(opened))
        if not opened:
            raise RuntimeError("Windows не смог открыть браузер. Откройте настройки браузера и повторите авторизацию.")
        deadline = time_module.monotonic() + max(1, int(timeout_seconds))
        while not server.callback_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                log.info("OAuth callback wait canceled by user channel=%s callback_received=false", channel_name)
                raise InterruptedError("Авторизация отменена пользователем.")
            remaining = deadline - time_module.monotonic()
            if remaining <= 0:
                raise TimeoutError("Истекло время ожидания ответа Google OAuth (5 минут).")
            server.timeout = min(0.2, remaining)
            server.handle_request()
        if server.provider_error:
            if server.provider_error == "access_denied":
                raise InterruptedError("Пользователь отменил разрешение Google OAuth.")
            detail = f" {server.provider_error_description}" if server.provider_error_description else ""
            raise RuntimeError(f"Google OAuth завершился ошибкой {server.provider_error}.{detail}")
        response = server.authorization_response.replace("http://", "https://", 1)
        log.info("OAuth callback phase complete channel=%s state=verified authorization_code=present",
                 channel_name)
        try:
            flow.fetch_token(authorization_response=response)
        except Exception as exc:
            # Never log exception bodies from OAuth libraries; they can contain
            # request data. The exception class identifies the failing stage.
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
            error_code = _safe_oauth_detail(getattr(exc, "error", ""))
            description = _safe_oauth_detail(getattr(exc, "description", ""))
            log.error("OAuth token exchange failed channel=%s http_status=%s error_code=%s "
                      "description=%s exception_type=%s",
                      channel_name, status if status is not None else "unavailable",
                      error_code or "unavailable", description or "unavailable", type(exc).__name__)
            detail = f" HTTP {status}." if status is not None else ""
            if error_code:
                detail += f" Код {error_code}."
            if description:
                detail += f" {description}"
            raise RuntimeError(f"Google OAuth: ошибка обмена кода на credentials.{detail}") from exc
        log.info("OAuth token exchange completed for channel=%s", channel_name)
        return flow.credentials
    except TimeoutError:
        log.error("OAuth authorization server did not return to loopback callback channel=%s", channel_name)
        raise
    finally:
        server.server_close()
        log.info("OAuth callback server closed for channel=%s", channel_name)


def channel_token_file(token_key: str | None = None) -> Path:
    if not token_key or token_key == "legacy":
        return TOKEN_FILE
    key = hashlib.sha256(str(token_key).encode("utf-8")).hexdigest()[:24]
    return app_data_dir() / f"youtube_token_{key}.dpapi"


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _protect(data: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("OAuth token encryption through Windows DPAPI is available only on Windows.")
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    inp = Blob(len(data), source); out = Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(inp), "ClipFactory YouTube OAuth", None, None, None, 1, ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
    source = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    inp = Blob(len(data), source); out = Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(inp), None, None, None, None, 1, ctypes.byref(out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save_credentials(creds, token_key: str | None = None) -> None:
    payload = creds.to_json().encode("utf-8")
    target_file = channel_token_file(token_key)
    target_file.parent.mkdir(parents=True, exist_ok=True)
    temp = target_file.with_suffix(".tmp")
    temp.write_bytes(_protect(payload))
    os.replace(temp, target_file)


def load_credentials(token_key: str | None = None):
    target_file = channel_token_file(token_key)
    # Backward compatibility: use and preserve the original ZONIQ DPAPI file.
    if not target_file.is_file() and token_key and target_file != TOKEN_FILE:
        if str(token_key).startswith("UC") and TOKEN_FILE.is_file():
            target_file = TOKEN_FILE
        else:
            import sqlite3
            from app.core.paths import app_data_dir
            db_path=app_data_dir()/"clipfactory.sqlite3"
            if db_path.is_file():
                try:
                    with sqlite3.connect(db_path) as db:
                        row=db.execute("SELECT token_key FROM youtube_channels WHERE channel_id=?",(str(token_key),)).fetchone()
                    if row and row[0]:
                        candidate=channel_token_file(str(row[0]))
                        if candidate.is_file():target_file=candidate
                except sqlite3.Error:
                    pass
    if not target_file.is_file():
        return None
    from google.oauth2.credentials import Credentials
    try:
        return Credentials.from_authorized_user_info(json.loads(_unprotect(target_file.read_bytes())), SCOPES)
    except Exception as exc:
        raise RuntimeError(f"Не удалось безопасно прочитать OAuth-токен из AppData: {exc}") from exc


def oauth_and_channel(force_reauth=False, authorization_callback=None, expected_channel_id="",
                      expected_channel_name="", token_key=None, cancel_event=None):
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    creds = None if force_reauth else load_credentials(token_key)
    newly_authorized = False
    refreshed_credentials = False
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        refreshed_credentials = True
    if not creds or not creds.valid:
        if not CLIENT_JSON.is_file():
            raise RuntimeError(f"Не найден OAuth Desktop JSON: {CLIENT_JSON}")
        try:
            client_data = json.loads(CLIENT_JSON.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("OAuth JSON не удалось прочитать как корректный файл Google credentials.") from exc
        if set(client_data) != {"installed"}:
            log.error("OAuth client rejected: expected Desktop installed client; root_keys=%s",
                      ",".join(sorted(client_data.keys())))
            raise RuntimeError("OAuth JSON должен быть типа Desktop app (installed), получен другой тип клиента.")
        installed = client_data["installed"]
        if not all(installed.get(key) for key in ("client_id", "client_secret", "auth_uri", "token_uri")):
            raise RuntimeError("В OAuth Desktop JSON отсутствуют обязательные поля клиента.")
        if installed.get("auth_uri") != "https://accounts.google.com/o/oauth2/auth":
            raise RuntimeError("OAuth JSON содержит неожиданный authorization endpoint Google.")
        if installed.get("token_uri") != "https://oauth2.googleapis.com/token":
            raise RuntimeError("OAuth JSON содержит неожиданный token endpoint Google.")
        log.info("OAuth client JSON validated type=installed configured_redirect_uris=%d client_id_logged=false",
                 len(installed.get("redirect_uris", [])))
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_JSON), SCOPES)
        creds = _run_desktop_oauth(flow, expected_channel_name or expected_channel_id or "YouTube",
                                   authorization_callback, cancel_event, timeout_seconds=300)
        newly_authorized = True
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    log.info("YouTube channel identification started channel_profile=%s method=channels.list mine=true",
             expected_channel_name or expected_channel_id or "unspecified")
    try:
        response = youtube.channels().list(part="id,snippet", mine=True, maxResults=50).execute()
    except Exception as exc:
        status = getattr(getattr(exc, "resp", None), "status", None)
        log.error("YouTube channels.list failed channel_profile=%s http_status=%s exception_type=%s",
                  expected_channel_name or expected_channel_id or "unspecified",
                  status if status is not None else "unavailable", type(exc).__name__)
        raise RuntimeError(f"OAuth завершён, но YouTube API channels.list завершился ошибкой "
                           f"(HTTP {status if status is not None else 'не получен'}).") from exc
    items = list(response.get("items", []))
    while response.get("nextPageToken"):
        response = youtube.channels().list(part="id,snippet", mine=True, maxResults=50,
                                           pageToken=response["nextPageToken"]).execute()
        items.extend(response.get("items", []))
    if not items:
        raise RuntimeError("Google OAuth завершён, но YouTube API не вернул канал для авторизованного пользователя.")
    channel = next((item for item in items if expected_channel_id and str(item.get("id", "")) == expected_channel_id), None)
    if channel is None and expected_channel_name:
        channel = next((item for item in items if str(item.get("snippet", {}).get("title", "")).strip().casefold()
                        == expected_channel_name.casefold()), None)
    if channel is None:
        if len(items) == 1:
            channel = items[0]
        else:
            channels = ", ".join(f"{x.get('snippet',{}).get('title','?')} ({x.get('id','?')})" for x in items)
            raise RuntimeError(f"OAuth вернул несколько каналов, целевой не определён однозначно: {channels}. Установите нужный канал как канал по умолчанию для сторонних приложений и повторите авторизацию.")
    title = str(channel.get("snippet", {}).get("title", ""))
    channel_id = str(channel.get("id", ""))
    if expected_channel_id and channel_id != expected_channel_id:
        raise RuntimeError(f"OAuth вернул канал ID {channel_id}, ожидался {expected_channel_id}. Канал не подключён.")
    if expected_channel_name and title.strip().casefold() != expected_channel_name.strip().casefold():
        raise RuntimeError(f"OAuth вернул канал «{title}» (ID {channel_id}), ожидался «{expected_channel_name}». Канал не подключён.")
    if len(channel_id) != 24 or not channel_id.startswith("UC"):
        raise RuntimeError("YouTube вернул некорректный channel ID; загрузка отменена.")
    # Persist newly obtained credentials only after the actual YouTube channel
    # has been identified and matched to the selected profile.
    if newly_authorized or refreshed_credentials:
        save_credentials(creds, token_key)
    log.info("YouTube channel identified title=%s channel_id=%s profile_match=verified",
             title, channel_id)
    return youtube, title, channel_id


def schedule_slots(count: int, now=None, today_slots=None, future_slots=None):
    """Return future local slots. Today gets up to three evenly spaced 30-minute slots."""
    now = (now or datetime.now(TIMEZONE)).astimezone(TIMEZONE)
    today_slots = today_slots or ["22:15", "22:45", "23:15"]
    future_slots = future_slots or ["10:00", "15:00", "20:00"]
    result = []
    for hm in today_slots:
        hh, mm = map(int, hm.split(":"))
        slot = datetime.combine(now.date(), time(hh, mm), TIMEZONE)
        if slot > now and len(result) < min(3, count):
            result.append(slot)
    day_offset = 1
    while len(result) < count:
        day = now.date() + timedelta(days=day_offset)
        for hm in future_slots:
            hh, mm = map(int, hm.split(":"))
            result.append(datetime.combine(day, time(hh, mm), TIMEZONE))
            if len(result) >= count:
                break
        day_offset += 1
    return result


def upload_video(youtube, path: Path, title: str, description: str, publish_at: datetime,
                 progress=None, session=None):
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError
    from google.auth.exceptions import TransportError
    from httplib2 import HttpLib2Error
    from time import sleep
    body = {"snippet": {"title": title[:100], "description": description[:5000], "categoryId": "20", "tags": ["CS2", "Counter-Strike 2", "ZONIQ"]},
            "status": {"privacyStatus": "private", "publishAt": publish_at.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"), "selfDeclaredMadeForKids": False}}
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    if session:
        request.resumable_uri = session
    response = None
    retry = 0
    while response is None:
        try:
            status, response = request.next_chunk(num_retries=5)
            if status and progress:
                progress(float(status.progress()), getattr(request, "resumable_uri", None))
        except HttpError as exc:
            if exc.resp.status not in (500, 502, 503, 504, 429):
                raise RuntimeError(f"YouTube API HTTP {exc.resp.status}: {exc.content[:800].decode('utf-8','replace')}") from exc
            retry += 1
            if retry > 6:
                raise
            sleep(min(60, 2 ** retry))
        except (TransportError, HttpLib2Error, OSError):
            retry += 1
            if retry > 6:
                raise
            sleep(min(60, 2 ** retry))
    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube не вернул video ID после загрузки.")
    return video_id


def poll_processing(youtube, video_id, progress=None, timeout_seconds=1800):
    import time as time_module
    started = time_module.time()
    while time_module.time() - started < timeout_seconds:
        item = youtube.videos().list(part="status,processingDetails", id=video_id).execute().get("items", [])
        if not item:
            raise RuntimeError("Загруженное видео не найдено при проверке обработки.")
        status = item[0].get("processingDetails", {}).get("processingStatus", "processing")
        if progress:
            progress(status)
        if status == "succeeded":
            return status
        if status in ("failed", "terminated"):
            raise RuntimeError(f"YouTube завершил обработку видео со статусом {status}.")
        time_module.sleep(20)
    return "processing"
