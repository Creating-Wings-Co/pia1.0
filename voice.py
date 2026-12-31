"""
Pia's ears and voice, through ElevenLabs.

Speech to text: the recording is held in memory, sent to ElevenLabs, and dropped.
It is never written to disk, the database or the logs. The text only reaches Pia
through the normal chat routes, so the risk engine and hotline replies apply to
spoken messages exactly as they do to typed ones.

ElevenLabs keeps what it is sent unless the account has Zero Retention Mode
(Enterprise). So by default each transcript and spoken reply is deleted from the
account straight after use; ElevenLabs says its backups can hold them up to 30 days.
"""
import logging
import re
from typing import Optional

import requests

from config import Config

logger = logging.getLogger(__name__)

API = "https://api.elevenlabs.io/v1"
MAX_AUDIO_BYTES = 5 * 1024 * 1024  # the page records about 0.5 MB for its 2 minute limit
MAX_SPOKEN_CHARS = 2500
TIMEOUT_SECONDS = 45

# Recording types browsers and phones produce -> file extension
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
}


class VoiceError(Exception):
    """An ElevenLabs call failed. Never carries what was said."""


def _headers() -> dict:
    return {"xi-api-key": Config.ELEVENLABS_API_KEY}


def _params() -> dict:
    return {"enable_logging": "false"} if Config.ELEVENLABS_ZERO_RETENTION else {}


def transcribe(audio: bytes, content_type: str) -> tuple:
    """(words spoken, transcript id). The words are "" if nothing was said."""
    try:
        response = requests.post(
            f"{API}/speech-to-text",
            headers=_headers(),
            params=_params(),
            data={"model_id": Config.ELEVENLABS_LISTEN_MODEL, "tag_audio_events": "false"},
            files={"file": (f"message.{AUDIO_TYPES[content_type]}", audio)},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        result = response.json()
        return result["text"].strip(), result.get("transcription_id")
    except (requests.RequestException, KeyError, AttributeError, ValueError) as e:
        raise VoiceError(type(e).__name__) from None


def speak(text: str) -> tuple:
    """(MP3 audio, ElevenLabs request id)."""
    try:
        response = requests.post(
            f"{API}/text-to-speech/{Config.ELEVENLABS_VOICE_ID}",
            headers=_headers(),
            params={**_params(), "output_format": "mp3_44100_64"},
            json={"text": as_speech(text), "model_id": Config.ELEVENLABS_SPEAK_MODEL},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.content, response.headers.get("request-id")
    except requests.RequestException as e:
        raise VoiceError(type(e).__name__) from None


def _delete(path: str) -> None:
    requests.delete(f"{API}/{path}", headers=_headers(), timeout=TIMEOUT_SECONDS).raise_for_status()


def forget_transcript(transcript_id: Optional[str]) -> None:
    """Delete a transcript from the ElevenLabs account."""
    if Config.ELEVENLABS_ZERO_RETENTION:
        return
    try:
        if not transcript_id:
            raise ValueError("no transcript id")
        _delete(f"speech-to-text/transcripts/{transcript_id}")
    except (requests.RequestException, ValueError) as e:
        logger.error("A transcript was left in the ElevenLabs account: %s", type(e).__name__)


def forget_reply(request_id: Optional[str]) -> None:
    """Delete a spoken reply from the ElevenLabs account's history, found by its request id."""
    if Config.ELEVENLABS_ZERO_RETENTION:
        return
    try:
        response = requests.get(
            f"{API}/history", headers=_headers(), params={"page_size": 100}, timeout=TIMEOUT_SECONDS
        )
        response.raise_for_status()
        items = [i["history_item_id"] for i in response.json()["history"] if i.get("request_id") == request_id]
        if not request_id or not items:
            raise LookupError("not in history")
        for item in items:
            _delete(f"history/{item}")
    except (requests.RequestException, LookupError, ValueError) as e:
        logger.error("A spoken reply was left in the ElevenLabs account: %s", type(e).__name__)


def as_speech(markdown: str) -> str:
    """Drop formatting that would be read out, and stop long replies at the end of a sentence."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", markdown)
    text = re.sub(r"\*\*|__|`|^\s*#+\s*|^\s*[-*]\s+", "", text, flags=re.M)
    if len(text) <= MAX_SPOKEN_CHARS:
        return text.strip()
    cut = text[:MAX_SPOKEN_CHARS]
    ends = [m.end() for m in re.finditer(r"[.!?。！？।]", cut)]
    return cut[: ends[-1] if ends else None].strip()
