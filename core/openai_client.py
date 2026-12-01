# -*- coding: utf-8 -*-
"""
Режим OpenAI-совместимых шлюзов: AnyModel, OpenRouter и подобные.

Такой шлюз не принимает видеофайл: через его API можно передать только
текст и картинки. Поэтому видео разбирается по окнам: из каждого окна
вынимаются кадры (по умолчанию раз в две секунды) и отдельно
расшифровывается речь через /v1/audio/transcriptions. Модель получает
кадры с отметками времени и текст расшифровки, а ответ приводится к тому
же виду, что у Gemini, — остальная программа не знает, какой провайдер
работает.
"""

import base64
import glob
import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from core.app_paths import get_ffmpeg_path
from core.gemini_client import SYSTEM_INSTRUCTION_TIFLO, parse_time_to_seconds
from core.video_splitter import analyze_media

# Один кадр раз в две секунды: точность тифлокомментариев и размер запроса.
FRAME_STEP_SEC = 2.0
# Длина окна анализа: 3 минуты — около 90 кадров на один запрос.
WINDOW_SEC = 180.0
# Кадры уменьшаются до этой ширины, чтобы запрос оставался лёгким.
FRAME_MAX_WIDTH = 512
FRAME_QUALITY = "5"


def normalize_openai_base(url: str) -> str:
    """Приводит адрес шлюза к base_url вида https://хост/v1.

    Пустая строка означает: адрес не задан. Схема по умолчанию — https,
    хвостовой слеш убирается, хвост /v1 добавляется, если его нет.
    """
    u = (url or "").strip()
    if not u:
        return ""
    if "://" not in u:
        u = "https://" + u
    u = u.rstrip("/")
    if not urlsplit(u).path.rstrip("/").endswith("/v1"):
        u += "/v1"
    return u


def _fmt_time(sec: float) -> str:
    """Секунды в строку ЧЧ:ММ:СС.мс."""
    if sec < 0:
        sec = 0.0
    total_ms = int(round(sec * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    m = (total_s // 60) % 60
    h = total_s // 3600
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


class OpenAICompatibleClient:
    """Клиент OpenAI-совместимого шлюза с тем же набором методов, что у Gemini."""

    def __init__(self, api_key: str, base_url: str,
                 ffmpeg_path: str = "", ffprobe_path: str = ""):
        self.api_key = (api_key or "").strip()
        self.base_url = normalize_openai_base(base_url)
        self.ffmpeg_path = ffmpeg_path
        self.ffprobe_path = ffprobe_path
        self.last_error = ""
        self._stt_model = ""
        from core.proxy_manager import ensure_proxy_configured
        ensure_proxy_configured()

    # ---------- транспорт ----------

    def set_api_key(self, api_key: str, base_url: Optional[str] = None):
        self.api_key = (api_key or "").strip()
        if base_url is not None:
            self.base_url = normalize_openai_base(base_url)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _error_text(response) -> str:
        """Достаёт текст ошибки сервера, не теряя его."""
        try:
            data = response.json()
        except Exception:
            data = None
        text = ""
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                text = err.get("message") or err.get("code") or ""
            elif isinstance(err, str):
                text = err
            if not text:
                text = data.get("message") or ""
        if not text:
            text = (response.text or "").strip()[:600]
        return f"Сервер вернул ошибку {response.status_code}: {text or 'без описания'}"

    def _get(self, path: str, timeout: int = 60) -> Any:
        response = requests.get(self.base_url + path, headers=self._headers(),
                                timeout=timeout)
        if response.status_code >= 400:
            raise RuntimeError(self._error_text(response))
        return response.json()

    def _post(self, path: str, payload: Dict[str, Any],
              timeout: int = 900) -> Any:
        response = requests.post(self.base_url + path, headers=self._headers(),
                                 json=payload, timeout=timeout)
        if response.status_code >= 400:
            raise RuntimeError(self._error_text(response))
        return response.json()

    # ---------- модели ----------

    def fetch_available_models(self) -> Tuple[List[str], List[str]]:
        """Список моделей шлюза. Возвращает (все модели, пустой список TTS).

        Озвучка Gemini через OpenAI-шлюз недоступна, поэтому второй список
        пустой: в окне озвучки остаётся SAPI5.
        """
        if not self.api_key:
            raise ValueError("API-ключ не задан!")
        if not self.base_url:
            raise ValueError("Адрес сервера API не задан. Для AnyModel это "
                             "https://anymodel.org/v1")
        data = self._get("/models", timeout=90)
        items = data.get("data", data) if isinstance(data, (dict, list)) else []
        models: List[str] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            model_id = (item.get("id") or "").strip()
            if not model_id:
                continue
            kind = str(item.get("kind") or item.get("type") or "").lower()
            # imageToText — это зрячие чат-модели, они как раз подходят.
            if kind in ("image", "video", "embedding", "stt", "rerank", "web"):
                continue
            if kind == "tts":
                continue
            models.append(model_id)

        def sort_key(name: str):
            low = name.lower()
            score = 0
            if "gemini" in low:
                score += 40
            if "gpt" in low:
                score += 30
            if "claude" in low:
                score += 25
            if "vision" in low:
                score += 10
            return (-score, low)

        models.sort(key=sort_key)
        return models, []

    # ---------- кадры и звук ----------

    def _probe_duration(self, video_path: str) -> float:
        try:
            info = analyze_media(video_path, self.ffprobe_path)
            return float(info.duration or 0.0)
        except Exception as e:
            print(f"Не удалось определить длительность {video_path}: {e}")
            return 0.0

    def _extract_frames(self, video_path: str, start: float, duration: float,
                        workdir: str) -> List[Tuple[float, str]]:
        """Вынимает кадры окна. Возвращает список (время в файле, путь)."""
        ffmpeg = get_ffmpeg_path(self.ffmpeg_path)
        pattern = os.path.join(workdir, "frame_%05d.jpg")
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-ss", f"{start:.3f}", "-t", f"{max(0.5, duration):.3f}",
            "-i", video_path,
            "-vf", (f"fps=1/{FRAME_STEP_SEC:g},"
                    f"scale='min({FRAME_MAX_WIDTH},iw)':-2"),
            "-q:v", FRAME_QUALITY, "-y", pattern,
        ]
        subprocess.run(cmd, check=True, capture_output=True, timeout=900)
        frames: List[Tuple[float, str]] = []
        for idx, path in enumerate(sorted(glob.glob(os.path.join(workdir, "frame_*.jpg")))):
            frames.append((start + idx * FRAME_STEP_SEC, path))
        return frames

    def _extract_audio(self, video_path: str, start: float, duration: float,
                       workdir: str) -> str:
        """Вынимает звук окна в mp3 для расшифровки."""
        ffmpeg = get_ffmpeg_path(self.ffmpeg_path)
        out_path = os.path.join(workdir, "window_audio.mp3")
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-ss", f"{start:.3f}", "-t", f"{max(0.5, duration):.3f}",
            "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
            "-b:a", "32k", "-y", out_path,
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=600)
        except Exception as e:
            print(f"Не удалось вынуть звук окна: {e}")
            return ""
        return out_path if os.path.isfile(out_path) and os.path.getsize(out_path) > 0 else ""

    def _stt_model_id(self) -> str:
        """Имя модели распознавания речи у шлюза."""
        if self._stt_model:
            return self._stt_model
        try:
            data = self._get("/models/stt", timeout=60)
            items = data.get("data", data) if isinstance(data, (dict, list)) else []
            for item in items or []:
                if isinstance(item, dict) and (item.get("id") or "").strip():
                    self._stt_model = item["id"].strip()
                    break
        except Exception as e:
            print(f"Список моделей распознавания недоступен: {e}")
        if not self._stt_model:
            self._stt_model = "whisper-1"
        return self._stt_model

    def _transcribe(self, audio_path: str) -> List[Dict[str, Any]]:
        """Расшифровывает звук окна. Возвращает отрезки (начало, конец, текст)."""
        if not audio_path:
            return []
        url = self.base_url + "/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        model_id = self._stt_model_id()

        def send(response_format: str):
            with open(audio_path, "rb") as fh:
                files = {"file": (os.path.basename(audio_path), fh, "audio/mpeg")}
                data = {"model": model_id, "response_format": response_format}
                return requests.post(url, headers=headers, files=files,
                                     data=data, timeout=900)

        try:
            response = send("verbose_json")
            if response.status_code >= 400:
                print(f"Расшифровка с отрезками не удалась: {self._error_text(response)}")
                response = send("json")
            if response.status_code >= 400:
                raise RuntimeError(self._error_text(response))
            data = response.json()
        except Exception as e:
            print(f"Расшифровка речи не удалась: {e}")
            return []

        segments: List[Dict[str, Any]] = []
        raw_segments = data.get("segments") if isinstance(data, dict) else None
        if isinstance(raw_segments, list):
            for seg in raw_segments:
                if not isinstance(seg, dict):
                    continue
                text = (seg.get("text") or "").strip()
                if not text:
                    continue
                try:
                    start = float(seg.get("start", 0.0))
                    end = float(seg.get("end", start))
                except (TypeError, ValueError):
                    continue
                segments.append({"start": start, "end": end, "text": text})
        elif isinstance(data, dict) and (data.get("text") or "").strip():
            segments.append({"start": 0.0, "end": 0.0, "text": data["text"].strip()})
        return segments

    # ---------- разговор с моделью ----------

    def _chat(self, model_name: str, messages: List[Dict[str, Any]],
              max_tokens: int = 65536) -> str:
        if not self.api_key:
            raise ValueError("API-ключ не задан!")
        if not self.base_url:
            raise ValueError("Адрес сервера API не задан. Для AnyModel это "
                             "https://anymodel.org/v1")
        payload: Dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        try:
            data = self._post("/chat/completions",
                              dict(payload, response_format={"type": "json_object"}))
        except RuntimeError as e:
            # Не всякий шлюз знает response_format: тогда повторяем без него.
            text = str(e).lower()
            if ("response_format" in text or "json_object" in text
                    or "ошибку 400" in text or "ошибку 422" in text):
                data = self._post("/chat/completions", payload)
            else:
                raise
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Сервер вернул пустой ответ без вариантов.")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content
                              if isinstance(part, dict))
        return (content or "").strip()

    @staticmethod
    def _parse_json(raw: str) -> Dict[str, Any]:
        text = (raw or "").strip()
        if text.startswith("```json"):
            text = text[7:]
        if text.startswith("```"):
            text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
        try:
            data = json.loads(text)
        except Exception:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("Модель вернула не JSON. Начало ответа: "
                                 + (text[:200] or "пусто"))
            data = json.loads(text[start:end + 1])
        if not isinstance(data, dict):
            raise ValueError("Модель вернула JSON не того вида.")
        return data

    # ---------- подсказка модели ----------

    def _window_prompt(self, context_lines: List[str], win_index: int,
                       win_total: int, win_dur: float, user_prompt: str,
                       chars_context: str,
                       transcript: List[Dict[str, Any]]) -> str:
        user_prompt_clean = (user_prompt or "").strip()
        if user_prompt_clean:
            wishes = (
                "ПОЖЕЛАНИЯ И ДОПОЛНИТЕЛЬНЫЕ УКАЗАНИЯ ПОЛЬЗОВАТЕЛЯ "
                "(НАИВЫСШИЙ ПРИОРИТЕТ):\n"
                "ВНИМАНИЕ: ниже особые пожелания пользователя, синопсис, "
                "сценарий или требования к фильму. Они имеют АБСОЛЮТНЫЙ "
                "приоритет над любыми общими правилами:\n"
                f"\"\"\"\n{user_prompt_clean}\n\"\"\""
            )
        else:
            wishes = (
                "ПОЖЕЛАНИЯ ПОЛЬЗОВАТЕЛЯ:\nПользователь не указал особых "
                "пожеланий. Строго следуйте стандартным профессиональным "
                "правилам тифлокомментирования."
            )

        if transcript:
            lines = []
            for seg in transcript:
                start = float(seg.get("start", 0.0))
                end = float(seg.get("end", start))
                text = (seg.get("text") or "").strip()
                if text:
                    lines.append(f"[{_fmt_time(start)} - {_fmt_time(end)}] {text}")
            transcript_text = "\n".join(lines) if lines else "Речь не распознана."
        else:
            transcript_text = "Расшифровка речи недоступна. Судя по кадрам и паузам, оставьте комментариям достаточно времени."

        context_text = "\n".join(context_lines)

        return f"""КОНТЕКСТ ОКНА:
{context_text}
- Это окно {win_index} из {win_total} внутри текущей части.
- Длительность окна: {win_dur:.1f} секунд.
- Все таймкоды в ответе указывайте ОТ НАЧАЛА ЭТОГО ОКНА (00:00:00.000), а не от начала фильма.

{user_prompt_clean and wishes or wishes}

СПИСОК УЖЕ ИЗВЕСТНЫХ ПЕРСОНАЖЕЙ:
{chars_context}

ЧТО ТЫ ПОЛУЧАЕШЬ:
- Кадры видео по порядку, один кадр каждые {FRAME_STEP_SEC:g} секунды. У каждого кадра подпись с его временем от начала окна. Первый кадр — начало окна.
- Расшифровку речи с таймкодами от начала окна (если она есть).

ЗАДАЧА:
1. Восстанови по кадрам, что происходит в окне, и создай хронологические тифлокомментарии.
2. Дополни карточки персонажей новыми героями или уточни существующие. В frame_timestamp укажи время кадра, где лицо видно лучше всего.
3. Комментарии должны попадать в промежутки между репликами из расшифровки. Если расшифровки нет, опирайся на смену кадров и оставляй паузы.
4. Если звучит иностранная речь без русского перевода — переведи её (тип translated_speech).
5. Если в кадрах титры, субтитры или надписи — озвучь их и переведи на русский.
6. Не выдумывай того, чего не видно на кадрах: между кадрами движение может быть пропущено.

РАСШИФРОВКА РЕЧИ ОКНА:
{transcript_text}

Верни ответ строго в формате JSON без разметки:
{{
  "diagnostics": {{
    "video_status": "ok",
    "audio_status": "ok",
    "language_detected": "ru",
    "commentary_allowed": true,
    "warning_message": ""
  }},
  "characters": [
    {{
      "id": "char_...",
      "name": "Имя или описание роли",
      "role": "Роль",
      "description": "Визуальное описание внешности и одежды",
      "frame_timestamp": "00:00:12.500"
    }}
  ],
  "commentaries": [
    {{
      "id": "comm_...",
      "start_time": "00:00:05.200",
      "end_time": "00:00:09.800",
      "type": "commentary",
      "text": "Текст тифлокомментария на чистом русском языке",
      "visual_description": "Краткое техническое описание визуального действия"
    }}
  ]
}}"""

    # ---------- анализ окна ----------

    def _analyze_window(self, video_path: str, win_start: float, win_end: float,
                        model_name: str, context_lines: List[str],
                        win_index: int, win_total: int, user_prompt: str,
                        existing_characters: List[Dict[str, Any]],
                        progress_callback: Optional[Callable[[str], None]]) -> Dict[str, Any]:
        win_dur = max(0.5, win_end - win_start)
        workdir = tempfile.mkdtemp(prefix="tiflo_win_")
        try:
            if progress_callback:
                progress_callback(
                    f"Окно {win_index} из {win_total}: вынимаю кадры...")
            frames = self._extract_frames(video_path, win_start, win_dur, workdir)

            if progress_callback:
                progress_callback(
                    f"Окно {win_index} из {win_total}: расшифровываю речь...")
            audio_path = self._extract_audio(video_path, win_start, win_dur, workdir)
            transcript = self._transcribe(audio_path) if audio_path else []

            chars_summary = []
            for c in existing_characters:
                chars_summary.append(
                    f"- {c.get('name', 'Неизвестный')} "
                    f"({c.get('role', '')}): {c.get('description', '')}")
            chars_context = ("\n".join(chars_summary) if chars_summary
                             else "Персонажи пока не зафиксированы.")

            prompt = self._window_prompt(
                context_lines=context_lines, win_index=win_index,
                win_total=win_total, win_dur=win_dur,
                user_prompt=user_prompt, chars_context=chars_context,
                transcript=transcript)

            parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
            for num, (ts, path) in enumerate(frames, start=1):
                rel = max(0.0, ts - win_start)
                parts.append({"type": "text",
                              "text": f"Кадр {num}, время {_fmt_time(rel)}"})
                with open(path, "rb") as fh:
                    encoded = base64.b64encode(fh.read()).decode("ascii")
                parts.append({"type": "image_url",
                              "image_url": {"url": "data:image/jpeg;base64," + encoded}})

            messages = [
                {"role": "system", "content": SYSTEM_INSTRUCTION_TIFLO},
                {"role": "user", "content": parts},
            ]

            if progress_callback:
                progress_callback(
                    f"Окно {win_index} из {win_total}: запрос в модель {model_name}...")

            raw = self._chat(model_name, messages)
            data = self._parse_json(raw)

            diagnostics = data.get("diagnostics")
            if not isinstance(diagnostics, dict):
                data["diagnostics"] = {
                    "video_status": "ok" if frames else "missing",
                    "audio_status": "ok" if transcript else "missing",
                    "language_detected": "ru",
                    "commentary_allowed": bool(frames),
                    "warning_message": "",
                }
            return data
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _plan_windows(self, duration: float) -> List[Tuple[float, float]]:
        windows: List[Tuple[float, float]] = []
        start = 0.0
        while start < duration - 0.3:
            end = min(duration, start + WINDOW_SEC)
            windows.append((start, end))
            start = end
        return windows or [(0.0, max(0.5, duration))]

    # ---------- публичные методы, как у Gemini ----------

    def generate_commentary_for_chunk(
        self,
        chunk_file_path: str,
        chunk_index: int,
        total_chunks: int,
        start_abs_sec: float,
        end_abs_sec: float,
        existing_characters: List[Dict[str, Any]],
        previous_commentaries: Optional[List[Dict[str, Any]]] = None,
        user_prompt: str = "",
        model_name: str = "",
        progress_callback: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """Разбирает часть видео по окнам и возвращает ответ как у Gemini.

        Таймкоды в результате считаются от начала файла части — их
        обрабатывает вызывающий код точно так же, как ответ Gemini.
        """
        if not self.api_key:
            raise ValueError("API-ключ не задан!")
        if not os.path.isfile(chunk_file_path):
            raise RuntimeError("Файл части видео не найден на диске.")
        if not model_name:
            raise ValueError("Не выбрана модель для комментирования. "
                             "Настройки → «Загрузить список моделей».")

        duration = self._probe_duration(chunk_file_path)
        if duration <= 0:
            duration = max(0.5, float(end_abs_sec) - float(start_abs_sec))
        windows = self._plan_windows(duration)

        start_m, start_s = divmod(int(start_abs_sec), 60)
        start_h, start_m = divmod(start_m, 60)
        end_m, end_s = divmod(int(end_abs_sec), 60)
        end_h, end_m = divmod(end_m, 60)
        context_lines = [
            f"- Часть фильма: {chunk_index} из {total_chunks}.",
            f"- Интервал части в фильме: от {start_h:02d}:{start_m:02d}:{start_s:02d} "
            f"до {end_h:02d}:{end_m:02d}:{end_s:02d}.",
            f"- Часть разбирается окнами по {int(WINDOW_SEC)} секунд.",
        ]

        known_chars = [dict(c) for c in existing_characters]
        characters: List[Dict[str, Any]] = []
        commentaries: List[Dict[str, Any]] = []
        diagnostics: Optional[Dict[str, Any]] = None

        for win_index, (win_start, win_end) in enumerate(windows, start=1):
            if progress_callback:
                progress_callback(
                    f"Часть {chunk_index}: окно {win_index} из {len(windows)}"
                    f" ({_fmt_time(win_start)}–{_fmt_time(win_end)}).")
            data = self._analyze_window(
                video_path=chunk_file_path, win_start=win_start,
                win_end=win_end, model_name=model_name,
                context_lines=context_lines, win_index=win_index,
                win_total=len(windows), user_prompt=user_prompt,
                existing_characters=known_chars,
                progress_callback=progress_callback)

            if diagnostics is None:
                diagnostics = data.get("diagnostics") or {}
            elif isinstance(data.get("diagnostics"), dict):
                for key in ("video_status", "audio_status"):
                    if diagnostics.get(key) == "ok" and data["diagnostics"].get(key) != "ok":
                        diagnostics[key] = data["diagnostics"][key]

            window_len = max(0.1, win_end - win_start)
            new_chars = data.get("characters") or []
            if isinstance(new_chars, list):
                for char_item in new_chars:
                    if not isinstance(char_item, dict):
                        continue
                    name = (char_item.get("name") or "").strip()
                    if not name:
                        continue
                    if not any((c.get("name") or "").strip().lower() == name.lower()
                               for c in known_chars):
                        char_item["frame_timestamp_sec"] = min(
                            window_len,
                            parse_time_to_seconds(
                                char_item.get("frame_timestamp", 0.0),
                                max_duration=window_len)) + win_start
                        known_chars.append(char_item)
                        characters.append(char_item)

            window_comms = data.get("commentaries") or []
            if isinstance(window_comms, list):
                for num, comm in enumerate(window_comms, start=1):
                    if not isinstance(comm, dict):
                        continue
                    rel_start = min(window_len, parse_time_to_seconds(
                        comm.get("start_time", comm.get("start_time_sec", 0.0)),
                        max_duration=window_len))
                    rel_end = min(window_len, parse_time_to_seconds(
                        comm.get("end_time", comm.get("end_time_sec", 0.0)),
                        max_duration=window_len))
                    if rel_end <= rel_start:
                        rel_end = min(window_len, rel_start + 2.0)
                    comm["start_time"] = _fmt_time(win_start + rel_start)
                    comm["end_time"] = _fmt_time(win_start + rel_end)
                    comm["id"] = f"comm_{chunk_index}_{win_index}_{num}"
                    commentaries.append(comm)

        if diagnostics is None:
            diagnostics = {}
        if not commentaries and not characters:
            diagnostics.setdefault("warning_message", "")
            if not diagnostics.get("warning_message"):
                diagnostics["warning_message"] = "Модель не вернула ни комментариев, ни персонажей."

        return {
            "diagnostics": diagnostics,
            "characters": characters,
            "commentaries": commentaries,
        }

    def generate_commentary_for_fragment(
        self,
        fragment_file_path: str,
        start_abs_sec: float,
        end_abs_sec: float,
        existing_characters: List[Dict[str, Any]],
        fragment_prompt: str = "",
        model_name: str = "",
        progress_callback: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """Разбирает выделенный фрагмент тем же способом, что и часть видео."""
        if not self.api_key:
            raise ValueError("API-ключ не задан!")
        if not os.path.isfile(fragment_file_path):
            raise RuntimeError("Файл фрагмента не найден на диске.")
        if not model_name:
            raise ValueError("Не выбрана модель для комментирования.")

        duration = self._probe_duration(fragment_file_path)
        if duration <= 0:
            duration = max(0.5, float(end_abs_sec) - float(start_abs_sec))
        windows = self._plan_windows(duration)

        frag_dur_sec = max(0.1, float(end_abs_sec) - float(start_abs_sec))
        context_lines = [
            "- Это выделенный фрагмент фильма, а не вся часть.",
            f"- Длительность фрагмента в фильме: {frag_dur_sec:.1f} секунд.",
            f"- Фрагмент разбирается окнами по {int(WINDOW_SEC)} секунд.",
        ]

        known_chars = [dict(c) for c in existing_characters]
        characters: List[Dict[str, Any]] = []
        commentaries: List[Dict[str, Any]] = []
        diagnostics: Optional[Dict[str, Any]] = None

        for win_index, (win_start, win_end) in enumerate(windows, start=1):
            if progress_callback:
                progress_callback(
                    f"Фрагмент: окно {win_index} из {len(windows)}.")
            data = self._analyze_window(
                video_path=fragment_file_path, win_start=win_start,
                win_end=win_end, model_name=model_name,
                context_lines=context_lines, win_index=win_index,
                win_total=len(windows), user_prompt=fragment_prompt,
                existing_characters=known_chars,
                progress_callback=progress_callback)

            if diagnostics is None:
                diagnostics = data.get("diagnostics") or {}
            window_len = max(0.1, win_end - win_start)

            for char_item in (data.get("characters") or []):
                if not isinstance(char_item, dict):
                    continue
                name = (char_item.get("name") or "").strip()
                if not name:
                    continue
                if not any((c.get("name") or "").strip().lower() == name.lower()
                           for c in known_chars):
                    char_item["frame_timestamp_sec"] = min(
                        window_len,
                        parse_time_to_seconds(
                            char_item.get("frame_timestamp", 0.0),
                            max_duration=window_len)) + win_start
                    known_chars.append(char_item)
                    characters.append(char_item)

            for num, comm in enumerate((data.get("commentaries") or []), start=1):
                if not isinstance(comm, dict):
                    continue
                rel_start = min(window_len, parse_time_to_seconds(
                    comm.get("start_time", comm.get("start_time_sec", 0.0)),
                    max_duration=window_len))
                rel_end = min(window_len, parse_time_to_seconds(
                    comm.get("end_time", comm.get("end_time_sec", 0.0)),
                    max_duration=window_len))
                if rel_end <= rel_start:
                    rel_end = min(window_len, rel_start + 2.0)
                comm["start_time"] = _fmt_time(win_start + rel_start)
                comm["end_time"] = _fmt_time(win_start + rel_end)
                comm["id"] = f"comm_frag_{win_index}_{num}"
                commentaries.append(comm)

        return {
            "diagnostics": diagnostics or {},
            "characters": characters,
            "commentaries": commentaries,
        }

    def synthesize_speech(self, text: str, output_wav_path: str,
                          voice_name: str = "", model_name: str = "") -> bool:
        """Озвучка Gemini через OpenAI-шлюз не поддерживается."""
        self.last_error = ("Озвучка Gemini TTS недоступна через OpenAI-совместимый "
                           "шлюз. Выберите SAPI5 в окне озвучки.")
        return False
