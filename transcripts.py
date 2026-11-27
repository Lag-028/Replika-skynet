"""Нормализация расшифровки и локальное распознавание аудио."""

from functools import lru_cache
import json
import math
import re
import subprocess
from threading import Lock

MAX_DURATION = 30 * 60
MAX_UPLOAD_BYTES = 70 * 1024 * 1024
MAX_TRANSCRIPT_SIZE = 200_000
ASR_LOCK = Lock()

ROLE_LABELS = {
    "оператор": "operator", "клиент": "client", "неизвестно": "unknown",
    "operator": "operator", "client": "client", "unknown": "unknown",
}
TRANSCRIPT_LINE = re.compile(
    r"^(?:\[(\d{1,3}):(\d{2})(?:[.,](\d{1,3}))?\]\s*)?"
    r"(оператор|клиент|неизвестно|operator|client|unknown)\s*:\s*(.+)$", re.I
)


class TranscriptError(ValueError):
    pass


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if math.isfinite(value) and 0 <= value <= MAX_DURATION + 1:
        return round(float(value), 3)
    return None


def normalize(raw):
    if not isinstance(raw, list) or not raw or len(raw) > 2000:
        raise TranscriptError("Нужен список из 1–2000 реплик.")
    replies = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            raise TranscriptError("У каждой реплики должно быть поле text.")
        if not isinstance(item.get("role"), str) or item["role"].lower() not in ROLE_LABELS:
            raise TranscriptError("Укажите роль operator, client или unknown у каждой реплики.")
        text = item["text"].strip()
        if not text or len(text) > 8000:
            raise TranscriptError("В реплике должно быть от 1 до 8000 символов.")
        start, end = number(item.get("start")), number(item.get("end"))
        if any(item.get(key) is not None and value is None for key, value in (("start", start), ("end", end))):
            raise TranscriptError("Таймкоды должны быть числами в секундах от начала записи.")
        if end is not None and (start is None or end < start):
            raise TranscriptError("Время окончания реплики должно быть после начала.")
        words = item.get("words", [])
        if not isinstance(words, list) or len(words) > 2000:
            raise TranscriptError("Некорректный список слов.")
        clean_words = []
        for word in words:
            if not isinstance(word, dict) or not isinstance(word.get("text"), str):
                raise TranscriptError("У каждого слова должно быть поле text.")
            left, right = number(word.get("start")), number(word.get("end"))
            token = word["text"].strip()
            if left is None or right is None or right <= left or not token or len(token) > 100:
                raise TranscriptError("Укажите слово и его непустой временной интервал.")
            if clean_words and left < clean_words[-1]["start"]:
                raise TranscriptError("Таймкоды слов должны идти по порядку.")
            clean_words.append({"text": token, "start": left, "end": right})
        if clean_words:
            start = clean_words[0]["start"] if start is None else start
            end = max(word["end"] for word in clean_words) if end is None else end
            if any(word["start"] < start or word["end"] > end for word in clean_words):
                raise TranscriptError("Таймкоды слов должны находиться внутри реплики.")
            if "".join(text.split()) != "".join(word["text"] for word in clean_words):
                raise TranscriptError("Текст реплики должен совпадать со списком слов.")
        replies.append({
            "id": len(replies) + 1,
            "role": ROLE_LABELS[item["role"].lower()],
            "start": start, "end": end, "text": text, "words": clean_words,
        })
    return replies


def parse(raw):
    if len(raw) > MAX_TRANSCRIPT_SIZE:
        raise TranscriptError("Расшифровка превышает 200 000 символов.")
    if raw.lstrip().startswith(("[", "{")) and not TRANSCRIPT_LINE.match(raw.lstrip().splitlines()[0]):
        try:
            value = json.loads(raw)
        except ValueError:
            raise TranscriptError("Некорректный JSON расшифровки.") from None
        return normalize(value.get("replies") if isinstance(value, dict) else value)
    rows = []
    for line_no, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        match = TRANSCRIPT_LINE.fullmatch(line.strip())
        if not match:
            raise TranscriptError(f"Строка {line_no}. Начните реплику с «Оператор:» или «Клиент:».")
        minutes, seconds, fraction, role, text = match.groups()
        start = None
        if minutes is not None:
            start = int(minutes) * 60 + int(seconds) + float(f"0.{fraction or '0'}")
            if int(seconds) >= 60 or start > MAX_DURATION:
                raise TranscriptError(f"Строка {line_no}. Некорректный таймкод.")
        rows.append({"role": role, "start": start, "text": text})
    return normalize(rows)


def probe_audio(path):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name,channels:format=duration", "-of", "json", str(path)],
            capture_output=True, check=True, timeout=20,
        )
    except FileNotFoundError:
        raise TranscriptError("Установите FFmpeg, чтобы загрузить MP3.") from None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise TranscriptError("Не удалось прочитать MP3.") from None
    try:
        info = json.loads(result.stdout)
        stream = info["streams"][0]
        duration = float(info["format"]["duration"])
        channels = int(stream["channels"])
        if stream["codec_name"] != "mp3" or not 0 < duration <= MAX_DURATION or channels < 1:
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError):
        raise TranscriptError("Нужен MP3 с записью длиной до 30 минут.") from None
    return duration, channels


@lru_cache(maxsize=2)
def _whisper(model, cache):
    from faster_whisper import WhisperModel
    return WhisperModel(model, device="cpu", compute_type="int8", download_root=cache or None)


def transcribe_audio(path, selected_channel, model, cache):
    _, channels = probe_audio(path)
    separate = channels == 2 and selected_channel in ("left", "right")
    try:
        import numpy as np
        if separate:
            audio_roles = (
                ("operator", "client") if selected_channel == "left" else ("client", "operator")
            )
        else:
            mono_role = selected_channel if selected_channel in ("operator", "client") else "unknown"
            audio_roles = (mono_role,)

        # FFmpeg декодирует MP3; faster-whisper получает PCM без повторного декодирования через PyAV.
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ar", "16000",
             "-ac", str(len(audio_roles)), "-f", "f32le", "-"],
            capture_output=True, check=True, timeout=90,
        )
        signals = np.frombuffer(decoded.stdout, dtype="<f4").reshape(-1, len(audio_roles))
        rows = []
        with ASR_LOCK:
            whisper = _whisper(model, cache)
            for channel, role in enumerate(audio_roles):
                segments, _ = whisper.transcribe(
                    np.ascontiguousarray(signals[:, channel]), language="ru", vad_filter=True,
                    word_timestamps=True, condition_on_previous_text=False,
                )
                for segment in segments:
                    words = []
                    for word in segment.words or ():
                        text = word.word.strip()
                        if text and round(word.end, 3) > round(word.start, 3):
                            words.append({"text": text, "start": word.start, "end": word.end})
                    if words:
                        rows.append({"role": role, "text": " ".join(word["text"] for word in words),
                                     "start": words[0]["start"], "words": words})
                    elif segment.text.strip():
                        rows.append({"role": role, "text": segment.text, "start": segment.start,
                                     "end": segment.end})
    except (ImportError, ModuleNotFoundError):
        raise TranscriptError("Установите зависимости из requirements-asr.txt для распознавания.") from None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise TranscriptError("FFmpeg не смог декодировать аудио.") from None
    if not rows:
        raise TranscriptError("В записи не распознана речь. Проверьте запись или добавьте расшифровку.")
    rows.sort(key=lambda row: row["start"])
    return normalize(rows)
