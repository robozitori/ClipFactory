"""Local Ollama API client. No model pulls or remote endpoints are used."""
import json
import urllib.error
import urllib.request

OLLAMA_URL = "http://127.0.0.1:11434"


class OllamaError(RuntimeError):
    pass


class OllamaClient:
    def __init__(self, base_url: str = OLLAMA_URL, timeout: float = 20):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, endpoint: str, body: dict | None = None, timeout: float | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.base_url + endpoint, data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method="POST" if data else "GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:1200]
            if exc.code == 404 and endpoint == "/api/show":
                raise OllamaError("Выбранной модели нет в Ollama. Установите её вручную командой ollama pull <модель> и повторите проверку.") from exc
            if any(word in body.casefold() for word in ("out of memory", "not enough memory", "requires more system memory", "failed to allocate")):
                raise OllamaError("Ollama не хватает оперативной или видеопамяти для выбранной модели. Уменьшите размер контекста или выберите более лёгкую модель.") from exc
            raise OllamaError(f"Ollama ответила HTTP {exc.code}: {body or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise OllamaError(f"Не удалось подключиться к локальной Ollama ({self.base_url}). Проверьте, что приложение Ollama запущено. {exc}") from exc

    def version(self) -> str:
        return str(self._request("/api/version").get("version", "неизвестная версия"))

    def models(self) -> list[dict]:
        payload = self._request("/api/tags")
        return payload.get("models", [])

    def show(self, model: str) -> dict:
        result = self._request("/api/show", {"model": model})
        context = result.get("model_info", {})
        lengths = [int(v) for k, v in context.items() if k.endswith(".context_length") and isinstance(v, (int, float))]
        if not lengths:
            lengths = [int(v) for k, v in result.get("details", {}).items() if k == "context_length" and isinstance(v, (int, float))]
        return {"context_length": max(lengths) if lengths else 4096, "capabilities": result.get("capabilities", [])}

    def chat_stream(self, model: str, messages: list[dict], schema: dict,
                    num_ctx: int, cancelled, on_token=None, num_predict: int = 4096) -> str:
        body = {
            "model": model,
            "messages": messages,
            "format": schema,
            "stream": True,
            "think": False,
            "keep_alive": "5m",
            "options": {"temperature": 0, "num_ctx": int(num_ctx), "num_predict": int(num_predict)},
        }
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/api/chat", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        output = []
        self.last_response = {"done": False, "done_reason": "", "eval_count": 0,
                              "prompt_eval_count": 0, "content": "", "content_parts": output}
        try:
            # Ollama can take a while to load the chosen GGUF before returning
            # headers. After headers arrive, tighten the read timeout so cancel
            # remains responsive between streamed JSON lines.
            response = urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as exc:
            body_text = exc.read().decode("utf-8", "replace")[:1200]
            if exc.code == 404:
                raise OllamaError("Выбранной модели нет в Ollama. Загрузка не выполнялась. Установите её вручную командой ollama pull <модель>.") from exc
            if any(word in body_text.casefold() for word in ("out of memory", "not enough memory", "requires more system memory", "failed to allocate")):
                raise OllamaError("Ollama не хватает оперативной или видеопамяти для выбранной модели. Уменьшите размер контекста или выберите более лёгкую модель.") from exc
            if exc.code == 400 and "think" in body_text.lower():
                raise OllamaError("Установленная версия Ollama не поддерживает JSON-анализ с отключённым thinking. Обновите Ollama.") from exc
            raise OllamaError(f"Ошибка Ollama HTTP {exc.code}: {body_text or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OllamaError(f"Не удалось подключиться к локальной Ollama. Проверьте её запуск и доступную память. {exc}") from exc

        try:
            try:
                response.fp.raw._sock.settimeout(5)
            except (AttributeError, OSError):
                pass
            with response:
                while True:
                    if cancelled():
                        raise InterruptedError("Анализ отменён пользователем")
                    try:
                        raw_line = response.readline()
                    except TimeoutError:
                        # Keep the stream cancellable even if a model pauses
                        # before its next token or is still loading into RAM.
                        continue
                    if not raw_line:
                        break
                    if not raw_line.strip():
                        continue
                    try:
                        part = json.loads(raw_line.decode("utf-8"))
                    except json.JSONDecodeError as exc:
                        raise OllamaError("Ollama вернула повреждённый JSON-поток.") from exc
                    message = part.get("message") or {}
                    content = message.get("content") or ""
                    if content:
                        output.append(content)
                        if on_token:
                            on_token(content)
                    if part.get("error"):
                        error = str(part["error"])
                        if any(word in error.casefold() for word in ("out of memory", "not enough memory", "requires more system memory", "failed to allocate")):
                            raise OllamaError("Ollama не хватает оперативной или видеопамяти для выбранной модели. Уменьшите размер контекста или выберите более лёгкую модель.")
                        raise OllamaError(error)
                    if part.get("done"):
                        self.last_response.update({
                            "done": True,
                            "done_reason": str(part.get("done_reason") or ""),
                            "eval_count": int(part.get("eval_count") or 0),
                            "prompt_eval_count": int(part.get("prompt_eval_count") or 0),
                        })
                        break
        except MemoryError as exc:
            raise OllamaError("Недостаточно оперативной памяти для ответа Ollama. Уменьшите размер части или выберите более лёгкую модель.") from exc
        except TimeoutError as exc:
            raise OllamaError("Ollama слишком долго не возвращала данные. Частично сформированный блок не сохранён.") from exc
        joined = "".join(output)
        self.last_response["content"] = joined
        if not self.last_response["done"]:
            raise OllamaError("Ollama завершила поток без признака окончания ответа.")
        if self.last_response["done_reason"] == "length":
            raise OllamaError("Ответ Ollama достиг лимита генерации и был усечён.")
        return joined
