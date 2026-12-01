# -*- coding: utf-8 -*-
"""Выбор клиента по формату API, указанному в настройках.

Формат Gemini — официальный Google и совместимые шлюзы, видео отправляется
файлом. Формат OpenAI — шлюзы AnyModel, OpenRouter и подобные: видео
разбирается по кадрам и расшифровке речи.
"""

from core.gemini_client import GeminiClient
from core.openai_client import OpenAICompatibleClient


def create_ai_client(config):
    """Возвращает клиент, у которого одинаковый набор методов для обоих форматов."""
    fmt = (getattr(config, "api_format", "gemini") or "gemini").strip().lower()
    if fmt == "openai":
        return OpenAICompatibleClient(
            config.api_key,
            config.api_base_url,
            ffmpeg_path=getattr(config, "ffmpeg_path", ""),
            ffprobe_path=getattr(config, "ffprobe_path", ""),
        )
    return GeminiClient(config.api_key, config.api_base_url)
