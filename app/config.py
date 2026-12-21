from functools import lru_cache
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://app:app@localhost:5432/insurance"
    # Empty means every protected endpoint returns 503 (fail closed).
    service_token: str = ""
    # Used by the voice worker. Only reaches /agent routes.
    agent_token: str = ""
    # Comma-separated numbers that live calls may ring. Empty means none.
    dial_allowlist: str = ""
    renewal_link_webhook_url: str = ""

    # Phase 3: post-call analysis. "none" means deterministic rules only.
    analysis_llm_provider: str = "none"  # none | openai | sarvam
    analysis_llm_model: str = ""
    analysis_llm_base_url: str = ""  # optional override of the provider's endpoint
    openai_api_key: str = ""
    sarvam_api_key: str = ""
    # fastembed = all-MiniLM-L6-v2 (384 dims). hashing is a deterministic offline stand-in for tests
    # and development only: its vectors carry no meaning. none stores no vectors.
    embedder: str = "fastembed"
    # Below this a call goes to human review instead of triggering an automatic action.
    min_verdict_confidence: float = 0.7

    # Phase 4: the scheduler. dry_run plans and reports but writes nothing and rings nothing.
    scheduler_mode: Literal["dry_run", "live"] = "dry_run"
    agent_name: str = "renewal-agent"  # the LiveKit agent to dispatch; the worker reads the same variable
    max_attempts: int = 3  # per stage and per callback
    retry_backoff_hours: str = "3,24"  # wait after attempt 1, then after attempt 2 and later
    max_calls_per_customer_per_day: int = 1  # reminders only; a callback the customer asked for is exempt
    min_days_after_conversation: int = 3  # after a real conversation, leave the customer alone this long
    max_concurrent_calls: int = 5
    max_dispatch_per_tick: int = 20
    dispatch_timeout_minutes: int = 10  # handed to the worker but never picked up
    stuck_in_progress_minutes: int = 20  # a call that never ended (the worker died)
    callback_grace_hours: int = 24  # a callback later than this is handed to a person, not dialed
    # Comma-separated names. When set, open follow-ups are assigned to whoever has the fewest.
    escalation_assignees: str = ""

    @field_validator("retry_backoff_hours")
    @classmethod
    def _backoff(cls, value: str) -> str:
        hours = [h.strip() for h in value.split(",") if h.strip()]
        if not hours or not all(h.isdigit() and int(h) > 0 for h in hours):
            raise ValueError("RETRY_BACKOFF_HOURS must be positive whole hours like 3,24")
        return ",".join(hours)

    @property
    def backoff_hours(self) -> list[int]:
        return [int(h) for h in self.retry_backoff_hours.split(",")]

    @property
    def assignees(self) -> list[str]:
        return [a.strip() for a in self.escalation_assignees.split(",") if a.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
