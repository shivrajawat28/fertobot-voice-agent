"""Sarvam AI REST client for Indian language STT (Saarika/Saaras) and TTS (Bulbul v3/v2)."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import shutil
import wave
from dataclasses import dataclass

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# Localized quota-exceeded messages (strict native scripts, aligned with guardrail spec)
QUOTA_EXCEEDED_MESSAGES: dict[str, str] = {
    "hi-IN": "आज की मुफ्त सेवा सीमा (1000 अक्षर) पूरी हो गई है। कल फिर बात करें।",
    "mr-IN": "आजची मोफत सेवा मर्यादा (1000 अक्षरे) पूर्ण झाली आहे. उद्या पुन्हा बोला.",
    "pa-IN": "ਅੱਜ ਦੀ ਮੁਫ਼ਤ ਸੇਵਾ ਸੀਮਾ (1000 ਅੱਖਰ) ਪੂਰੀ ਹੋ ਗਈ ਹੈ। ਕੱਲ੍ਹ ਫਿਰ ਗੱਲ ਕਰੋ।",
    "en-IN": "Today's free limit of 1000 characters is complete. Please talk again tomorrow.",
}

_BULBUL_V2_SPEAKERS = {"anushka", "abhilash", "manisha", "vidya", "arya", "karun", "hitesh"}
_DIRECT_SARVAM_MIMES = {
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/opus",
    "audio/webm",
    "audio/flac",
    "audio/aac",
}

# Shared persistent HTTP client for connection pooling (reduces STT/TTS TLS handshake latency)
_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None


def get_shared_sarvam_client() -> httpx.AsyncClient:
    """Return a reusable pooled AsyncClient for Sarvam API calls."""
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
        _SHARED_HTTP_CLIENT = httpx.AsyncClient(
            timeout=25.0,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _SHARED_HTTP_CLIENT


async def close_shared_sarvam_client() -> None:
    """Close shared pooled AsyncClient cleanly on app shutdown."""
    global _SHARED_HTTP_CLIENT
    if _SHARED_HTTP_CLIENT is not None and not _SHARED_HTTP_CLIENT.is_closed:
        await _SHARED_HTTP_CLIENT.aclose()
    _SHARED_HTTP_CLIENT = None


# Common Indian farming homophone & phonetic STT normalizations
_FARMING_PHONETIC_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(सिंहाई|सिनचाई|सींचाई|सिचाई)"), "सिंचाई"),
    (re.compile(r"(खाध|खात)(?=\s|$|[.,!?।])"), "खाद"),
    (re.compile(r"(युरीया|युरिया|यूरीया)"), "यूरिया"),
    (re.compile(r"(डी\s*ए\s*पी|डी\.ए\.पी\.?)"), "डीएपी"),
    (re.compile(r"(किटनाशक|कीट\s*नाशक|कीटनासक)"), "कीटनाशक"),
    (re.compile(r"(चिड़काव|छिटकाव|छिड़काओ|छिडकाव)"), "छिड़काव"),
    (re.compile(r"(पम्प|पंम्प)"), "पंप"),
    (re.compile(r"(?:ज़ोन|जोन|जो़न)\s*(?:ए|a)(?=\s|$|[.,!?।])", re.I), "ज़ोन A"),
    (re.compile(r"(?:ज़ोन|जोन|जो़न)\s*(?:बी|b)(?=\s|$|[.,!?।])", re.I), "ज़ोन B"),
    (re.compile(r"(?:ज़ोन|जोन|जो़न)\s*(?:सी|c)(?=\s|$|[.,!?।])", re.I), "ज़ोन C"),
    (re.compile(r"(?:ज़ोन|जोन|जो़न)\s*(?:डी|d)(?=\s|$|[.,!?।])", re.I), "ज़ोन D"),
    (re.compile(r"(?:प्रोब|प्रोव)\s*(?:ए|a)(?=\s|$|[.,!?।])", re.I), "Probe A"),
    (re.compile(r"(?:प्रोब|प्रोव)\s*(?:बी|b)(?=\s|$|[.,!?।])", re.I), "Probe B"),
    (re.compile(r"(?:प्रोब|प्रोव)\s*(?:सी|c)(?=\s|$|[.,!?।])", re.I), "Probe C"),
    (re.compile(r"(?:प्रोब|प्रोव)\s*(?:डी|d)(?=\s|$|[.,!?।])", re.I), "Probe D"),
]


def normalize_farming_transcript(text: str) -> str:
    """Normalize common STT phonetic variants of Indian farming terminology."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    for pattern, replacement in _FARMING_PHONETIC_FIXES:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _build_silent_wav_base64(duration_ms: int = 250, sample_rate: int = 16000) -> str:
    """Create a minimal valid PCM WAV clip as base64 for zero-cost offline/quota fallback."""
    buf = io.BytesIO()
    num_frames = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * num_frames)
    return base64.b64encode(buf.getvalue()).decode("ascii")


_PRE_CACHED_QUOTA_AUDIO: dict[str, str] = {
    lang: _build_silent_wav_base64() for lang in QUOTA_EXCEEDED_MESSAGES
}


def _strip_mime_params(content_type: str | None) -> str:
    """Strip codec parameters like ';codecs=opus' so Sarvam accepts the MIME type."""
    if not content_type:
        return "audio/wav"
    base = content_type.split(";")[0].strip().lower()
    if base in {"video/webm"}:
        return "audio/webm"
    return base or "audio/wav"


async def _normalize_audio_for_sarvam(
    audio_bytes: bytes, filename: str, content_type: str | None
) -> tuple[str, bytes, str]:
    """Pass clean WAV/OGG/MP3/WebM straight through without ffmpeg; transcode unsupported types only."""
    base_mime = _strip_mime_params(content_type)
    if base_mime in _DIRECT_SARVAM_MIMES:
        ext_map = {
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/wave": ".wav",
            "audio/mpeg": ".mp3",
            "audio/mp3": ".mp3",
            "audio/ogg": ".ogg",
            "audio/opus": ".ogg",
            "audio/webm": ".webm",
            "audio/flac": ".flac",
            "audio/aac": ".aac",
        }
        ext = ext_map.get(base_mime, ".wav")
        clean_name = filename if filename and filename.lower().endswith(ext) else f"audio{ext}"
        return (clean_name, audio_bytes, base_mime)

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                "pipe:0",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(input=audio_bytes), timeout=10.0)
            if proc.returncode == 0 and stdout[:4] == b"RIFF":
                return ("audio.wav", stdout, "audio/wav")
            logger.warning(
                "ffmpeg conversion returned %s: %s",
                proc.returncode,
                stderr.decode(errors="ignore")[:200],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ffmpeg conversion skipped due to error: %s", exc)

    clean_name = filename or "audio.m4a"
    if base_mime == "audio/mp4" and not clean_name.endswith(".m4a"):
        clean_name = "audio.m4a"
    return (clean_name, audio_bytes, base_mime)


@dataclass(slots=True)
class STTResult:
    """Result from Sarvam Speech-to-Text."""

    transcript: str
    language_code: str
    request_id: str | None = None


@dataclass(slots=True)
class TTSResult:
    """Result from Sarvam Text-to-Speech."""

    audio_base64: str
    language_code: str
    audio_format: str = "wav"
    request_id: str | None = None


class SarvamVoiceError(RuntimeError):
    """Raised when Sarvam AI API fails or credentials are missing."""


class SarvamVoiceService:
    """Async REST wrapper for Sarvam AI STT and TTS with persistent connection pooling."""

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._settings = get_settings()
        self._external_client = client

    def _headers(self) -> dict[str, str]:
        api_key = (self._settings.sarvam_api_key or "").strip().strip('"').strip("'")
        if not api_key or api_key.startswith("your_"):
            raise SarvamVoiceError("SARVAM_API_KEY is not configured.")
        return {"api-subscription-key": api_key}

    def _get_client(self) -> httpx.AsyncClient:
        return self._external_client or get_shared_sarvam_client()

    async def speech_to_text(
        self,
        audio_bytes: bytes,
        filename: str = "audio.wav",
        content_type: str = "audio/wav",
        language_code: str = "hi-IN",
        mode: str = "transcribe",
    ) -> STTResult:
        """Transcribe audio using Sarvam saaras:v3 with Indian farming term normalization."""
        url = f"{self._settings.sarvam_base_url.rstrip('/')}/speech-to-text"
        clean_name, clean_bytes, clean_mime = await _normalize_audio_for_sarvam(
            audio_bytes, filename, content_type
        )

        stt_model = self._settings.sarvam_stt_model
        form_data: dict[str, str] = {
            "model": stt_model,
            "language_code": language_code or "hi-IN",
        }
        if stt_model.startswith("saaras"):
            form_data["mode"] = mode
            form_data["with_disfluencies"] = "false"

        files = {"file": (clean_name, clean_bytes, clean_mime)}
        client = self._get_client()

        try:
            resp = await client.post(
                url, headers=self._headers(), data=form_data, files=files, timeout=25.0
            )
        except httpx.HTTPError as exc:
            logger.error("Sarvam STT network error: %s", exc)
            raise SarvamVoiceError(f"Sarvam STT network error: {exc}") from exc

        if resp.status_code >= 400:
            err_body = resp.text[:500]
            logger.error(
                "Sarvam STT error (%s) for mime=%s file=%s: %s",
                resp.status_code,
                clean_mime,
                clean_name,
                err_body,
            )
            raise SarvamVoiceError(f"Sarvam STT failed ({resp.status_code}): {err_body}")

        payload = resp.json()
        transcript = normalize_farming_transcript(payload.get("transcript") or "")
        detected_lang = payload.get("language_code") or (
            language_code if language_code and language_code != "unknown" else "hi-IN"
        )
        return STTResult(
            transcript=transcript,
            language_code=detected_lang,
            request_id=payload.get("request_id"),
        )

    async def text_to_speech(
        self,
        text: str,
        language_code: str = "hi-IN",
        speaker: str | None = None,
        output_audio_codec: str = "wav",
    ) -> TTSResult:
        """Synthesize natural Indian speech (16kHz base64 WAV) using Sarvam bulbul:v3/v2."""
        url = f"{self._settings.sarvam_base_url.rstrip('/')}/text-to-speech"
        tts_model = self._settings.sarvam_tts_model
        supported = {"hi-IN", "mr-IN", "pa-IN", "en-IN"}
        lang = language_code if language_code in supported else "hi-IN"
        chosen_speaker = speaker or self._settings.sarvam_tts_speaker

        if tts_model.startswith("bulbul:v2"):
            v2_speaker = chosen_speaker if chosen_speaker in _BULBUL_V2_SPEAKERS else "anushka"
            body: dict = {
                "inputs": [text[:500]],
                "target_language_code": lang,
                "model": tts_model,
                "speaker": v2_speaker,
                "pace": 1.05,
                "speech_sample_rate": 16000,
                "enable_preprocessing": True,
            }
        else:
            body = {
                "text": text[:2500],
                "language_code": lang,
                "model": tts_model,
                "speaker": chosen_speaker,
                "pace": 1.05,
                "output_audio_codec": output_audio_codec,
                "speech_sample_rate": 16000,
                "enable_preprocessing": True,
            }

        client = self._get_client()
        try:
            resp = await client.post(
                url, headers=self._headers(), json=body, timeout=25.0
            )
        except httpx.HTTPError as exc:
            logger.error("Sarvam TTS network error: %s", exc)
            raise SarvamVoiceError(f"Sarvam TTS network error: {exc}") from exc

        if resp.status_code >= 400:
            err_body = resp.text[:500]
            logger.error("Sarvam TTS error (%s): %s", resp.status_code, err_body)
            raise SarvamVoiceError(f"Sarvam TTS failed ({resp.status_code}): {err_body}")

        payload = resp.json()
        audios = payload.get("audios") or []
        if not audios:
            raise SarvamVoiceError("Sarvam TTS returned empty audios list.")

        return TTSResult(
            audio_base64=audios[0],
            language_code=lang,
            audio_format=output_audio_codec,
            request_id=payload.get("request_id"),
        )

    @staticmethod
    def get_precached_quota_response(language_code: str = "hi-IN") -> tuple[str, str]:
        """Return pre-cached text and base64 WAV audio when daily quota is exhausted."""
        lang = language_code if language_code in QUOTA_EXCEEDED_MESSAGES else "hi-IN"
        return QUOTA_EXCEEDED_MESSAGES[lang], _PRE_CACHED_QUOTA_AUDIO[lang]
