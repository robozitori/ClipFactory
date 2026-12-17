import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime


class Store:
    """Small SQLite repository; UI code never owns SQL statements."""
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Preserve the user's existing library once before the multichannel schema
        # migration. SQLite's backup API gives a transactionally consistent copy.
        if self.path.is_file():
            check = sqlite3.connect(self.path)
            try:
                migrated = check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='youtube_channels'").fetchone()
                if not migrated:
                    backup = self.path.with_name(f"{self.path.stem}.pre_multichannel_{datetime.now():%Y%m%d_%H%M%S}.sqlite3.bak")
                    target = sqlite3.connect(backup)
                    try:
                        check.backup(target)
                    finally:
                        target.close()
            finally:
                check.close()
        with self.connect() as db:
            db.executescript('''
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS source_videos (id INTEGER PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL UNIQUE, duration REAL DEFAULT 0, size INTEGER DEFAULT 0, status TEXT DEFAULT 'Импортировано', added_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS clips (id INTEGER PRIMARY KEY, source_id INTEGER REFERENCES source_videos(id) ON DELETE CASCADE, title TEXT NOT NULL, start REAL DEFAULT 0, end REAL DEFAULT 0, description TEXT DEFAULT '', score INTEGER DEFAULT 0, selected INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS background_videos (id INTEGER PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL, duration REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS finished_videos (id INTEGER PRIMARY KEY, title TEXT NOT NULL, path TEXT NOT NULL, duration REAL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP, resolution TEXT DEFAULT '1080 × 1920');
            CREATE TABLE IF NOT EXISTS physical_clips (
                id INTEGER PRIMARY KEY,
                candidate_id INTEGER UNIQUE REFERENCES highlight_candidates(id) ON DELETE SET NULL,
                source_id INTEGER REFERENCES source_videos(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                path TEXT NOT NULL UNIQUE,
                duration REAL NOT NULL,
                category TEXT NOT NULL,
                score INTEGER NOT NULL,
                start_time REAL NOT NULL,
                end_time REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS alternate_clips (
                id INTEGER PRIMARY KEY,
                source_path TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                duration REAL NOT NULL DEFAULT 0,
                source_size INTEGER NOT NULL DEFAULT 0,
                source_mtime_ns INTEGER NOT NULL DEFAULT 0,
                prepared_path TEXT NOT NULL DEFAULT '',
                finished_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Ожидает обработки',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_alternate_clips_status
                ON alternate_clips(status,created_at);
            CREATE INDEX IF NOT EXISTS idx_physical_clips_created ON physical_clips(created_at DESC);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS youtube_channels (
                channel_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                google_account TEXT NOT NULL DEFAULT '',
                folder_path TEXT NOT NULL DEFAULT '',
                token_key TEXT NOT NULL DEFAULT '',
                authorized INTEGER NOT NULL DEFAULT 0,
                brand_profile_json TEXT NOT NULL DEFAULT '{}',
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS processing_tasks (
                id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                source_url TEXT NOT NULL DEFAULT '',
                source_id INTEGER REFERENCES source_videos(id) ON DELETE SET NULL,
                brand_profile_json TEXT NOT NULL DEFAULT '{}',
                settings_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'Создана',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_processing_tasks_channel ON processing_tasks(channel_id,created_at);
            CREATE TABLE IF NOT EXISTS youtube_publications (
                id INTEGER PRIMARY KEY,
                file_hash TEXT NOT NULL,
                finished_id INTEGER,
                local_path TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                channel_id TEXT NOT NULL DEFAULT '',
                video_id TEXT NOT NULL DEFAULT '',
                upload_at_utc TEXT NOT NULL DEFAULT '',
                uploaded_at_utc TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Готов к загрузке',
                processing_status TEXT NOT NULL DEFAULT '',
                resumable_uri TEXT NOT NULL DEFAULT '',
                progress REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(file_hash,channel_id)
            );
            CREATE INDEX IF NOT EXISTS idx_youtube_status_schedule ON youtube_publications(status,upload_at_utc);
            CREATE TABLE IF NOT EXISTS transcripts (
                id INTEGER PRIMARY KEY,
                source_id INTEGER REFERENCES source_videos(id) ON DELETE SET NULL,
                source_title TEXT NOT NULL,
                source_path TEXT NOT NULL,
                model TEXT NOT NULL,
                language TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                processing_seconds REAL NOT NULL DEFAULT 0,
                full_text TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_transcripts_source_model
                ON transcripts(source_id, model, created_at);
            CREATE TABLE IF NOT EXISTS transcript_segments (
                id INTEGER PRIMARY KEY,
                transcript_id INTEGER NOT NULL REFERENCES transcripts(id) ON DELETE CASCADE,
                segment_index INTEGER NOT NULL,
                start REAL NOT NULL,
                end REAL NOT NULL,
                text TEXT NOT NULL,
                UNIQUE(transcript_id, segment_index)
            );
            CREATE TABLE IF NOT EXISTS transcript_words (
                id INTEGER PRIMARY KEY,
                transcript_id INTEGER NOT NULL REFERENCES transcripts(id) ON DELETE CASCADE,
                start REAL NOT NULL,
                end REAL NOT NULL,
                text TEXT NOT NULL,
                UNIQUE(transcript_id,start,end,text)
            );
            CREATE INDEX IF NOT EXISTS idx_transcript_words_range
                ON transcript_words(transcript_id,start,end);
            CREATE TABLE IF NOT EXISTS analysis_runs (
                id INTEGER PRIMARY KEY,
                source_id INTEGER REFERENCES source_videos(id) ON DELETE SET NULL,
                transcript_id INTEGER REFERENCES transcripts(id) ON DELETE SET NULL,
                source_title TEXT NOT NULL,
                source_path TEXT NOT NULL,
                model TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'running',
                total_chunks INTEGER NOT NULL DEFAULT 0,
                completed_chunks INTEGER NOT NULL DEFAULT 0,
                processing_seconds REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_analysis_runs_transcript
                ON analysis_runs(transcript_id, created_at);
            CREATE TABLE IF NOT EXISTS analysis_chunks (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
                chunk_index INTEGER NOT NULL,
                content_hash TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                response_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                UNIQUE(run_id, chunk_index)
            );
            CREATE TABLE IF NOT EXISTS highlight_candidates (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL REFERENCES analysis_runs(id) ON DELETE CASCADE,
                source_id INTEGER REFERENCES source_videos(id) ON DELETE SET NULL,
                transcript_id INTEGER REFERENCES transcripts(id) ON DELETE SET NULL,
                segment_ids_json TEXT NOT NULL,
                category TEXT NOT NULL,
                score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 10),
                start_time REAL NOT NULL,
                end_time REAL NOT NULL,
                duration REAL NOT NULL,
                description TEXT NOT NULL,
                hook TEXT NOT NULL,
                reason TEXT NOT NULL,
                user_status TEXT NOT NULL DEFAULT 'new' CHECK(user_status IN ('new','accepted','rejected')),
                is_favorite INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_candidates_run_score
                ON highlight_candidates(run_id, score DESC);
            ''')
            # Stage 7 montage records are written only after their MP4 has passed
            # FFprobe.  Keep these columns nullable so all legacy Finished rows
            # remain intact and readable.
            finished_columns = {row[1] for row in db.execute("PRAGMA table_info(finished_videos)")}
            for name, declaration in {"source_clip_id": "INTEGER", "montage_signature": "TEXT",
                                      "alternate_clip_id": "INTEGER", "pipeline_id": "TEXT",
                                      "source_candidate_id": "INTEGER"}.items():
                if name not in finished_columns:
                    db.execute(f"ALTER TABLE finished_videos ADD COLUMN {name} {declaration}")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_finished_montage_signature ON finished_videos(montage_signature) WHERE montage_signature IS NOT NULL")
            db.execute("CREATE INDEX IF NOT EXISTS idx_finished_alternate_clip ON finished_videos(alternate_clip_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_finished_pipeline ON finished_videos(pipeline_id)")
            # Keep existing Stage 1 databases usable without recreating them.
            columns = {row[1] for row in db.execute("PRAGMA table_info(source_videos)")}
            for name, declaration in {
                "width": "INTEGER DEFAULT 0", "height": "INTEGER DEFAULT 0",
                "fps": "REAL DEFAULT 0", "format_name": "TEXT DEFAULT ''",
                "codec": "TEXT DEFAULT ''", "thumbnail": "TEXT DEFAULT ''",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE source_videos ADD COLUMN {name} {declaration}")
            candidate_columns = {row[1] for row in db.execute("PRAGMA table_info(highlight_candidates)")}
            for name, declaration in {"clip_status": "TEXT NOT NULL DEFAULT 'found'", "clip_error": "TEXT NOT NULL DEFAULT ''"}.items():
                if name not in candidate_columns:
                    db.execute(f"ALTER TABLE highlight_candidates ADD COLUMN {name} {declaration}")
            db.execute("UPDATE highlight_candidates SET clip_status='ready' WHERE id IN (SELECT candidate_id FROM physical_clips WHERE candidate_id IS NOT NULL)")
            physical_columns = {row[1] for row in db.execute("PRAGMA table_info(physical_clips)")}
            if "montage_consumed" not in physical_columns:
                db.execute("ALTER TABLE physical_clips ADD COLUMN montage_consumed INTEGER NOT NULL DEFAULT 0")
            # Multichannel ownership is nullable for historic rows; legacy media
            # is assigned to ZONIQ only after its verified channel ID is known.
            for table, additions in {
                "source_videos": {"channel_id": "TEXT"},
                "analysis_runs": {"channel_id": "TEXT", "source_url": "TEXT NOT NULL DEFAULT ''",
                                  "brand_profile_json": "TEXT NOT NULL DEFAULT '{}'", "settings_json": "TEXT NOT NULL DEFAULT '{}'",
                                  "processing_task_id": "TEXT"},
                "highlight_candidates": {"channel_id": "TEXT"},
                "physical_clips": {"channel_id": "TEXT"},
                "finished_videos": {"channel_id": "TEXT", "processing_task_id": "TEXT"},
                "alternate_clips": {"channel_id": "TEXT"},
            }.items():
                cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, declaration in additions.items():
                    if name not in cols:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            db.execute("UPDATE highlight_candidates SET channel_id=(SELECT channel_id FROM analysis_runs WHERE analysis_runs.id=highlight_candidates.run_id) WHERE channel_id IS NULL")
            db.execute("UPDATE alternate_clips SET channel_id=(SELECT channel_id FROM finished_videos WHERE finished_videos.alternate_clip_id=alternate_clips.id) WHERE channel_id IS NULL")
            legacy_id = db.execute("SELECT value FROM settings WHERE key='youtube_channel_id'").fetchone()
            legacy_name = db.execute("SELECT value FROM settings WHERE key='youtube_channel_title'").fetchone()
            if legacy_id and legacy_id[0]:
                legacy_id = str(legacy_id[0])
                profile = {"name": str(legacy_name[0] if legacy_name else "YouTube channel"), "language": "ru", "topic": "",
                           "description": "", "title_style": "", "description_style": "", "hashtags": "", "rules": ""}
                db.execute("""INSERT OR IGNORE INTO youtube_channels(channel_id,name,google_account,folder_path,token_key,authorized,brand_profile_json)
                    VALUES(?,?,?,?,?,1,?)""", (legacy_id, profile["name"], "", "", legacy_id, json.dumps(profile, ensure_ascii=False)))
                db.execute("UPDATE finished_videos SET channel_id=? WHERE channel_id IS NULL", (legacy_id,))
                db.execute("UPDATE source_videos SET channel_id=? WHERE channel_id IS NULL", (legacy_id,))
                db.execute("UPDATE physical_clips SET channel_id=? WHERE channel_id IS NULL", (legacy_id,))
                db.execute("UPDATE analysis_runs SET channel_id=? WHERE channel_id IS NULL", (legacy_id,))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def seed(self):
        with self.connect() as db:
            if db.execute("SELECT COUNT(*) FROM clips").fetchone()[0] == 0:
                db.executemany("INSERT INTO clips(source_id,title,start,end,description,score,selected) VALUES(NULL,?,?,?,?,?,?)", [
                    ("Неожиданный поворот", 128.0, 158.0, "Динамичный момент с неожиданной реакцией", 94, 1),
                    ("История из чата", 542.0, 576.0, "Самостоятельный фрагмент с яркой развязкой", 87, 0),
                    ("Сложный выбор", 911.0, 940.0, "Эмоциональная реакция на событие", 81, 0)])

    def youtube_channels(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM youtube_channels ORDER BY name COLLATE NOCASE").fetchall()

    def ensure_youtube_channel_slots(self, slots: list[dict]) -> None:
        with self.connect() as db:
            for slot in slots:
                exists = db.execute("SELECT 1 FROM youtube_channels WHERE name=? OR channel_id=?",
                                    (slot["name"], slot["pending_id"])).fetchone()
                if exists:
                    db.execute("""UPDATE youtube_channels SET folder_path=CASE WHEN folder_path='' THEN ? ELSE folder_path END,
                        google_account=CASE WHEN google_account='' THEN ? ELSE google_account END WHERE name=?""",
                        (slot["folder_path"],slot.get("google_account",""),slot["name"]))
                    continue
                profile = dict(slot.get("profile") or {})
                db.execute("""INSERT INTO youtube_channels(channel_id,name,google_account,folder_path,token_key,authorized,brand_profile_json)
                    VALUES(?,?,?,?,?,0,?)""", (slot["pending_id"],slot["name"],slot.get("google_account",""),
                    slot["folder_path"],slot["pending_id"],json.dumps(profile,ensure_ascii=False)))

    def promote_youtube_channel(self, pending_id: str, channel_id: str, title: str) -> None:
        with self.connect() as db:
            duplicate = db.execute("SELECT 1 FROM youtube_channels WHERE channel_id=?", (str(channel_id),)).fetchone()
            if duplicate and pending_id != channel_id:
                raise ValueError(f"Channel ID {channel_id} уже зарегистрирован; дубликат не создан.")
            # Keep the original pending key: that is the DPAPI token filename
            # written by this OAuth flow. Channel ID remains the API identity.
            db.execute("UPDATE youtube_channels SET channel_id=?,name=?,authorized=1,last_error='',updated_at=CURRENT_TIMESTAMP WHERE channel_id=?",
                       (str(channel_id),str(title),str(pending_id)))

    def youtube_channel(self, channel_id: str):
        with self.connect() as db:
            return db.execute("SELECT * FROM youtube_channels WHERE channel_id=?", (str(channel_id),)).fetchone()

    def save_youtube_channel(self, channel_id: str, name: str, google_account: str,
                             folder_path: str, token_key: str, profile: dict,
                             authorized: bool = True) -> None:
        with self.connect() as db:
            db.execute("""INSERT INTO youtube_channels(channel_id,name,google_account,folder_path,token_key,authorized,brand_profile_json)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(channel_id) DO UPDATE SET
                name=excluded.name,google_account=excluded.google_account,folder_path=excluded.folder_path,
                token_key=excluded.token_key,authorized=excluded.authorized,brand_profile_json=excluded.brand_profile_json,
                last_error='',updated_at=CURRENT_TIMESTAMP""",
                (str(channel_id), str(name), str(google_account), str(folder_path), str(token_key),
                 int(bool(authorized)), json.dumps(profile, ensure_ascii=False)))

    def update_youtube_channel_profile(self, channel_id: str, name: str, google_account: str,
                                       folder_path: str, profile: dict) -> None:
        with self.connect() as db:
            db.execute("""UPDATE youtube_channels SET name=?,google_account=?,folder_path=?,brand_profile_json=?,
                updated_at=CURRENT_TIMESTAMP WHERE channel_id=?""",
                (str(name), str(google_account), str(folder_path), json.dumps(profile, ensure_ascii=False), str(channel_id)))

    def set_youtube_channel_auth(self, channel_id: str, authorized: bool, error: str = "") -> None:
        with self.connect() as db:
            db.execute("UPDATE youtube_channels SET authorized=?,last_error=?,updated_at=CURRENT_TIMESTAMP WHERE channel_id=?",
                       (int(bool(authorized)), str(error)[:1500], str(channel_id)))

    def set_youtube_channel_error(self, channel_id: str, error: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE youtube_channels SET last_error=?,updated_at=CURRENT_TIMESTAMP WHERE channel_id=?",
                       (str(error)[:1500],str(channel_id)))

    def create_processing_task(self, task_id: str, channel_id: str, source_url: str,
                               profile: dict, settings: dict) -> None:
        with self.connect() as db:
            db.execute("""INSERT INTO processing_tasks(id,channel_id,source_url,brand_profile_json,settings_json)
                VALUES(?,?,?,?,?)""", (task_id, channel_id, source_url,
                json.dumps(profile, ensure_ascii=False), json.dumps(settings, ensure_ascii=False)))

    def update_processing_task(self, task_id: str, **values) -> None:
        allowed = {"source_id", "status", "error"}
        updates = {k: v for k, v in values.items() if k in allowed}
        if not updates:
            return
        sql = ",".join(f"{key}=?" for key in updates)
        with self.connect() as db:
            db.execute(f"UPDATE processing_tasks SET {sql} WHERE id=?", (*updates.values(), task_id))

    def processing_task_for_clip(self, clip_id: int) -> str:
        with self.connect() as db:
            row=db.execute("""SELECT r.processing_task_id FROM physical_clips p
                LEFT JOIN highlight_candidates c ON c.id=p.candidate_id
                LEFT JOIN analysis_runs r ON r.id=c.run_id WHERE p.id=?""",(int(clip_id),)).fetchone()
            return str(row[0] or "") if row else ""

    def sources(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM source_videos ORDER BY added_at DESC").fetchall()

    def add_source(self, path: Path, metadata: dict, thumbnail: Path):
        with self.connect() as db:
            db.execute("""INSERT INTO source_videos
                (title,path,duration,size,status,width,height,fps,format_name,codec,thumbnail)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET title=excluded.title,duration=excluded.duration,
                size=excluded.size,status=excluded.status,width=excluded.width,height=excluded.height,
                fps=excluded.fps,format_name=excluded.format_name,codec=excluded.codec,thumbnail=excluded.thumbnail""", (
                path.name, str(path), metadata["duration"], path.stat().st_size, "Готово",
                metadata["width"], metadata["height"], metadata["fps"], metadata["format"],
                metadata["codec"], str(thumbnail)))

    def set_source_channel(self, source_id: int, channel_id: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE source_videos SET channel_id=? WHERE id=?", (str(channel_id), int(source_id)))

    def source_by_path(self, path: Path):
        with self.connect() as db:
            return db.execute("SELECT * FROM source_videos WHERE path=?", (str(path),)).fetchone()

    def source(self, source_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM source_videos WHERE id=?", (source_id,)).fetchone()

    def delete_source(self, source_id: int):
        with self.connect() as db:
            # Preserve already-created clips if their source is removed from the library.
            db.execute("UPDATE clips SET source_id=NULL WHERE source_id=?", (source_id,))
            db.execute("DELETE FROM source_videos WHERE id=?", (source_id,))

    def transcripts_for_source(self, source_id: int):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM transcripts WHERE source_id=? ORDER BY created_at DESC, id DESC",
                (source_id,),
            ).fetchall()

    def save_transcript(self, source_id: int, source_title: str, source_path: str,
                        model: str, language: str, processing_seconds: float,
                        segments: list[dict]) -> int:
        full_text = " ".join(segment["text"].strip() for segment in segments if segment["text"].strip())
        with self.connect() as db:
            cursor = db.execute(
                """INSERT INTO transcripts
                   (source_id,source_title,source_path,model,language,processing_seconds,full_text)
                   VALUES(?,?,?,?,?,?,?)""",
                (source_id, source_title, source_path, model, language, processing_seconds, full_text),
            )
            transcript_id = cursor.lastrowid
            db.executemany(
                """INSERT INTO transcript_segments
                   (transcript_id,segment_index,start,end,text) VALUES(?,?,?,?,?)""",
                [(transcript_id, index, item["start"], item["end"], item["text"])
                 for index, item in enumerate(segments)],
            )
            words = [(transcript_id, float(word["start"]), float(word["end"]), str(word["text"]))
                     for item in segments for word in item.get("words", [])
                     if str(word.get("text", "")).strip() and float(word["end"]) > float(word["start"])]
            db.executemany(
                "INSERT OR IGNORE INTO transcript_words(transcript_id,start,end,text) VALUES(?,?,?,?)",
                words,
            )
            return transcript_id

    def save_transcript_words(self, transcript_id: int, words: list[dict]) -> int:
        """Add reliable word timestamps without replacing legacy transcript text or segments."""
        rows = [(int(transcript_id), float(word["start"]), float(word["end"]), str(word["text"]).strip())
                for word in words if str(word.get("text", "")).strip()
                and float(word["end"]) > float(word["start"])]
        with self.connect() as db:
            db.executemany(
                "INSERT OR IGNORE INTO transcript_words(transcript_id,start,end,text) VALUES(?,?,?,?)",
                rows,
            )
            return db.execute("SELECT COUNT(*) FROM transcript_words WHERE transcript_id=?",
                              (int(transcript_id),)).fetchone()[0]

    def transcript(self, transcript_id: int):
        with self.connect() as db:
            transcript = db.execute("SELECT * FROM transcripts WHERE id=?", (transcript_id,)).fetchone()
            if transcript is None:
                return None, []
            segments = db.execute(
                "SELECT * FROM transcript_segments WHERE transcript_id=? ORDER BY segment_index",
                (transcript_id,),
            ).fetchall()
            return transcript, segments

    def create_analysis_run(self, source_id: int, transcript_id: int, source_title: str,
                            source_path: str, model: str, total_chunks: int,
                            channel_id: str = "", source_url: str = "", brand_profile: dict | None = None,
                            settings: dict | None = None, processing_task_id: str = "") -> int:
        with self.connect() as db:
            cursor = db.execute(
                """INSERT INTO analysis_runs
                   (source_id,transcript_id,source_title,source_path,model,total_chunks,channel_id,source_url,
                    brand_profile_json,settings_json,processing_task_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (source_id, transcript_id, source_title, source_path, model, total_chunks, channel_id, source_url,
                 json.dumps(brand_profile or {}, ensure_ascii=False), json.dumps(settings or {}, ensure_ascii=False), processing_task_id),
            )
            return cursor.lastrowid

    def set_analysis_run_status(self, run_id: int, status: str, completed_chunks: int,
                                processing_seconds: float, error: str = "") -> None:
        with self.connect() as db:
            db.execute(
                """UPDATE analysis_runs SET status=?,completed_chunks=?,
                   processing_seconds=?,error=? WHERE id=?""",
                (status, completed_chunks, processing_seconds, error[:2000], run_id),
            )

    def record_analysis_chunk(self, run_id: int, chunk_index: int, content_hash: str,
                              status: str, response_json: str = "", error: str = "") -> None:
        with self.connect() as db:
            db.execute(
                """INSERT INTO analysis_chunks(run_id,chunk_index,content_hash,status,response_json,error)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(run_id,chunk_index) DO UPDATE SET
                   content_hash=excluded.content_hash,status=excluded.status,
                   response_json=excluded.response_json,error=excluded.error""",
                (run_id, chunk_index, content_hash, status, response_json, error[:2000]),
            )

    def save_candidate(self, run_id: int, source_id: int, transcript_id: int,
                       segment_ids: list[int], candidate: dict) -> int | None:
        start = float(candidate["start_time"])
        end = float(candidate["end_time"])
        duration = end - start
        if not (20.0 <= duration <= 60.0):
            raise ValueError(f"Недопустимая длительность момента: {duration:.2f} сек")
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM highlight_candidates WHERE run_id=? ORDER BY score DESC", (run_id,)
            ).fetchall()
            duplicate = None
            for row in rows:
                overlap = max(0.0, min(end, row["end_time"]) - max(start, row["start_time"]))
                if overlap / min(duration, row["duration"]) >= 0.45:
                    duplicate = row
                    break
            if duplicate:
                use_new = int(candidate["score"]) > duplicate["score"]
                merged_start, merged_end = min(start, duplicate["start_time"]), max(end, duplicate["end_time"])
                if merged_end - merged_start > 60.0:
                    merged_start, merged_end = (start, end) if use_new else (duplicate["start_time"], duplicate["end_time"])
                selected = candidate if use_new else duplicate
                merged_ids = sorted(set(segment_ids) | set(json.loads(duplicate["segment_ids_json"])))
                db.execute(
                    """UPDATE highlight_candidates SET segment_ids_json=?,category=?,score=?,
                       start_time=?,end_time=?,duration=?,description=?,hook=?,reason=?,duplicate_count=duplicate_count+1
                       WHERE id=?""",
                    (json.dumps(merged_ids), selected["category"], selected["score"],
                     merged_start, merged_end, merged_end - merged_start,
                     selected["description"], selected["hook"], selected["reason"], duplicate["id"]),
                )
                return int(duplicate["id"])
            cursor = db.execute(
                """INSERT INTO highlight_candidates
                   (run_id,source_id,transcript_id,segment_ids_json,category,score,start_time,end_time,
                    duration,description,hook,reason,channel_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,(SELECT channel_id FROM analysis_runs WHERE id=?))""",
                (run_id, source_id, transcript_id, json.dumps(segment_ids), candidate["category"],
                 int(candidate["score"]), start, end, duration, candidate["description"],
                 candidate["hook"], candidate["reason"], run_id),
            )
            return int(cursor.lastrowid)

    def analysis_candidates(self, run_id: int | None = None):
        with self.connect() as db:
            query = """SELECT c.*,r.model,r.created_at analysis_date,r.source_title,r.source_path
                       FROM highlight_candidates c JOIN analysis_runs r ON r.id=c.run_id"""
            if run_id is not None:
                return db.execute(query + " WHERE c.run_id=? ORDER BY c.score DESC,c.start_time", (run_id,)).fetchall()
            # The overview shows one active/latest run per transcript and model.
            # Older analyses stay in SQLite and remain addressable by run_id,
            # but repeating an analysis must not make the same moments appear
            # several times in the default candidate list.
            return db.execute(query + """
                WHERE r.id=(
                    SELECT MAX(r2.id) FROM analysis_runs r2
                    WHERE r2.transcript_id IS r.transcript_id
                      AND r2.model=r.model
                      AND r2.status IN ('running','complete','partial')
                )
                ORDER BY c.is_favorite DESC,c.score DESC,r.created_at DESC
            """).fetchall()

    def analysis_run(self, run_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()

    def analysis_run_diagnostics(self, run_id: int) -> dict:
        """Aggregate persisted per-chunk and candidate counts for analysis reports."""
        with self.connect() as db:
            run = db.execute("SELECT * FROM analysis_runs WHERE id=?", (run_id,)).fetchone()
            chunks = db.execute(
                """SELECT COUNT(*) total, SUM(status='complete') completed,
                          SUM(status='error') errors, SUM(status='cancelled') cancelled
                   FROM analysis_chunks WHERE run_id=?""", (run_id,)
            ).fetchone()
            candidates = db.execute(
                """SELECT COUNT(*) unique_candidates, COALESCE(SUM(duplicate_count),0) reported,
                          SUM(score>=4) quality_candidates,
                          COALESCE(SUM(CASE WHEN clip_status='ready' THEN 1 ELSE 0 END),0) created,
                          COALESCE(SUM(CASE WHEN clip_status='error' THEN 1 ELSE 0 END),0) clip_errors
                   FROM highlight_candidates WHERE run_id=?""", (run_id,)
            ).fetchone()
            return {"run": dict(run) if run else {}, "chunks": dict(chunks),
                    "candidates": dict(candidates)}

    def update_candidate(self, candidate_id: int, **changes) -> None:
        allowed = {"start_time", "end_time", "segment_ids_json", "user_status", "is_favorite", "score", "reason", "hook", "description", "category"}
        if not changes or set(changes) - allowed:
            raise ValueError("Некорректные поля результата анализа")
        if "start_time" in changes or "end_time" in changes:
            row = self.analysis_candidate(candidate_id)
            start = float(changes.get("start_time", row["start_time"]))
            end = float(changes.get("end_time", row["end_time"]))
            if end - start < 20 or end - start > 60:
                raise ValueError("Длительность момента должна быть от 20 до 60 секунд")
            changes.update(start_time=start, end_time=end, duration=end-start)
        with self.connect() as db:
            fields = ",".join(f"{key}=?" for key in changes)
            db.execute(f"UPDATE highlight_candidates SET {fields} WHERE id=?", (*changes.values(), candidate_id))

    def analysis_candidate(self, candidate_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM highlight_candidates WHERE id=?", (candidate_id,)).fetchone()

    def set_candidate_clip_status(self, candidate_id: int, status: str, error: str = "") -> None:
        if status not in {"found", "rendering", "ready", "duplicate", "error"}:
            raise ValueError("Некорректный статус создания клипа")
        with self.connect() as db:
            db.execute("UPDATE highlight_candidates SET clip_status=?,clip_error=? WHERE id=?",
                       (status, error[:2000], candidate_id))

    def physical_duplicate_for_candidate(self, candidate: dict):
        ids = set(json.loads(candidate["segment_ids_json"] or "[]"))
        with self.connect() as db:
            rows = db.execute("SELECT * FROM physical_clips WHERE source_id=?", (candidate["source_id"],)).fetchall()
        for row in rows:
            clip_path = Path(row["path"])
            if clip_path.is_file():
                try:
                    from app.services.video_service import probe_video
                    actual = float(probe_video(clip_path)["duration"])
                    if not 20.0 <= actual <= 60.0:
                        continue
                except Exception:
                    # A stale/corrupt physical file must not suppress a retry.
                    continue
                old_ids = set()
                if row["candidate_id"]:
                    old = self.analysis_candidate(int(row["candidate_id"]))
                    if old:
                        old_ids = set(json.loads(old["segment_ids_json"] or "[]"))
                if ids and old_ids and len(ids & old_ids) / min(len(ids), len(old_ids)) >= .6:
                    return row
                overlap = max(0.0, min(float(candidate["end_time"]), float(row["end_time"])) - max(float(candidate["start_time"]), float(row["start_time"])))
                denom = min(float(candidate["duration"]), float(row["duration"]))
                if denom > 0 and overlap / denom >= .8:
                    return row
        return None

    def physical_clips(self):
        with self.connect() as db:
            return db.execute(
                """SELECT p.*, s.title AS source_title
                   FROM physical_clips p
                   LEFT JOIN source_videos s ON s.id=p.source_id
                   ORDER BY p.created_at DESC,p.id DESC"""
            ).fetchall()

    def finished_videos(self, channel_id: str | None = None):
        """Return only montage exports; physical source clips are a separate library."""
        with self.connect() as db:
            if channel_id:
                return db.execute("SELECT f.*,c.name AS channel_name FROM finished_videos f LEFT JOIN youtube_channels c ON c.channel_id=f.channel_id WHERE f.channel_id=? ORDER BY f.created_at DESC,f.id DESC", (channel_id,)).fetchall()
            return db.execute("SELECT f.*,c.name AS channel_name FROM finished_videos f LEFT JOIN youtube_channels c ON c.channel_id=f.channel_id ORDER BY f.created_at DESC,f.id DESC").fetchall()

    def transcript_for_physical_clip(self, clip_id: int):
        """Return saved transcript metadata and clip-local segments for montage."""
        with self.connect() as db:
            row = db.execute(
                """SELECT p.start_time,p.end_time,c.transcript_id
                   FROM physical_clips p LEFT JOIN highlight_candidates c ON c.id=p.candidate_id
                   WHERE p.id=?""", (clip_id,)
            ).fetchone()
            if not row or not row["transcript_id"]:
                return None, []
            transcript_row = db.execute("SELECT * FROM transcripts WHERE id=?", (row["transcript_id"],)).fetchone()
            if transcript_row is None:
                return None, []
            transcript = dict(transcript_row)
            start, end = float(row["start_time"]), float(row["end_time"])
            segments = db.execute(
                """SELECT start,end,text FROM transcript_segments WHERE transcript_id=?
                   AND end>? AND start<? ORDER BY segment_index""",
                (row["transcript_id"], start, end),
            ).fetchall()
            local = [{"start": max(0.0, float(s["start"])-start),
                      "end": min(end-start, float(s["end"])-start), "text": s["text"]}
                     for s in segments]
            words = db.execute(
                """SELECT start,end,text FROM transcript_words WHERE transcript_id=?
                   AND end>? AND start<? ORDER BY start,id""",
                (row["transcript_id"], start, end),
            ).fetchall()
            transcript["word_timestamps"] = [
                {"start": max(0.0, float(w["start"])-start),
                 "end": min(end-start, float(w["end"])-start), "text": w["text"]}
                for w in words if float(w["end"]) > start and float(w["start"]) < end
            ]
            return transcript, local

    def finished_by_signature(self, signature: str):
        with self.connect() as db:
            return db.execute("SELECT * FROM finished_videos WHERE montage_signature=?", (signature,)).fetchone()

    def finished_for_clip(self, clip_id: int):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM finished_videos WHERE source_clip_id=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (clip_id,),
            ).fetchone()

    def save_finished_montage(self, title: str, path: Path, duration: float,
                              source_clip_id: int, signature: str,
                              consume_source_clip: bool = False, channel_id: str = "",
                              processing_task_id: str = "") -> int:
        with self.connect() as db:
            task_id = str(processing_task_id or "")
            if not channel_id or not task_id:
                found = db.execute("""SELECT p.channel_id,r.processing_task_id FROM physical_clips p
                    LEFT JOIN highlight_candidates c ON c.id=p.candidate_id
                    LEFT JOIN analysis_runs r ON r.id=c.run_id WHERE p.id=?""", (source_clip_id,)).fetchone()
                channel_id = channel_id or (str(found["channel_id"] or "") if found else "")
                task_id = task_id or (str(found["processing_task_id"] or "") if found else "")
            existing = db.execute("SELECT id FROM finished_videos WHERE montage_signature=?", (signature,)).fetchone()
            if existing:
                db.execute("UPDATE finished_videos SET title=?,path=?,duration=?,source_clip_id=?,channel_id=?,processing_task_id=? WHERE id=?",
                           (title, str(path), duration, source_clip_id, channel_id or None, task_id or None, existing[0]))
                if consume_source_clip:
                    db.execute("UPDATE physical_clips SET montage_consumed=1 WHERE id=?", (source_clip_id,))
                return int(existing[0])
            cursor = db.execute("""INSERT INTO finished_videos
                (title,path,duration,resolution,source_clip_id,montage_signature,channel_id,processing_task_id)
                VALUES(?,?,?,'1080 × 1920',?,?,?,?)""",
                (title, str(path), duration, source_clip_id, signature, channel_id or None, task_id or None))
            if consume_source_clip:
                db.execute("UPDATE physical_clips SET montage_consumed=1 WHERE id=?", (source_clip_id,))
            return int(cursor.lastrowid)

    def save_pipeline_montage(self, pipeline_id: str, candidate_id: int, title: str,
                              path: Path, duration: float, signature: str, channel_id: str = "") -> int:
        with self.connect() as db:
            existing = db.execute("SELECT id FROM finished_videos WHERE montage_signature=?", (signature,)).fetchone()
            if existing:
                db.execute("""UPDATE finished_videos SET title=?,path=?,duration=?,pipeline_id=?,
                           source_candidate_id=?,channel_id=?,processing_task_id=? WHERE id=?""",
                           (title, str(path), duration, pipeline_id, candidate_id, channel_id or None, pipeline_id, existing[0]))
                return int(existing[0])
            cursor = db.execute("""INSERT INTO finished_videos
                (title,path,duration,resolution,montage_signature,pipeline_id,source_candidate_id,channel_id,processing_task_id)
                VALUES(?,?,?,'1080 × 1920',?,?,?,?,?)""",
                (title, str(path), duration, signature, pipeline_id, candidate_id, channel_id or None, pipeline_id))
            return int(cursor.lastrowid)

    def pipeline_finished_videos(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM finished_videos WHERE pipeline_id IS NOT NULL ORDER BY created_at,id").fetchall()

    def delete_pipeline_finished_video(self, video_id: int, pipeline_id: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM finished_videos WHERE id=? AND pipeline_id=?", (video_id, pipeline_id))

    def transcript_segments_and_words(self, transcript_id: int):
        with self.connect() as db:
            segments = db.execute("SELECT segment_index,start,end,text FROM transcript_segments WHERE transcript_id=? ORDER BY segment_index", (transcript_id,)).fetchall()
            words = db.execute("SELECT start,end,text FROM transcript_words WHERE transcript_id=? ORDER BY start,id", (transcript_id,)).fetchall()
            return [dict(row) for row in segments], [dict(row) for row in words]

    def montage_consumed_clips(self):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM physical_clips WHERE montage_consumed=1 ORDER BY id"
            ).fetchall()

    def reset_montage_consumed(self, clip_id: int) -> None:
        with self.connect() as db:
            db.execute("UPDATE physical_clips SET montage_consumed=0 WHERE id=?", (clip_id,))

    def physical_clip(self, clip_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM physical_clips WHERE id=?", (clip_id,)).fetchone()

    def physical_clip_for_candidate(self, candidate_id: int):
        with self.connect() as db:
            return db.execute(
                "SELECT * FROM physical_clips WHERE candidate_id=?", (candidate_id,)
            ).fetchone()

    def save_physical_clip(self, candidate: dict, path: Path, duration: float) -> int:
        title = str(candidate["hook"] or candidate["description"] or "Клип")[:180]
        with self.connect() as db:
            run = db.execute("SELECT channel_id FROM analysis_runs WHERE id=?", (int(candidate["run_id"]),)).fetchone()
            channel_id = str(run[0] or "") if run else ""
            db.execute(
                """INSERT INTO physical_clips
                   (candidate_id,source_id,title,path,duration,category,score,start_time,end_time,channel_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(candidate_id) DO UPDATE SET source_id=excluded.source_id,
                     title=excluded.title,path=excluded.path,duration=excluded.duration,
                     category=excluded.category,score=excluded.score,start_time=excluded.start_time,
                     end_time=excluded.end_time,channel_id=excluded.channel_id,created_at=CURRENT_TIMESTAMP""",
                (candidate["id"], candidate["source_id"], title, str(path), duration,
                 candidate["category"], candidate["score"], candidate["start_time"], candidate["end_time"], channel_id or None),
            )
            row = db.execute(
                "SELECT id FROM physical_clips WHERE candidate_id=?", (candidate["id"],)
            ).fetchone()
            return int(row["id"])

    def delete_physical_clip(self, clip_id: int) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM physical_clips WHERE id=?", (clip_id,))

    def paths_of_registered_physical_clips(self):
        with self.connect() as db:
            return [row[0] for row in db.execute("SELECT path FROM physical_clips")]

    def register_alternate_clip(self, path: Path, duration: float) -> int:
        path = Path(path).resolve()
        stat = path.stat()
        with self.connect() as db:
            row = db.execute("SELECT * FROM alternate_clips WHERE source_path=?", (str(path),)).fetchone()
            if row:
                changed = (int(row["source_size"]) != stat.st_size
                           or int(row["source_mtime_ns"]) != stat.st_mtime_ns)
                if changed:
                    db.execute("""UPDATE alternate_clips SET title=?,duration=?,source_size=?,source_mtime_ns=?,
                        prepared_path='',finished_path='',status='Ожидает обработки',error='',updated_at=CURRENT_TIMESTAMP
                        WHERE id=?""", (path.name, duration, stat.st_size, stat.st_mtime_ns, row["id"]))
                else:
                    db.execute("UPDATE alternate_clips SET title=?,duration=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                               (path.name, duration, row["id"]))
                return int(row["id"])
            cur = db.execute("""INSERT INTO alternate_clips
                (source_path,title,duration,source_size,source_mtime_ns,status)
                VALUES(?,?,?,?,?,'Ожидает обработки')""",
                (str(path), path.name, duration, stat.st_size, stat.st_mtime_ns))
            return int(cur.lastrowid)

    def alternate_clips(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM alternate_clips ORDER BY created_at DESC,id DESC").fetchall()

    def alternate_clip(self, clip_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM alternate_clips WHERE id=?", (clip_id,)).fetchone()

    def update_alternate_clip(self, clip_id: int, **values) -> None:
        allowed = {"prepared_path", "finished_path", "status", "error", "channel_id"}
        updates = {key: value for key, value in values.items() if key in allowed}
        if not updates:
            return
        assignments = ",".join(f"{key}=?" for key in updates)
        with self.connect() as db:
            db.execute(f"UPDATE alternate_clips SET {assignments},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (*updates.values(), int(clip_id)))

    def save_alternate_montage(self, alternate_clip_id: int, title: str, path: Path,
                               duration: float, signature: str, prepared_path: Path,
                               channel_id: str = "") -> int:
        with self.connect() as db:
            if not channel_id:
                row = db.execute("SELECT channel_id FROM alternate_clips WHERE id=?", (int(alternate_clip_id),)).fetchone()
                channel_id = str(row[0] or "") if row else ""
            existing = db.execute("SELECT id FROM finished_videos WHERE montage_signature=?", (signature,)).fetchone()
            if existing:
                db.execute("""UPDATE finished_videos SET title=?,path=?,duration=?,alternate_clip_id=?,channel_id=?
                    WHERE id=?""", (title, str(path), duration, int(alternate_clip_id), channel_id, existing[0]))
                finished_id = int(existing[0])
            else:
                cur = db.execute("""INSERT INTO finished_videos
                    (title,path,duration,resolution,alternate_clip_id,montage_signature,channel_id)
                    VALUES(?,?,?,'1080 × 1920',?,?,?)""",
                    (title, str(path), duration, int(alternate_clip_id), signature, channel_id))
                finished_id = int(cur.lastrowid)
            db.execute("""UPDATE alternate_clips SET prepared_path=?,finished_path=?,status='Готово',error='',
                updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (str(prepared_path), str(path), int(alternate_clip_id)))
            return finished_id

    def get_setting(self, key: str, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row else default

    def set_setting(self, key: str, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))

    def youtube_publications(self, channel_id: str | None = None):
        with self.connect() as db:
            if channel_id:
                return db.execute("SELECT * FROM youtube_publications WHERE channel_id=? ORDER BY upload_at_utc,created_at,id", (str(channel_id),)).fetchall()
            return db.execute("SELECT * FROM youtube_publications ORDER BY upload_at_utc,created_at,id").fetchall()

    def enqueue_youtube_file(self, file_hash: str, path: str, channel_id: str,
                             title: str, description: str, finished_id=None):
        with self.connect() as db:
            db.execute("""INSERT INTO youtube_publications(file_hash,finished_id,local_path,channel_id,title,description,status)
                VALUES(?,?,?,?,?,?,'Готов к загрузке') ON CONFLICT(file_hash,channel_id) DO UPDATE SET
                local_path=excluded.local_path,finished_id=COALESCE(excluded.finished_id,youtube_publications.finished_id),
                updated_at=CURRENT_TIMESTAMP""",
                (file_hash, finished_id, path, channel_id, title, description))
            return int(db.execute("SELECT id FROM youtube_publications WHERE file_hash=? AND channel_id=?",
                                  (file_hash, channel_id)).fetchone()[0])

    def schedule_youtube_queue(self, channel_id: str, now_local, today_slots, future_slots):
        """Assign future slots under a write lock, enforcing the per-channel daily limit."""
        from datetime import datetime
        from app.services.youtube import TIMEZONE
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("""SELECT * FROM youtube_publications WHERE channel_id=?
                AND status IN ('Готов к загрузке','Ошибка','Требует повторной попытки')
                AND video_id='' ORDER BY created_at,id""", (channel_id,)).fetchall()
            for row in pending:
                if row["upload_at_utc"]:
                    continue
                slot = self._next_youtube_slot(db, channel_id, now_local, today_slots, future_slots)
                db.execute("UPDATE youtube_publications SET upload_at_utc=?,status='Ожидает загрузки',error='',updated_at=CURRENT_TIMESTAMP WHERE id=?",
                           (slot.astimezone(TIMEZONE).astimezone(__import__('datetime').timezone.utc).isoformat(), row["id"]))

    @staticmethod
    def _next_youtube_slot(db, channel_id, now_local, today_slots, future_slots):
        from datetime import datetime, time, timedelta
        from app.services.youtube import TIMEZONE
        counts = {}
        for row in db.execute("SELECT upload_at_utc FROM youtube_publications WHERE channel_id=? AND upload_at_utc<>'' AND status NOT IN ('Ошибка','Готов к загрузке','Требует повторной попытки')", (channel_id,)):
            try:
                dt = datetime.fromisoformat(row[0]).astimezone(TIMEZONE)
                counts[dt.date()] = counts.get(dt.date(), 0) + 1
            except ValueError:
                continue
        for day_offset in range(0, 1000):
            day = now_local.date() + timedelta(days=day_offset)
            configured = today_slots if day_offset == 0 else future_slots
            for hm in configured:
                hh, mm = map(int, hm.split(':'))
                slot = datetime.combine(day, time(hh, mm), TIMEZONE)
                if slot <= now_local or counts.get(day, 0) >= 3:
                    continue
                taken = False
                for existing in db.execute("SELECT upload_at_utc FROM youtube_publications WHERE channel_id=? AND upload_at_utc<>'' AND status NOT IN ('Ошибка','Готов к загрузке','Требует повторной попытки')", (channel_id,)):
                    try:
                        if datetime.fromisoformat(existing[0]).astimezone(TIMEZONE) == slot:
                            taken = True; break
                    except ValueError:
                        pass
                if not taken:
                    return slot
        raise RuntimeError("Не удалось подобрать свободный слот публикации.")

    def youtube_update(self, item_id: int, **values):
        allowed = {"title", "description", "channel_id", "video_id", "upload_at_utc", "uploaded_at_utc",
                   "status", "processing_status", "resumable_uri", "progress", "error", "local_path"}
        updates = {key: value for key, value in values.items() if key in allowed}
        if not updates:
            return
        assignments = ",".join(f"{key}=?" for key in updates)
        with self.connect() as db:
            db.execute(f"UPDATE youtube_publications SET {assignments},updated_at=CURRENT_TIMESTAMP WHERE id=?",
                       (*updates.values(), int(item_id)))

    def youtube_item(self, item_id: int):
        with self.connect() as db:
            return db.execute("SELECT * FROM youtube_publications WHERE id=?", (int(item_id),)).fetchone()

    def youtube_context(self, finished_id: int | None):
        if not finished_id:
            return "", ""
        with self.connect() as db:
            row = db.execute("""SELECT f.title,p.title clip_title,c.start_time,c.end_time,c.transcript_id
                FROM finished_videos f LEFT JOIN physical_clips p ON p.id=f.source_clip_id
                LEFT JOIN highlight_candidates c ON c.id=p.candidate_id WHERE f.id=?""", (int(finished_id),)).fetchone()
            if not row:
                return "", ""
            text = ""
            if row["transcript_id"]:
                segments = db.execute("""SELECT text FROM transcript_segments WHERE transcript_id=?
                    AND end>? AND start<? ORDER BY segment_index""",
                    (row["transcript_id"], row["start_time"] or 0, row["end_time"] or 1e15)).fetchall()
                text = " ".join(str(s[0]) for s in segments)
            return (str(row["clip_title"] or row["title"]), text[:14000])

    def youtube_mark_uploaded(self, item_id: int, video_id: str, uploaded_at_utc: str, processing_status="processing"):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE youtube_publications SET video_id=?,uploaded_at_utc=?,status='Загружен',
                progress=1,resumable_uri='',processing_status=?,error='',updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (video_id, uploaded_at_utc, processing_status, int(item_id)))

    def youtube_claim_upload(self, item_id: int) -> bool:
        """Atomic cross-process claim; permits recovery of a worker abandoned for 30+ minutes."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE youtube_publications SET status='Загружается',progress=0,error='',
                updated_at=CURRENT_TIMESTAMP WHERE id=? AND video_id='' AND
                (status IN ('Ожидает загрузки','Требует повторной попытки','Ошибка') OR
                 (status='Загружается' AND updated_at<datetime('now','-30 minutes')))""", (int(item_id),)).rowcount
            return changed == 1

    def clips(self):
        with self.connect() as db:
            return db.execute("SELECT clips.*, COALESCE(source_videos.title,'Демонстрационный проект') source_title FROM clips LEFT JOIN source_videos ON source_videos.id=clips.source_id ORDER BY score DESC").fetchall()
