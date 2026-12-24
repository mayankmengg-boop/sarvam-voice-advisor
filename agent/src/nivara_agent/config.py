import os
from dataclasses import dataclass
from pathlib import Path

_REPO_PROMPT = Path(__file__).resolve().parents[3] / "ai" / "prompts" / "sales_agent.md"


@dataclass(frozen=True)
class AgentConfig:
    backend_url: str
    internal_token: str
    agent_name: str
    prompt_path: Path
    flush_interval_seconds: float
    # Sarvam voice pipeline: speech-to-text -> LLM -> text-to-speech (docs/architecture.md)
    language: str  # BCP-47, shared by STT and TTS so Aria hears and speaks the same language
    stt_model: str
    llm_model: str
    llm_temperature: float
    tts_model: str
    tts_speaker: str
    tts_pace: float

    @property
    def model_label(self) -> str:
        """Recorded on the call session (max 100 chars) so the admin trace shows the whole pipeline."""
        return f"{self.stt_model} + {self.llm_model} + {self.tts_model}"[:100]

    @property
    def voice_label(self) -> str:
        return f"{self.tts_speaker} ({self.language})"[:50]

    @classmethod
    def from_env(cls) -> "AgentConfig":
        token = os.environ.get("INTERNAL_API_TOKEN", "")
        if len(token) < 24:
            raise RuntimeError("INTERNAL_API_TOKEN must be set (>= 24 chars)")
        if not os.environ.get("SARVAM_API_KEY"):
            raise RuntimeError("SARVAM_API_KEY must be set")
        return cls(
            backend_url=os.environ.get("BACKEND_INTERNAL_URL", "http://backend:8000").rstrip("/"),
            internal_token=token,
            agent_name=os.environ.get("AGENT_NAME", "nivara-sales"),
            prompt_path=Path(os.environ.get("PROMPT_PATH", str(_REPO_PROMPT))),
            flush_interval_seconds=float(os.environ.get("EVENT_FLUSH_SECONDS", "2")),
            language=os.environ.get("SARVAM_LANGUAGE") or "en-IN",
            stt_model=os.environ.get("SARVAM_STT_MODEL") or "saaras:v3-realtime",
            llm_model=os.environ.get("SARVAM_LLM_MODEL") or "sarvam-105b",
            llm_temperature=float(os.environ.get("SARVAM_LLM_TEMPERATURE") or "0.3"),
            tts_model=os.environ.get("SARVAM_TTS_MODEL") or "bulbul:v3",
            tts_speaker=os.environ.get("SARVAM_TTS_SPEAKER") or "priya",
            tts_pace=float(os.environ.get("SARVAM_TTS_PACE") or "1.0"),
        )
