import hashlib
import json
import logging
import time

from PySide6.QtCore import QThread, Signal

from app.database.store import Store
from app.services.highlight_analysis import (
    ANALYSIS_SCHEMA, REVIEW_SCHEMA, _clean_reason, build_chunks, chunk_messages,
    parse_candidates, review_messages,
)
from app.services.ollama import OllamaClient, OllamaError

log = logging.getLogger(__name__)


def _response_content(client, fallback=""):
    state = getattr(client, "last_response", {})
    return state.get("content") or "".join(state.get("content_parts", [])) or fallback


class OllamaStatusWorker(QThread):
    result = Signal(object, str)

    def run(self):
        try:
            client = OllamaClient(timeout=8)
            version = client.version()
            models = client.models()
            self.result.emit(models, f"Ollama {version} доступна · моделей: {len(models)}")
        except Exception as exc:
            self.result.emit([], str(exc))


class HighlightAnalysisWorker(QThread):
    progress = Signal(int, str)
    candidate_saved = Signal()
    completed = Signal(int, int, float)
    cancelled = Signal(int, int, float)
    failed = Signal(str, int, int, float)

    def __init__(self, db_path, source, transcript, segments, model,
                 context_tokens=6000, overlap_seconds=30, run_id=None,
                 expand_short_context=False):
        super().__init__()
        self.db_path = str(db_path)
        self.source = dict(source)
        self.transcript = dict(transcript)
        self.segments = [dict(s) for s in segments]
        self.model = model.strip()
        self.context_tokens = int(context_tokens)
        self.overlap_seconds = int(overlap_seconds)
        self.run_id = run_id
        self.expand_short_context = bool(expand_short_context)
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        started = time.monotonic()
        store = Store(__import__("pathlib").Path(self.db_path))
        completed_chunks = 0
        failed_chunks = 0
        accepted_candidates = 0
        rejected_candidates = 0
        deduplicated_candidates = 0
        total_chunks = 0
        if self.run_id is None:
            self.run_id = store.create_analysis_run(
                self.source["id"], self.transcript["id"], self.source["title"],
                self.source["path"], self.model, 0,
            )
        client = OllamaClient(timeout=90)
        try:
            if self._cancel:
                raise InterruptedError
            self.progress.emit(1, "Проверка локального сервера Ollama")
            models = client.models()
            if not any(m.get("name") == self.model or m.get("model") == self.model for m in models):
                raise OllamaError("Выбранная модель не установлена в Ollama. Автоматическая загрузка отключена; установите модель вручную и обновите список.")
            self.progress.emit(2, f"Проверка модели {self.model}")
            model_info = client.show(self.model)
            chunks, effective_context = build_chunks(
                self.segments, self.context_tokens, model_info["context_length"], self.overlap_seconds,
            )
            if not chunks:
                raise OllamaError("У выбранной транскрипции нет сегментов для анализа.")
            total_chunks = len(chunks)
            source_duration = float(self.source.get("duration") or (self.segments[-1]["end"] if self.segments else 0))
            log.info("Analysis started: run=%s source_id=%s files=1 duration=%.2fs transcript_segments=%s chunks=%s model=%s context=%s",
                     self.run_id, self.source.get("id"), source_duration, len(self.segments), total_chunks,
                     self.model, effective_context)
            with store.connect() as db:
                db.execute("UPDATE analysis_runs SET total_chunks=? WHERE id=?", (total_chunks, self.run_id))
            self.progress.emit(3, f"Транскрипция разбита на {len(chunks)} частей · контекст {effective_context} токенов")

            for index, chunk in enumerate(chunks):
                if self._cancel:
                    raise InterruptedError
                messages = chunk_messages(chunk, index + 1, len(chunks))
                content_hash = hashlib.sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                store.record_analysis_chunk(self.run_id, index, content_hash, "processing")
                chunk_start = min(float(s["start"]) for s in chunk)
                chunk_end = max(float(s["end"]) for s in chunk)
                self.progress.emit(5 + int(70 * index / max(1, len(chunks)),),
                                   f"Анализ части {index + 1}/{len(chunks)} · {self.model}")
                try:
                    content = ""
                    valid = rejected = None
                    last_error = None
                    for attempt in range(2):
                        request_messages = messages if not attempt else [*messages, {"role": "user", "content":
                            "Предыдущий ответ не прошёл проверку JSON. Повтори анализ этого блока и верни только компактный JSON по схеме. Не пропускай подходящие моменты, до 5 кандидатов, без Markdown и дополнительных полей."}]
                        try:
                            content = client.chat_stream(
                                self.model, request_messages, ANALYSIS_SCHEMA, effective_context,
                                cancelled=lambda: self._cancel, num_predict=4096 if attempt == 0 else 6144,
                            )
                            valid, rejected = parse_candidates(
                                content, chunk, self.segments, self.expand_short_context,
                            )
                            # Models often identify the right event but return only
                            # its short spoken reaction as boundaries. Ask once more
                            # for a natural, self-contained 20–60 second span around
                            # those anchors; the normal timestamp validator remains
                            # the final authority and can still reject the result.
                            duration_rejections = [item for item in rejected if "длительность" in item]
                            if duration_rejections and not self._cancel:
                                refinement = (
                                    "Проверка таймкодов отклонила короткие границы:\n- "
                                    + "\n- ".join(duration_rejections[:5])
                                    + "\nПовторно проверь исходный блок. Если событие достойно отдельного ролика,"
                                    " выбери реальные first_segment_id/last_segment_id так, чтобы захватить связанную"
                                    " подводку и последствия/реакцию и получить 20–60 секунд по временным меткам."
                                    " Не растягивай эпизод тишиной или посторонними фразами. Если цельного момента такой"
                                    " длины нет, верни пустой candidates. Верни только JSON по той же схеме."
                                )
                                refined = client.chat_stream(
                                    self.model, [*messages, {"role": "assistant", "content": content},
                                                 {"role": "user", "content": refinement}],
                                    ANALYSIS_SCHEMA, effective_context,
                                    cancelled=lambda: self._cancel, num_predict=4096,
                                )
                                refined_valid, refined_rejected = parse_candidates(
                                    refined, chunk, self.segments, self.expand_short_context,
                                )
                                valid.extend(refined_valid)
                                rejected.extend(refined_rejected)
                                content = refined
                            last_error = None
                            break
                        except InterruptedError:
                            raise
                        except Exception as exc:
                            last_error = exc
                            content = _response_content(client, content)
                            if attempt == 0:
                                log.warning("Analysis chunk retry: run=%s chunk=%s/%s error=%s",
                                            self.run_id, index + 1, len(chunks), exc)
                    if last_error is not None:
                        raise last_error
                    accepted_candidates += len(valid)
                    rejected_candidates += len(rejected)
                    count_before = len(store.analysis_candidates(self.run_id))
                    for candidate, segment_ids in valid:
                        if self._cancel:
                            raise InterruptedError
                        store.save_candidate(
                            self.run_id, self.source["id"], self.transcript["id"], segment_ids, candidate,
                        )
                        self.candidate_saved.emit()
                    for problem in rejected:
                        log.info("Ollama candidate validation: run=%s chunk=%s/%s problem=%s",
                                 self.run_id, index + 1, len(chunks), problem)
                    count_after = len(store.analysis_candidates(self.run_id))
                    deduplicated_candidates += max(0, len(valid) - (count_after - count_before))
                    store.record_analysis_chunk(self.run_id, index, content_hash, "complete", content)
                    response_meta = getattr(client, "last_response", {})
                    log.info("Analysis chunk complete: run=%s chunk=%s/%s span=%.2f-%.2fs segments=%s accepted=%s rejected=%s cumulative_unique=%s eval_tokens=%s done_reason=%s",
                             self.run_id, index + 1, len(chunks), chunk_start, chunk_end, len(chunk),
                             len(valid), len(rejected), count_after, response_meta.get("eval_count", 0),
                             response_meta.get("done_reason", ""))
                except InterruptedError:
                    store.record_analysis_chunk(self.run_id, index, content_hash, "cancelled", error="Анализ отменён пользователем")
                    raise
                except Exception as exc:
                    failed_chunks += 1
                    response_text = _response_content(client, content)
                    store.record_analysis_chunk(self.run_id, index, content_hash, "error",
                                                response_json=response_text, error=str(exc))
                    log.exception("Analysis chunk failed; continuing: run=%s chunk=%s/%s span=%.2f-%.2fs",
                                  self.run_id, index + 1, len(chunks), chunk_start, chunk_end)
                else:
                    completed_chunks += 1
                store.set_analysis_run_status(
                    self.run_id, "running", completed_chunks, time.monotonic() - started,
                )

            if self._cancel:
                raise InterruptedError

            # Re-evaluate every accepted candidate in small batches so no fixed
            # candidate cap silently drops moments from longer recordings.
            best = [dict(item) for item in store.analysis_candidates(self.run_id)]
            review_batches = [best[offset:offset + 4] for offset in range(0, len(best), 4)]
            if review_batches:
                total_chunks += len(review_batches)
                with store.connect() as db:
                    db.execute("UPDATE analysis_runs SET total_chunks=? WHERE id=?", (total_chunks, self.run_id))
                for batch_index, review_items in enumerate(review_batches):
                    if self._cancel:
                        raise InterruptedError
                    messages = review_messages(review_items, self.segments)
                    content_hash = hashlib.sha256(json.dumps(messages, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                    review_index = len(chunks) + batch_index
                    store.record_analysis_chunk(self.run_id, review_index, content_hash, "processing")
                    self.progress.emit(75 + int(20 * batch_index / max(1, len(review_batches)),),
                                       f"Повторная оценка кандидатов {batch_index+1}/{len(review_batches)}")
                    try:
                        review_content = ""
                        reviews = None
                        last_error = None
                        for attempt in range(2):
                            request_messages = messages if not attempt else [*messages, {"role": "user", "content":
                                "Предыдущий ответ не прошёл проверку JSON. Повтори оценку тех же кандидатов и верни только компактный JSON по схеме."}]
                            try:
                                review_content = client.chat_stream(self.model, request_messages, REVIEW_SCHEMA,
                                    effective_context, cancelled=lambda: self._cancel, num_predict=3072)
                                reviews = json.loads(review_content).get("reviews", [])
                                last_error = None
                                break
                            except InterruptedError:
                                raise
                            except Exception as exc:
                                last_error = exc
                                review_content = _response_content(client, review_content)
                        if last_error is not None:
                            raise last_error
                        candidate_ids = {int(item["id"]): item for item in review_items}
                        for review in reviews:
                            candidate_id = int(review.get("candidate_id", -1))
                            original = candidate_ids.get(candidate_id)
                            if not original:
                                continue
                            score = max(1, min(10, int(review.get("score", original["score"]))))
                            if not review.get("keep", True): score = min(score, 3)
                            store.update_candidate(candidate_id, score=min(score, int(original["score"])),
                                reason=_clean_reason(str(review.get("reason", original["reason"])), original["description"]))
                            self.candidate_saved.emit()
                        store.record_analysis_chunk(self.run_id, review_index, content_hash, "complete", review_content)
                        log.info("Candidate review complete: run=%s batch=%s/%s candidates=%s returned=%s",
                                 self.run_id, batch_index + 1, len(review_batches), len(review_items), len(reviews))
                    except InterruptedError:
                        store.record_analysis_chunk(self.run_id, review_index, content_hash, "cancelled", error="Анализ отменён пользователем")
                        raise
                    except Exception as exc:
                        failed_chunks += 1
                        response_text = _response_content(client, review_content)
                        store.record_analysis_chunk(self.run_id, review_index, content_hash, "error",
                                                    response_json=response_text, error=str(exc))
                        log.exception("Candidate review failed; continuing: run=%s batch=%s/%s",
                                      self.run_id, batch_index + 1, len(review_batches))
                    else:
                        completed_chunks += 1
                    store.set_analysis_run_status(
                        self.run_id, "running", completed_chunks, time.monotonic() - started,
                    )

            elapsed = time.monotonic() - started
            final_status = "partial" if failed_chunks else "complete"
            error_summary = f"{failed_chunks} частей не удалось обработать; ошибки записаны в журнал." if failed_chunks else ""
            store.set_analysis_run_status(self.run_id, final_status, completed_chunks, elapsed, error_summary)
            count = len(store.analysis_candidates(self.run_id))
            quality_candidates = sum(int(item["score"]) >= 4 for item in store.analysis_candidates(self.run_id))
            log.info("Analysis finished: run=%s status=%s duration=%.2fs chunks_total=%s chunks_ok=%s chunks_error=%s candidates_valid=%s candidates_deduplicated=%s candidates_unique=%s candidates_score_ge4=%s",
                     self.run_id, final_status, elapsed, total_chunks, completed_chunks, failed_chunks,
                     accepted_candidates, deduplicated_candidates, count, quality_candidates)
            self.progress.emit(100, f"Анализ завершён · моментов: {count} · частей с ошибкой: {failed_chunks}")
            self.completed.emit(self.run_id, count, elapsed)
        except InterruptedError:
            elapsed = time.monotonic() - started
            status = "cancelled" if completed_chunks == 0 else "partial"
            store.set_analysis_run_status(self.run_id, status, completed_chunks, elapsed, "Анализ отменён пользователем")
            self.cancelled.emit(self.run_id, len(store.analysis_candidates(self.run_id)), elapsed)
        except MemoryError as exc:
            message = "Недостаточно оперативной памяти. Уже сохранённые кандидаты остались доступны; уменьшите размер частей или выберите более лёгкую модель."
            elapsed = time.monotonic() - started
            status = "partial" if completed_chunks else "failed"
            store.set_analysis_run_status(self.run_id, status, completed_chunks, elapsed, message)
            log.exception("Out of memory during local highlight analysis")
            self.failed.emit(message, self.run_id, len(store.analysis_candidates(self.run_id)), elapsed)
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            elapsed = time.monotonic() - started
            status = "partial" if completed_chunks else "failed"
            try:
                store.set_analysis_run_status(self.run_id, status, completed_chunks, elapsed, message)
            except Exception:
                log.exception("Could not update analysis run status")
            log.exception("Local Ollama analysis failed")
            self.failed.emit(message, self.run_id, len(store.analysis_candidates(self.run_id)), elapsed)
