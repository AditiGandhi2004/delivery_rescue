from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    enable_eval_hooks: bool = os.getenv("ENABLE_EVAL_HOOKS", "true").lower() == "true"
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./ndr_rescue.db")

    tms_base_url: str = os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/")
    tms_default_api_key: str = os.getenv("TMS_DEFAULT_API_KEY", "")
    tms_rate_limit_rpm: int = int(os.getenv("TMS_RATE_LIMIT_RPM", "25"))
    tms_request_timeout_sec: float = float(os.getenv("TMS_REQUEST_TIMEOUT_SEC", "10.0"))

    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/").rstrip("/")
    llm_model: str = os.getenv("LLM_MODEL", "gemini-3.5-flash-lite")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_timeout_sec: float = float(os.getenv("LLM_TIMEOUT_SEC", "8.0"))
    llm_cost_inr_per_1k_input: float = float(os.getenv("LLM_COST_INR_PER_1K_INPUT", "0.08"))
    llm_cost_inr_per_1k_output: float = float(os.getenv("LLM_COST_INR_PER_1K_OUTPUT", "0.32"))


SETTINGS = Settings()
