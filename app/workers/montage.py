"""Safe ASMR preparation and deterministic-timeline vertical montage workers."""
import json
import math
import os
import random
import re
import subprocess
import uuid
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from app.services.video_service import executable


SUPPORTED_VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm"}


def probe_media(path: Path) -> dict:
    path = Path(path).resolve()
    if not path.is_file():
        raise RuntimeError(f"Файл не найден: {path}")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    result = subprocess.run(
        [executable("ffprobe"), "-v", "error", "-show_entries",
         "format=duration,format_name:stream=codec_type,codec_name,width,height,duration,r_frame_rate,avg_frame_rate:stream_tags=rotate:stream_side_data=rotation",
         "-of", "json", str(path)], capture_output=True, timeout=90,
        creationflags=flags,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", "replace")[-1200:] or "FFprobe не прочитал файл.")
    data = json.loads(result.stdout.decode("utf-8", "replace"))
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise RuntimeError("В файле отсутствует видеодорожка.")
    duration = float(data.get("format", {}).get("duration") or 0)
    if duration <= 0:
        raise RuntimeError("FFprobe вернул некорректную длительность.")
    rate = (video.get("avg_frame_rate") or video.get("r_frame_rate") or "30/1").split("/")
    fps = float(rate[0]) / float(rate[1]) if len(rate) == 2 and float(rate[1]) else 30.0
    side_rotation = next((int(item["rotation"]) for item in video.get("side_data_list", []) if "rotation" in item), 0)
    tag_rotation = int(video.get("tags", {}).get("rotate", 0) or 0)
    return {"duration": duration, "video_duration": float(video.get("duration") or duration),
            "width": int(video["width"]), "height": int(video["height"]),
            "fps": fps, "format": data.get("format", {}).get("format_name", ""),
            "video_codec": video.get("codec_name", ""),
            "rotation": side_rotation or tag_rotation,
            "has_audio": any(s.get("codec_type") == "audio" for s in streams),
            "audio_codecs": [s.get("codec_name", "") for s in streams if s.get("codec_type") == "audio"]}


class AsmrPreparationWorker(QThread):
    progress = Signal(int, int, str)
    completed = Signal(object)
    cancelled = Signal(object)

    def __init__(self, folder: Path):
        super().__init__()
        self.folder = Path(folder)
        self._cancel = False
        self._process = None

    def cancel(self):
        self._cancel = True
        if self._process and self._process.poll() is None:
            self._process.terminate()

    def _run_ffmpeg(self, command):
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                         creationflags=flags)
        _, error = self._process.communicate()
        if self._cancel:
            raise InterruptedError
        if self._process.returncode:
            raise RuntimeError(error.decode("utf-8", "replace")[-1600:])

    def run(self):
        files = sorted(p for p in self.folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_VIDEO) if self.folder.is_dir() else []
        counts = {"total": len(files), "already_silent": 0, "processed": 0, "skipped": 0, "errors": []}
        for i, source in enumerate(files):
            if self._cancel:
                break
            self.progress.emit(i, len(files), f"Проверка ASMR · {source.name}")
            temp = source.with_name(f".{source.stem}.{uuid.uuid4().hex}.silent{source.suffix}")
            backup = source.with_name(f".{source.name}.{uuid.uuid4().hex}.backup")
            try:
                before = probe_media(source)
                if not before["has_audio"]:
                    counts["already_silent"] += 1
                    counts["skipped"] += 1
                    continue
                common = [executable("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(source.resolve()), "-map", "0:v:0", "-map_metadata", "0", "-map_chapters", "0", "-an"]
                self._run_ffmpeg(common + ["-c:v", "copy", str(temp)])
                try:
                    after = probe_media(temp)
                    if after["has_audio"]:
                        raise RuntimeError("После обработки осталась аудиодорожка.")
                except Exception:
                    temp.unlink(missing_ok=True)
                    self._run_ffmpeg(common + ["-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", str(temp)])
                    after = probe_media(temp)
                tolerance = max(.25, before["duration"] * .002)
                if after["has_audio"] or abs(after["duration"] - before["duration"]) > tolerance:
                    raise RuntimeError("Проверка FFprobe не подтвердила беззвучный файл с сохранённой длительностью.")
                if (after["width"], after["height"]) != (before["width"], before["height"]):
                    raise RuntimeError("Разрешение видео изменилось; оригинал оставлен без изменений.")
                if before["fps"] and abs(after["fps"] - before["fps"]) > max(.1, before["fps"] * .01):
                    raise RuntimeError("Частота кадров видео изменилась; оригинал оставлен без изменений.")
                if after["rotation"] != before["rotation"]:
                    raise RuntimeError("Ориентация видео изменилась; оригинал оставлен без изменений.")
                if self._cancel:
                    raise InterruptedError
                os.replace(source, backup)
                try:
                    os.replace(temp, source)
                    checked = probe_media(source)
                    if checked["has_audio"] or abs(checked["duration"] - before["duration"]) > tolerance:
                        raise RuntimeError("Контроль после замены не пройден.")
                except Exception:
                    source.unlink(missing_ok=True)
                    os.replace(backup, source)
                    raise
                backup.unlink(missing_ok=True)
                counts["processed"] += 1
            except InterruptedError:
                break
            except Exception as exc:
                counts["errors"].append(f"{source.name}: {exc}")
                counts["skipped"] += 1
            finally:
                temp.unlink(missing_ok=True)
                # A backup is retained if restoring it was itself impossible.
                if backup.exists() and source.exists():
                    backup.unlink(missing_ok=True)
                self.progress.emit(i + 1, len(files), f"ASMR · {i + 1}/{len(files)}")
        counts["cancelled"] = self._cancel
        (self.cancelled if self._cancel else self.completed).emit(counts)


def _ass_time(seconds: float) -> str:
    cs = max(0, int(round(seconds * 100)))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6_000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def _escape_subtitle_path(path: Path) -> str:
    # FFmpeg's filter parser on Windows can silently ignore a quoted absolute
    # drive path in filter_complex.  Use the unique SRT basename and set Popen's
    # cwd to its containing directory instead.
    return path.name


class MontageWorker(QThread):
    progress = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, *, main_path: Path, asmr_folder: Path, banner_path: Path,
                 output_path: Path, segments: list[dict], settings: dict, preview=False,
                 word_timestamps: list[dict] | None = None,
                 source_interval: tuple[float, float] | None = None,
                 karaoke_subtitles: bool = False, caption_settings: dict | None = None):
        super().__init__()
        self.main_path, self.asmr_folder = Path(main_path), Path(asmr_folder)
        self.banner_path, self.output_path = Path(banner_path), Path(output_path)
        self.segments, self.settings, self.preview = segments, dict(settings), preview
        self.word_timestamps = [dict(word) for word in (word_timestamps or [])]
        self.source_interval = tuple(map(float, source_interval)) if source_interval else None
        self.karaoke_subtitles = bool(karaoke_subtitles)
        self.caption_settings = dict(caption_settings or {})
        self._cancel = False
        self._process = None
        self.selected_asmr = None
        self._srt_path = None
        self.result_payload = None
        self.error_message = ""
        self.cancelled_flag = False

    def cancel(self):
        self._cancel = True
        if self._process and self._process.poll() is None:
            self._process.terminate()

    def _check_cancel(self):
        if self._cancel:
            raise InterruptedError

    def _make_subtitles(self, ad_positions: list[float], ad_duration: float,
                        subtitle_size: int, subtitle_outline: int,
        center_y: int, karaoke: bool = False, caption_settings: dict | None = None) -> Path:
        """Write one-line, <=3-word captions at actual word-level speech times."""
        words = sorted((w for w in self.word_timestamps
                        if str(w.get("text", "")).strip()
                        and float(w.get("end", 0)) > float(w.get("start", 0))),
                       key=lambda w: (float(w["start"]), float(w["end"])))
        if not words:
            raise RuntimeError("У транскрипции нет точных таймкодов слов. Обновите распознавание речи.")

        # Split a word that straddles the insertion so its caption is never
        # displayed over the ad. The word remains captioned on both sides.
        pieces = []
        for word in words:
            start, end = float(word["start"]), float(word["end"])
            cuts = [p for p in ad_positions if start < p < end]
            cursor = start
            for point in cuts:
                if point - cursor >= .035:
                    pieces.append({"start": cursor, "end": point, "text": str(word["text"]), "cut": True})
                cursor = point
            if end - cursor >= .035:
                pieces.append({"start": cursor, "end": end, "text": str(word["text"]), "cut": bool(cuts)})

        max_chars = max(12, int(990 / max(1, subtitle_size * .62)))
        groups, current = [], []
        def flush():
            nonlocal current
            if current:
                groups.append(current)
                current = []

        for word in pieces:
            start, end = float(word["start"]), float(word["end"])
            text = str(word["text"]).strip()
            if current:
                previous = current[-1]
                gap = start - float(previous["end"])
                crosses_ad = any(float(previous["end"]) <= p <= start for p in ad_positions)
                terminal = bool(re.search(r"[.!?…][\"»’']?$", str(previous["text"]).strip()))
                length = sum(len(str(item["text"]).strip()) for item in current) + len(text) + len(current)
                if (len(current) >= 3 or length > max_chars or gap > .38
                        or terminal or crosses_ad or word.get("cut")):
                    flush()
            current.append(word)
            if word.get("cut"):
                flush()
        flush()

        cues = []
        caption_settings = caption_settings or {}
        highlight = str(caption_settings.get("highlight_color", "yellow")).lower()
        highlight_ass = {"yellow": "&H0000FFFF", "red": "&H000000FF", "green": "&H0000FF00"}.get(highlight, "&H0000FFFF")
        font_name = re.sub(r"[{},\r\n]", "", str(caption_settings.get("font", "Arial")))[:80] or "Arial"
        for group in groups:
            source_start, source_end = float(group[0]["start"]), float(group[-1]["end"])
            start = source_start + ad_duration * sum(p <= source_start for p in ad_positions)
            end = source_end + ad_duration * sum(p < source_end for p in ad_positions)
            if end <= start:
                continue
            if karaoke:
                # Reveal words one by one while retaining a short phrase for context.
                for position, active in enumerate(group):
                    word_start = float(active["start"])
                    next_word = group[position + 1] if position + 1 < len(group) else None
                    word_end = min(float(active["end"]), float(next_word["start"])) if next_word else float(active["end"])
                    cue_start = word_start + ad_duration * sum(p <= word_start for p in ad_positions)
                    cue_end = word_end + ad_duration * sum(p < word_end for p in ad_positions)
                    cue_end = max(cue_end, cue_start + .045)
                    visible = []
                    for j, word in enumerate(group[:position + 1]):
                        clean = str(word["text"]).replace("{", "(").replace("}", ")").replace(",", "，").strip()
                        visible.append(f"{{\\c{highlight_ass}}}{clean}{{\\c&H00FFFFFF&}}" if j == position else clean)
                    if visible:
                        cues.append(f"Dialogue: 0,{_ass_time(cue_start)},{_ass_time(cue_end)},Default,,0,0,0,,{' '.join(visible)}")
            else:
                text = " ".join(str(word["text"]).strip() for word in group)
                # SRT is one physical line per cue; wrap is disabled again in libass.
                cues.append(
                    f"Dialogue: 0,{_ass_time(start)},{_ass_time(max(end, start + .045))},"
                    f"Default,,0,0,0,,{text.replace(chr(10), ' ').replace(chr(13), ' ')}"
                )
        if not cues:
            raise RuntimeError("Не удалось сформировать субтитры из точных таймкодов слов.")
        folder = self.output_path.parent
        folder.mkdir(parents=True, exist_ok=True)
        self._srt_path = folder / f".{self.output_path.stem}.{uuid.uuid4().hex}.ass"
        margin_v = max(0, min(1920, 1920 - int(center_y)))
        header = (
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n"
            "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Default,{font_name},{subtitle_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
            f"-1,0,0,0,100,100,0,0,1,{subtitle_outline},0,2,24,24,{margin_v},1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        self._srt_path.write_text(header + "\n".join(cues) + "\n", encoding="utf-8-sig")
        return self._srt_path

    def run(self):
        temp = self.output_path.with_name(f".{self.output_path.stem}.{uuid.uuid4().hex}.partial.mp4")
        try:
            self.progress.emit(1, "Проверка исходного клипа и дорожек")
            if not self.main_path.is_file() or not self.banner_path.is_file():
                raise RuntimeError("Исходный клип или рекламный баннер не найден.")
            main, banner = probe_media(self.main_path), probe_media(self.banner_path)
            if not main["has_audio"]:
                raise RuntimeError("В основном клипе нет аудиодорожки для сохранения.")
            if not banner["has_audio"]:
                raise RuntimeError("В баннере отсутствует обязательная аудиодорожка.")
            if self.source_interval:
                source_start, source_end = self.source_interval
                if (not math.isfinite(source_start) or not math.isfinite(source_end)
                        or source_start < 0 or source_end > main["duration"] + .05
                        or source_end - source_start < 20 or source_end - source_start > 60):
                    raise RuntimeError("Интервал Shorts должен быть корректным и длиться от 20 до 60 секунд.")
                duration = source_end - source_start
            else:
                source_start, duration = 0.0, main["duration"]
            ad_duration = banner["duration"]
            # One insertion for each source minute; centers ensure no overlap and
            # leave both source intervals around each ad intact.
            ad_count = max(1, math.ceil(duration / 60.0))
            ad_positions = [duration * (i + .5) / ad_count for i in range(ad_count)]
            if ad_count > 1 and ad_duration >= duration / ad_count:
                raise RuntimeError("Длительность баннера не помещается между обязательными вставками.")
            if ad_count == 1 and ad_duration >= duration:
                raise RuntimeError("Баннер длиннее основного клипа и не может быть встроен без потери смысла.")

            eligible = []
            candidates = [p for p in self.asmr_folder.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_VIDEO]
            for candidate in candidates:
                self._check_cancel()
                try:
                    info = probe_media(candidate)
                    if not info["has_audio"] and info["duration"] + .05 >= duration:
                        eligible.append(candidate)
                except Exception:
                    continue
            if not eligible:
                raise RuntimeError("В папке ASMR нет беззвучного исправного видео, которое целиком покрывает клип. Сначала подготовьте ASMR.")
            self.selected_asmr = random.SystemRandom().choice(eligible)
            asmr_info = probe_media(self.selected_asmr)
            if asmr_info["has_audio"] or asmr_info["duration"] + .05 < duration:
                raise RuntimeError("Повторная проверка выбранного ASMR не пройдена.")

            top_share = max(30, min(70, int(self.settings.get("top_share", 50))))
            top_h = int(1920 * top_share / 100) // 2 * 2
            bottom_h = 1920 - top_h
            fps = max(24, min(60, int(round(main["fps"] or 30))))
            self.progress.emit(8, f"Случайный ASMR выбран: {self.selected_asmr.name}")

            # Inputs: main video+audio, silent ASMR video, banner video+audio.
            filter_parts, video_labels, audio_labels = [], [], []
            subtitle_file = None
            # Raise the current rendered size by exactly one UI point while
            # retaining the user's saved size as the base setting.
            subtitle_size = max(19, min(65, int(self.settings.get("subtitle_size", 42)) + 1))
            subtitle_outline = max(2, min(10, int(self.settings.get("subtitle_outline", 4))))
            subtitle_offset = max(-240, min(240, int(self.settings.get("subtitle_position", 0))))
            center_y = max(80, min(1840, top_h + subtitle_offset))
            if self.karaoke_subtitles and self.caption_settings.get("position_y") is not None:
                center_y = max(80, min(1840, int(self.caption_settings["position_y"])))
            if self.settings.get("subtitles", True):
                subtitle_file = self._make_subtitles(
                    ad_positions, ad_duration, subtitle_size, subtitle_outline, center_y,
                    karaoke=self.karaoke_subtitles, caption_settings=self.caption_settings,
                )
            cursor = 0.0
            event_list = []
            for p in ad_positions:
                if p > cursor: event_list.append(("content", cursor, p))
                event_list.append(("ad", p, p + ad_duration))
                cursor = p
            if cursor < duration: event_list.append(("content", cursor, duration))
            for idx, event in enumerate(event_list):
                self._check_cancel()
                if event[0] == "content":
                    _, start, end = event
                    if end <= start + .001: continue
                    main_start, main_end = source_start + start, source_start + end
                    filter_parts.append(f"[0:v]trim=start={main_start:.6f}:end={main_end:.6f},setpts=PTS-STARTPTS,fps={fps},scale=1080:{top_h}:force_original_aspect_ratio=increase,crop=1080:{top_h},setsar=1[p{idx}]")
                    filter_parts.append(f"[1:v]trim=start={start:.6f}:end={end:.6f},setpts=PTS-STARTPTS,fps={fps},scale=1080:{bottom_h}:force_original_aspect_ratio=increase,crop=1080:{bottom_h},setsar=1[b{idx}]")
                    filter_parts.append(f"[p{idx}][b{idx}]vstack=inputs=2[v{idx}]")
                    filter_parts.append(f"[0:a]atrim=start={main_start:.6f}:end={main_end:.6f},asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]")
                    video_labels.append(f"[v{idx}]"); audio_labels.append(f"[a{idx}]")
                else:
                    _, point, _ = event
                    source_point = source_start + point
                    # Freeze both images at the ad boundary; blur only primary
                    # content, and keep the banner itself sharp and dominant.
                    frame = 1.0 / fps
                    # Start at the insertion timestamp and retain the first
                    # available frame. A one-frame time window can be empty
                    # when the timestamp falls between source frame PTS values.
                    filter_parts.append(f"[0:v]trim=start={source_point:.6f},setpts=PTS-STARTPTS,trim=end_frame=1,tpad=stop_mode=clone:stop_duration={ad_duration:.6f},trim=duration={ad_duration:.6f},fps={fps},scale=1080:{top_h}:force_original_aspect_ratio=increase,crop=1080:{top_h},gblur=sigma=28,setsar=1[ap{idx}]")
                    filter_parts.append(f"[1:v]trim=start={point:.6f},setpts=PTS-STARTPTS,trim=end_frame=1,tpad=stop_mode=clone:stop_duration={ad_duration:.6f},trim=duration={ad_duration:.6f},fps={fps},scale=1080:{bottom_h}:force_original_aspect_ratio=increase,crop=1080:{bottom_h},gblur=sigma=28,setsar=1[ab{idx}]")
                    filter_parts.append(f"[ap{idx}][ab{idx}]vstack=inputs=2[base{idx}]")
                    filter_parts.append(f"[2:v]trim=duration={ad_duration:.6f},setpts=PTS-STARTPTS,scale=960:720:force_original_aspect_ratio=decrease,pad=960:720:(ow-iw)/2:(oh-ih)/2,setsar=1[bn{idx}]")
                    filter_parts.append(f"[base{idx}][bn{idx}]overlay=(W-w)/2:(H-h)/2:shortest=1[v{idx}]")
                    filter_parts.append(f"[2:a]atrim=duration={ad_duration:.6f},asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[a{idx}]")
                    video_labels.append(f"[v{idx}]"); audio_labels.append(f"[a{idx}]")
            if not video_labels:
                raise RuntimeError("Не получилось построить временную шкалу монтажа.")
            # Keep the video and audio timelines independent. The segment video
            # filters quantize duration to whole frames (`fps`), while the audio
            # trims retain sample-accurate durations. A combined A/V concat uses
            # the longest stream in each segment to advance both timelines; that
            # can shift or replace audio around an insertion even though FFprobe
            # reports a healthy output. Concatenating each medium separately
            # preserves source-time audio on both sides of the ad.
            video_inputs = "".join(video_labels)
            audio_inputs = "".join(audio_labels)
            filter_parts.append(f"{video_inputs}concat=n={len(video_labels)}:v=1:a=0[vout]")
            filter_parts.append(f"{audio_inputs}concat=n={len(audio_labels)}:v=0:a=1[aout]")
            output_video = "[vout]"
            if subtitle_file:
                filter_parts.append(
                    f"[vout]subtitles=filename='{_escape_subtitle_path(subtitle_file)}'[vsub]"
                )
                output_video = "[vsub]"

            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            width, height, crf = (540, 960, "27") if self.preview else (1080, 1920, "19")
            # Render filters at the requested final aspect. Preview is a low-res
            # real composition with all effects, not a playback of the source.
            graph = ";".join(filter_parts)
            # Keep output at exact resolution even for preview; this lets the same
            # composition graph be exercised in both workflows.
            command = [executable("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
                       "-i", str(self.main_path.resolve()), "-i", str(self.selected_asmr.resolve()), "-i", str(self.banner_path.resolve()),
                       "-filter_complex", graph, "-map", output_video, "-map", "[aout]", "-r", str(fps),
                       "-c:v", "libx264", "-preset", "veryfast" if self.preview else "medium", "-crf", crf,
                       "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                       "-progress", "pipe:1", "-nostats", str(temp)]
            self.progress.emit(12, "Рендер композиции · проверка FFmpeg")
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             text=True, encoding="utf-8", errors="replace", creationflags=flags,
                                             cwd=str((subtitle_file or self.output_path).parent))
            diagnostics = []
            output_duration = duration + ad_count * ad_duration
            for line in iter(self._process.stdout.readline, ""):
                if self._cancel:
                    self._process.terminate(); break
                line = line.strip()
                if line.startswith("out_time="):
                    try:
                        h, m, s = line.split("=", 1)[1].split(":")
                        pct = min(96, 12 + int((int(h)*3600 + int(m)*60 + float(s)) * 82 / output_duration))
                        self.progress.emit(pct, "Кодирование и синхронизация аудио")
                    except Exception:
                        pass
                elif line and not line.startswith(("frame=", "fps=", "speed=", "bitrate=")):
                    diagnostics.append(line); diagnostics = diagnostics[-40:]
            self._process.wait()
            self._check_cancel()
            if self._process.returncode or not temp.is_file():
                raise RuntimeError("FFmpeg не собрал монтаж:\n" + "\n".join(diagnostics[-12:]))
            self.progress.emit(97, "Проверка готового MP4 через FFprobe")
            result = probe_media(temp)
            if not result["has_audio"] or (result["width"], result["height"]) != (1080, 1920):
                raise RuntimeError("Готовое видео не прошло проверку аудио или размера 1080×1920.")
            if abs(result["duration"] - output_duration) > max(.5, 2 / fps):
                raise RuntimeError(f"Неверная длительность результата {result['duration']:.2f}s; ожидалось {output_duration:.2f}s.")
            if self.preview:
                # Preview uses exactly the same composition, but remains 1080x1920
                # to avoid needing a second, subtly different filter graph.
                self.output_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temp, self.output_path)
            else:
                if self.output_path.exists():
                    raise RuntimeError("Целевой MP4 уже существует; исходные файлы не перезаписаны.")
                os.replace(temp, self.output_path)
            self.progress.emit(100, "Монтаж успешно проверен")
            self.result_payload = {"path": str(self.output_path), "duration": result["duration"],
                                   "resolution": f"{result['width']} × {result['height']}",
                                   "asmr_path": str(self.selected_asmr), "banner_count": ad_count,
                                   "video_codec": result["video_codec"], "audio_codecs": result["audio_codecs"]}
            self.completed.emit(self.result_payload)
        except InterruptedError:
            self.cancelled_flag = True
            temp.unlink(missing_ok=True)
            self.cancelled.emit()
        except Exception as exc:
            self.error_message = str(exc)
            temp.unlink(missing_ok=True)
            self.failed.emit(str(exc))
        finally:
            if self._srt_path:
                self._srt_path.unlink(missing_ok=True)
