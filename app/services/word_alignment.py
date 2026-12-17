"""Align existing transcript words to genuine Faster-Whisper word timings."""
from difflib import SequenceMatcher
import re


def _normalized(token: str) -> str:
    return "".join(char for char in token.casefold() if char.isalnum())


def align_existing_words(segments: list[dict], recognized_words: list[dict],
                        minimum_coverage: float = 0.78) -> list[dict]:
    """Preserve saved transcript spelling while assigning only measured word intervals.

    Equal words and one-for-one recognizer substitutions inherit Faster-Whisper's
    measured interval. Insertions/deletions are left unmapped; no duration is
    invented by dividing a segment evenly.
    """
    expected = []
    for segment in segments:
        for token in re.findall(r"\S+", str(segment.get("text", ""))):
            key = _normalized(token)
            if key:
                expected.append(token)
    actual = []
    for word in sorted(recognized_words, key=lambda item: (float(item["start"]), float(item["end"]))):
        token = str(word.get("text", "")).strip()
        key = _normalized(token)
        start, end = float(word["start"]), float(word["end"])
        if key and end > start:
            actual.append({"text": token, "key": key, "start": start, "end": end})
    if not expected or not actual:
        raise ValueError("Не получены слова с временными метками. Повторите распознавание исходника.")

    expected_keys = [_normalized(token) for token in expected]
    n, m = len(expected_keys), len(actual)
    # Dynamic programming tolerates recognizer variants and hyphenated words
    # split into multiple acoustic tokens. Grouped acoustic tokens retain their
    # measured outer interval; we never divide a phrase duration mathematically.
    costs = [[float("inf")] * (m + 1) for _ in range(n + 1)]
    back = [[None] * (m + 1) for _ in range(n + 1)]
    costs[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            base = costs[i][j]
            if base == float("inf"):
                continue
            if i < n and base + .9 < costs[i + 1][j]:
                costs[i + 1][j] = base + .9; back[i + 1][j] = (i, j, "skip_expected", 0)
            if j < m and base + .35 < costs[i][j + 1]:
                costs[i][j + 1] = base + .35; back[i][j + 1] = (i, j, "skip_actual", 0)
            if i >= n or j >= m:
                continue
            for count in range(1, min(3, m-j) + 1):
                joined = "".join(word["key"] for word in actual[j:j+count])
                ratio = SequenceMatcher(None, expected_keys[i], joined, autojunk=False).ratio()
                if count == 1:
                    if ratio < .45:
                        continue
                    extra = 0.0
                else:
                    if ratio < .58:
                        continue
                    extra = .30 * (count - 1)
                    if actual[j]["key"] in {"и", "а", "но", "в", "во", "на", "к", "с"}:
                        extra += .35
                candidate = base + (1.0-ratio)*.65 + extra
                if candidate < costs[i+1][j+count]:
                    costs[i+1][j+count] = candidate
                    back[i+1][j+count] = (i, j, "map", count)

    mapped = {}
    i, j = n, m
    while i or j:
        step = back[i][j]
        if step is None:
            break
        pi, pj, operation, count = step
        if operation == "map":
            matched = actual[pj:pj+count]
            mapped[pi] = {"start": matched[0]["start"], "end": matched[-1]["end"]}
        i, j = pi, pj

    coverage = len(mapped) / len(expected)
    if coverage < minimum_coverage:
        raise ValueError(
            f"Точные таймкоды сопоставились только для {coverage:.0%} слов. "
            "Текст исходной транскрипции сохранён; повторно распознайте исходник "
            "той же моделью, прежде чем монтировать с субтитрами."
        )
    result = [{"start": mapped[index]["start"], "end": mapped[index]["end"], "text": token}
              for index, token in enumerate(expected) if index in mapped]
    return sorted(result, key=lambda item: (item["start"], item["end"]))
