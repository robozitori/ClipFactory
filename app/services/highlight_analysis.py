"""Transcript chunking, schema, and strict candidate validation for local LLM analysis."""
import json
import re

CATEGORIES = ("FUNNY", "STORY", "EMOTIONAL", "CONFLICT", "OPINION", "SURPRISE", "INTERESTING")

ANALYSIS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"candidates": {
        "type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "first_segment_id": {"type": "integer"},
                "last_segment_id": {"type": "integer"},
                "category": {"type": "string", "enum": list(CATEGORIES)},
                "score": {"type": "integer", "minimum": 1, "maximum": 10},
                "description": {"type": "string", "maxLength": 260},
                "hook": {"type": "string", "maxLength": 240},
                "reason": {"type": "string", "maxLength": 500},
            },
            "required": ["first_segment_id", "last_segment_id", "category", "score", "description", "hook", "reason"],
        },
    }},
    "required": ["candidates"],
}

REVIEW_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"reviews": {
        "type": "array", "maxItems": 4, "items": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "candidate_id": {"type": "integer"},
                "keep": {"type": "boolean"},
                "score": {"type": "integer", "minimum": 1, "maximum": 10},
                "reason": {"type": "string", "maxLength": 600},
            },
            "required": ["candidate_id", "keep", "score", "reason"],
        },
    }},
    "required": ["reviews"],
}

SYSTEM_PROMPT = """Ты редактор коротких вертикальных роликов и анализируешь русскую транскрипцию стрима, интервью или видео.
Цель — отобрать самодостаточные моменты, которые могут удержать внимание зрителя; не выбирай обычные фразы лишь за эмоциональные слова.
Верни только JSON по заданной схеме. Не придумывай таймкоды и не исправляй текст транскрипции.
Границы задавай только существующими first_segment_id и last_segment_id из входа. Каждый кандидат должен длиться от 20 до 60 секунд включительно, а сегменты — быть последовательными. Временные метки рядом с каждым сегментом — единственный источник длительности: не называй длительность по памяти и не считай, что несколько коротких реплик автоматически занимают 20 секунд. Сначала найди событие-якорь, затем выбери полные границы самостоятельного эпизода: включи уместную подводку до события и реакцию/развязку после него. Расширяй границы только по связанному контексту, не набирай длительность тишиной, рекламой или посторонним разговором. Если событие нельзя естественно расширить до цельного фрагмента 20–60 секунд, пропусти его. Если длинная история содержит несколько самостоятельных частей, предлагай отдельные моменты только когда у каждой части есть достаточный контекст и завершённая мысль; не дели историю произвольно.
Оценивай консервативно: 1–3 слабый/обычный эпизод, 4–5 умеренно полезный, 6–7 хороший самостоятельный момент, 8–9 сильный и цепляющий, 10 исключительный. Не ставь высокую оценку только за громкую эмоцию.
Категории: FUNNY — реально смешная шутка/ситуация; STORY — связный личный опыт с развитием/развязкой; EMOTIONAL — отчётливая личная эмоциональная реакция; CONFLICT — конкретное столкновение позиций; OPINION — ясно выраженное необычное мнение; SURPRISE — неожиданный поворот/факт; INTERESTING — сильный содержательный фрагмент, не подходящий точнее ни к одной другой категории. Выбирай наиболее точную категорию, не относись ко всему интервью к INTERESTING.
При оценке учитывай интерес разговора, эмоцию, понятность без остального видео, сильное начало, завершённость мысли/истории и вероятность досмотра. Описание, причина и hook должны быть конкретными, основанными на сегментах и не добавлять деталей, которых в транскрипции нет. Не называй событий, людей, мотивов или развязок, если они прямо не следуют из текста; при ошибках распознавания формулируй нейтрально.
Не упоминай вычисленную длительность в description или reason — приложение вычисляет её по сегментам. Одна лишь серьёзная тема не делает фрагмент интересным; для самостоятельности покажи конкретное событие, личную историю, аргумент или поворот. Избегай дублирования одного эпизода в блоке.
Hook должен дословно взят из транскрипции. Если нет подходящих моментов, верни пустой candidates.
На один блок предложи от 0 до 5 действительно подходящих и различных кандидатов. Лучше вернуть меньше результатов, чем обычные фразы."""


def _line(segment: dict) -> str:
    return f"[{segment['segment_index']}] {segment['start']:.2f}-{segment['end']:.2f}s {segment['text'].strip()}"


def _clean_reason(value: str, description: str) -> str:
    """Remove model-generated duration claims; duration is computed from media segments."""
    sentences = re.split(r"(?<=[.!?])\s+", str(value).strip())
    sentences = [sentence for sentence in sentences if not re.search(
        r"(?:длительн|секунд|\bсек\b|\bseconds?\b|\bduration\b|20\s*[-–—]\s*60|критери[яю].{0,30}20)",
        sentence, re.IGNORECASE,
    )]
    cleaned = " ".join(sentence.strip() for sentence in sentences if sentence.strip())
    if not cleaned:
        cleaned = f"Выбран за конкретный самостоятельный эпизод: {description.strip()}"
    return cleaned[:900]


def build_chunks(segments: list[dict], preferred_tokens: int, model_context: int,
                 overlap_seconds: int = 30) -> tuple[list[list[dict]], int]:
    if not segments:
        return [], 0
    # Leave room for the system prompt, JSON schema, and answer within num_ctx.
    safe_context = max(2048, int(model_context) - 1200)
    num_ctx = min(int(preferred_tokens), safe_context)
    # Russian text commonly uses more tokens per character than English. Keep
    # the input budget conservative and reserve room for instructions/schema
    # and the candidate JSON response.
    char_limit = max(800, int((num_ctx - 1200) * 1.7))
    chunks = []
    start = 0
    while start < len(segments):
        size = 0
        end = start
        while end < len(segments):
            cost = len(_line(segments[end])) + 1
            if end > start and float(segments[end]["end"]) - float(segments[start]["start"]) > 240.0:
                break
            if end > start and size + cost > char_limit:
                break
            size += cost
            end += 1
        if end < len(segments):
            # Prefer a sentence end or pause near the target so nearby context
            # is not cut mid-thought.
            search_from = max(start + 1, end - max(3, (end - start) // 5))
            boundary = None
            for idx in range(search_from, end):
                current = segments[idx - 1]
                following = segments[idx]
                if re.search(r"[.!?…][\"»']?$", current["text"].strip()) or following["start"] - current["end"] >= 1.2:
                    boundary = idx
            if boundary is not None:
                end = boundary
        end = max(start + 1, end)
        chunk = segments[start:end]
        chunks.append(chunk)
        if end >= len(segments):
            break
        target = float(segments[end - 1]["end"]) - max(0, int(overlap_seconds))
        next_start = end
        while next_start > start + 1 and float(segments[next_start - 1]["start"]) > target:
            next_start -= 1
        start = max(start + 1, next_start)
    return chunks, num_ctx


def chunk_messages(segments: list[dict], index: int, total: int) -> list[dict]:
    payload = [_line(item) for item in segments]
    user = (
        f"Блок {index} из {total}. Оцени разговор целиком в рамках блока. Соседние блоки перекрываются, "
        "поэтому не дублируй один и тот же эпизод. Верни только моменты, которые подходят как самостоятельный Shorts.\n"
        "Обязательно используй временные метки в строках: first_segment_id и last_segment_id должны охватывать весь самостоятельный эпизод длительностью 20–60 секунд. Для короткого события включи связанную подводку и последующую реакцию только если получается цельная история; не выдумывай длительность и не заполняй интервал тишиной. Выбирай границы начала мысли и окончания реакции, а не только самую яркую короткую реплику.\n"
        "Сегменты:\n" + "\n".join(payload)
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def parse_candidates(content: str, chunk: list[dict], full_segments: list[dict],
                     expand_short_context: bool = False) -> tuple[list[tuple[dict, list[int]]], list[str]]:
    problems = []
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Ответ модели не соответствует JSON: {exc}") from exc
    chunk_by_index = {int(s["segment_index"]): s for s in chunk}
    source_by_index = {int(s["segment_index"]): s for s in full_segments}
    ordered_ids = sorted(source_by_index)
    sequence_position = {segment_id: pos for pos, segment_id in enumerate(ordered_ids)}
    chunk_ids = sorted(chunk_by_index)
    chunk_position = {segment_id: pos for pos, segment_id in enumerate(chunk_ids)}
    accepted = []
    for number, raw in enumerate(result.get("candidates", []), 1):
        try:
            first = int(raw["first_segment_id"])
            last = int(raw["last_segment_id"])
            if first > last or first not in chunk_by_index or last not in chunk_by_index:
                raise ValueError("границы ссылаются на отсутствующие сегменты")
            ids = list(range(first, last + 1))
            original_segment_count = len(ids)
            if any(idx not in chunk_by_index for idx in ids) or any(idx not in source_by_index for idx in ids):
                raise ValueError("в границах отсутствуют сегменты транскрипции")
            # If the model stops at a visibly incomplete transcript sentence,
            # include up to two following real segments to avoid an abrupt cut.
            # Never extend outside the strict 20–60 second window.
            while len(ids) < len(chunk_by_index) and not re.search(r"[.!?…][\"»']?$", source_by_index[ids[-1]]["text"].strip()):
                next_pos = sequence_position[ids[-1]] + 1
                if next_pos >= len(ordered_ids) or len(ids) >= original_segment_count + 2:
                    break
                next_id = ordered_ids[next_pos]
                if next_id not in source_by_index:
                    break
                next_segment = source_by_index[next_id]
                proposed_duration = float(next_segment["end"]) - float(source_by_index[first]["start"])
                if proposed_duration > 60.0:
                    break
                ids.append(next_id)
                last = next_id
            start_time = float(source_by_index[first]["start"])
            end_time = float(source_by_index[last]["end"])
            duration = end_time - start_time
            if duration < 20.0 and expand_short_context:
                # The LLM can find the right event but mark only the short spoken
                # reaction. Expand only to the smallest adjacent, continuous
                # transcript window that contains that anchor; this lets the
                # existing contextual review judge the full setup and aftermath.
                # Large silence gaps are not used to pad a clip to 20 seconds.
                first_pos, last_pos = chunk_position[first], chunk_position[last]
                windows = []
                for left in range(first_pos + 1):
                    for right in range(last_pos, len(chunk_ids)):
                        left_id, right_id = chunk_ids[left], chunk_ids[right]
                        candidate_start = float(source_by_index[left_id]["start"])
                        candidate_end = float(source_by_index[right_id]["end"])
                        candidate_duration = candidate_end - candidate_start
                        if candidate_duration < 20.0 or candidate_duration > 60.0:
                            continue
                        selected_ids = chunk_ids[left:right + 1]
                        gaps = [float(source_by_index[b]["start"]) - float(source_by_index[a]["end"])
                                for a, b in zip(selected_ids, selected_ids[1:])]
                        if any(gap > 4.0 for gap in gaps):
                            continue
                        added_before = start_time - candidate_start
                        added_after = candidate_end - end_time
                        windows.append(((candidate_duration, abs(added_before - added_after)),
                                        selected_ids, candidate_start, candidate_end))
                if windows:
                    _, ids, start_time, end_time = min(windows, key=lambda item: item[0])
                    first, last = ids[0], ids[-1]
                    duration = end_time - start_time
            if duration < 20.0 or duration > 60.0:
                raise ValueError(f"длительность {duration:.2f} сек вне диапазона 20–60 сек")
            category = str(raw["category"]).upper()
            if category not in CATEGORIES:
                raise ValueError("неизвестная категория")
            score = max(1, min(10, int(raw["score"])))
            text = " ".join(source_by_index[idx]["text"].strip() for idx in ids)
            hook = str(raw["hook"]).strip()
            if not hook or hook.casefold() not in text.casefold():
                hook = source_by_index[first]["text"].strip()[:240]
            candidate = {
                "start_time": start_time,
                "end_time": end_time,
                "category": category,
                "score": score,
                "description": str(raw["description"]).strip()[:260] or "Интересный момент разговора",
                "hook": hook[:240],
                "reason": _clean_reason(raw["reason"], str(raw["description"])),
            }
            accepted.append((candidate, ids))
        except (TypeError, KeyError, ValueError) as exc:
            problems.append(f"Кандидат {number} отклонён: {exc}")
    return accepted, problems


def review_messages(candidates: list[dict], segments: list[dict]) -> list[dict]:
    sections = []
    for candidate in candidates:
        padding = 18.0
        context = [s for s in segments if s["end"] >= candidate["start_time"] - padding and s["start"] <= candidate["end_time"] + padding]
        sections.append({
            "candidate_id": int(candidate["id"]),
            "candidate": {
                "category": candidate["category"], "score": candidate["score"],
                "start_time": candidate["start_time"], "end_time": candidate["end_time"],
                "description": candidate["description"], "hook": candidate["hook"], "reason": candidate["reason"],
            },
            "surrounding_transcript": [_line(s) for s in context],
        })
    prompt = (
        "Повторно и строго оцени лучшие первоначальные кандидаты с окружающим контекстом. "
        "Не меняй их таймкоды. Для каждого кандидата проверь, что обоснование и описание подтверждены окружающими строками. "
        "Отклони обычные/непонятные эпизоды, неподтверждённые утверждения, плохие начала и обрыв на полуслове; "
        "сохраняй самостоятельные истории, шутки, споры и неожиданные повороты. "
        "Используй те же консервативные оценки 1–10; reason называет конкретную подтверждённую деталь из контекста и почему она удерживает внимание. "
        "Не пересказывай выдуманные подробности из candidate.reason. Не упоминай длительность или номера сегментов в reason. "
        "Верни JSON reviews с исходным candidate_id.\n" + json.dumps(sections, ensure_ascii=False)
    )
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
