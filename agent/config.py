from pydantic_settings import BaseSettings, SettingsConfigDict


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    backend_url: str = "http://localhost:8000"
    agent_token: str = ""
    agency_name: str = "Demo Insurance Agency"
    agent_name: str = "renewal-agent"

    llm_provider: str = "sarvam"  # or "openai"
    llm_model: str = "sarvam-105b-conversations"
    stt_model: str = "saaras:v4"
    tts_model: str = "bulbul:v3"
    tts_speaker: str = "priya"

    sip_outbound_trunk_id: str = ""
    max_call_seconds: int = 300
    silence_seconds: float = 8.0
    hangup_delay_seconds: float = 1.0
