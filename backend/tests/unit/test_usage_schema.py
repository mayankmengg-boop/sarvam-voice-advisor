import pytest
from pydantic import ValidationError

from app.schemas import SessionStatusUpdate


def test_status_accepts_sarvam_pipeline_usage() -> None:
    usage = {
        "llm_input_tokens": 1200,
        "llm_output_tokens": 300,
        "stt_audio_seconds": 95,
        "tts_characters": 2100,
        "tts_audio_seconds": 140,
        "duration_seconds": 240,
    }
    body = SessionStatusUpdate.model_validate({"status": "ended", "end_reason": "agent_end", "usage": usage})
    assert body.usage is not None and body.usage.model_dump() == usage


def test_status_rejects_realtime_token_fields() -> None:
    with pytest.raises(ValidationError):
        SessionStatusUpdate.model_validate({"status": "ended", "usage": {"input_audio_tokens": 5}})
