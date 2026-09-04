from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


_HERE = Path(__file__).resolve()
_PROJECT_ROOT = _HERE.parents[1]
# override=True so .env wins over stale OS-level vars. Safe for Docker: .env is
# in .dockerignore, so no such file exists in the image and real env vars apply.
#
# GOTCHA: locally this means `REDIS_URL= python ...` does NOT override a REDIS_URL
# line in .env - the file wins. Edit .env, or set TMS_IGNORE_DOTENV=1 to skip it
# entirely when you need environment variables to take precedence.
if os.getenv("TMS_IGNORE_DOTENV", "").strip().lower() not in {"1", "true", "yes"}:
    # utf-8-sig, not utf-8: Notepad and PowerShell 5.1 write a BOM, and dotenv
    # would then parse the first line's name as "﻿OPENAI_API_KEY". The
    # variable silently goes missing and a stale one from the machine
    # environment takes over - which is how a freshly pasted, funded key kept
    # failing with the previous key's billing error.
    load_dotenv(_PROJECT_ROOT / ".env", override=True, encoding="utf-8-sig")


# The only role that bypasses per-user scoping (compared lowercased).
# Kept in step with scope.UNRESTRICTED_ROLES. "admin" was removed: no row in
# `users` carries it, so it could only ever arrive from an untrusted caller
# string or a fail-open default.
ADMIN_ROLES = {"super_admin"}


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    openai_model: str
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    # Alert / monitoring thresholds (override via .env)
    tms_water_low: float
    tms_water_rapid_drop: float
    tms_nh3_max: float
    tms_h2s_max: float
    tms_co2_max: float
    tms_ch4_max: float
    tms_high_footfall: float
    tms_sensor_offline_minutes: int
    tms_export_dir: str
    tms_latest_status_max: int
    tms_gases_max_devices: int
    tms_query_cache_ttl_sec: int
    tms_db_pool_size: int
    # Short retry budget for transient connect failures (server momentarily
    # out of connection slots). Permanent errors are never retried.
    tms_db_connect_retries: int
    tms_db_read_timeout: int
    tms_db_connect_timeout: int
    tms_report_max_toilets: int
    tms_series_max_points: int
    redis_url: str
    # TMS_USE_LLM_ROUTER / _SYNTHESIS / _RETRIEVAL and TMS_EXCEL_SUMMARY_ONLY were
    # removed here: they were parsed, logged at startup as though they were live,
    # and read by nothing. They were vestiges of the retired deterministic engine
    # (see graph.py's "no pre-router" note), so a startup line reporting them
    # actively misled anyone triaging behaviour.
    tms_water_history_points: int
    tms_max_devices_water_history: int
    # Agentic runtime controls
    tms_agent_max_steps: int
    tms_sql_row_cap: int
    tms_tool_output_max_chars: int
    # When True, /tmschat requires company_id matching the user's DB company
    enable_company_chat_auth: bool
    # Grounding / anti-hallucination verification
    tms_grounding_mode: str  # off | deterministic | verify
    tms_verifier_model: str
    tms_verifier_evidence_chars: int
    # When False, the LLM verifier runs only if the deterministic pass found a
    # number it could not trace to tool output. Roughly halves tokens/minute.
    tms_grounding_always_verify: bool
    # Expose AST-guarded dynamic SQL to non-admin roles too
    tms_dynamic_sql_for_all: bool
    # Tables kept out of the schema shown to the model, on top of the ones the SQL
    # guard blocks outright. Noise or audit-only tables, not secrets.
    tms_schema_exclude_tables: tuple[str, ...]
    # OpenAI transport policy. Both were previously library defaults (600s read
    # timeout, 2 retries), which let one hung call park a worker for ten minutes.
    # Token budget for replayed conversation history (was a hard 4-turn cap).
    tms_history_token_budget: int
    # Seconds an identical question from the same scope may be answered
    # from cache. 0 disables. Follow-ups are never cached.
    tms_answer_cache_ttl_sec: int
    tms_openai_timeout_sec: float
    tms_openai_max_retries: int


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def validate_settings(settings: "Settings") -> list[str]:
    """Return a list of human-readable issues; empty list means OK."""
    issues: list[str] = []
    if not settings.db_user:
        issues.append("DB_USER is empty")
    if not settings.db_name:
        issues.append("DB_NAME is empty")
    if not (1 <= settings.db_port <= 65535):
        issues.append(f"DB_PORT out of range: {settings.db_port}")
    # The agentic chatbot requires an OpenAI key (no offline template fallback).
    if not settings.openai_api_key:
        issues.append("OPENAI_API_KEY missing — the agentic chatbot cannot run without it")
    if settings.tms_water_low < 0 or settings.tms_water_low > 100:
        issues.append(f"TMS_WATER_LOW should be 0-100, got {settings.tms_water_low}")
    return issues


def ensure_valid_settings() -> "Settings":
    """Call once at startup. Logs effective config and raises on hard errors."""
    from logging_setup import get_logger  # local import to avoid cycle at import time

    log = get_logger("config")
    settings = get_settings()
    issues = validate_settings(settings)
    log.info(
        "config loaded host=%s port=%s db=%s user=%s model=%s grounding=%s",
        settings.db_host, settings.db_port, settings.db_name, settings.db_user,
        settings.openai_model, settings.tms_grounding_mode,
    )
    hard = [i for i in issues if "empty" in i or "out of range" in i]
    warn = [i for i in issues if i not in hard]
    for w in warn:
        log.warning("config warning: %s", w)
    if hard:
        raise ConfigError("Invalid configuration: " + "; ".join(hard))
    return settings


def get_settings() -> Settings:
    return Settings(
        openai_api_key=os.getenv("OPENAI_API_KEY", ""),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        db_host=os.getenv("DB_HOST", "127.0.0.1"),
        db_port=int(os.getenv("DB_PORT", "3306")),
        db_name=os.getenv("DB_NAME", "senso_tms"),
        db_user=os.getenv("DB_USER", ""),
        db_password=os.getenv("DB_PASSWORD", ""),
        tms_water_low=float(os.getenv("TMS_WATER_LOW", "30")),
        tms_water_rapid_drop=float(os.getenv("TMS_WATER_RAPID_DROP", "8")),
        tms_nh3_max=float(os.getenv("TMS_NH3_MAX", "60")),
        tms_h2s_max=float(os.getenv("TMS_H2S_MAX", "5")),
        tms_co2_max=float(os.getenv("TMS_CO2_MAX", "2000")),
        tms_ch4_max=float(os.getenv("TMS_CH4_MAX", "100")),
        tms_high_footfall=float(os.getenv("TMS_HIGH_FOOTFALL", "15")),
        tms_sensor_offline_minutes=max(
            1, min(int(os.getenv("TMS_SENSOR_OFFLINE_MINUTES", "5")), 10080)
        ),
        tms_export_dir=os.getenv("TMS_EXPORT_DIR", str(_PROJECT_ROOT / "exports")),
        tms_latest_status_max=max(
            1, min(int(os.getenv("TMS_LATEST_STATUS_MAX", "500")), 10000)
        ),
        tms_gases_max_devices=max(
            1, min(int(os.getenv("TMS_GASES_MAX_DEVICES", "500")), 10000)
        ),
        tms_query_cache_ttl_sec=max(
            0, min(int(os.getenv("TMS_QUERY_CACHE_TTL_SEC", "30")), 3600)
        ),
        tms_db_pool_size=max(1, min(int(os.getenv("TMS_DB_POOL_SIZE", "5")), 50)),
        tms_db_connect_retries=max(
            1, min(int(os.getenv("TMS_DB_CONNECT_RETRIES", "3")), 10)
        ),
        tms_db_read_timeout=max(5, min(int(os.getenv("TMS_DB_READ_TIMEOUT", "30")), 300)),
        tms_db_connect_timeout=max(3, min(int(os.getenv("TMS_DB_CONNECT_TIMEOUT", "10")), 60)),
        tms_report_max_toilets=max(
            1, min(int(os.getenv("TMS_REPORT_MAX_TOILETS", "50")), 500)
        ),
        tms_series_max_points=max(
            5, min(int(os.getenv("TMS_SERIES_MAX_POINTS", "30")), 200)
        ),
        redis_url=os.getenv("REDIS_URL", "").strip(),
        tms_water_history_points=int(os.getenv("TMS_WATER_HISTORY_POINTS", "15")),
        tms_max_devices_water_history=int(os.getenv("TMS_MAX_DEVICES_WATER_HISTORY", "25")),
        tms_agent_max_steps=max(2, min(int(os.getenv("TMS_AGENT_MAX_STEPS", "6")), 12)),
        tms_sql_row_cap=max(1, min(int(os.getenv("TMS_SQL_ROW_CAP", "100")), 5000)),
        # 6000 could not hold a nine-sensor fleet status (6426 chars), so the
        # smallest realistic "show me everything" answer was already being
        # trimmed. 20000 is ~5k tokens - affordable next to the ~6.7k of fixed
        # prompt overhead - and covers roughly 32 sensors in full.
        tms_tool_output_max_chars=max(
            2000, min(int(os.getenv("TMS_TOOL_OUTPUT_MAX_CHARS", "20000")), 50000)
        ),
        enable_company_chat_auth=os.getenv("ENABLE_COMPANY_CHAT_AUTH", "false")
        .strip()
        .lower()
        in {"1", "true", "yes"},
        tms_grounding_mode=os.getenv("TMS_GROUNDING_MODE", "verify").strip().lower(),
        tms_verifier_model=os.getenv("TMS_VERIFIER_MODEL", "gpt-4o-mini").strip(),
        tms_verifier_evidence_chars=max(
            1000, min(int(os.getenv("TMS_VERIFIER_EVIDENCE_CHARS", "6000")), 120000)
        ),
        tms_dynamic_sql_for_all=os.getenv("TMS_DYNAMIC_SQL_FOR_ALL", "1")
        .strip()
        .lower()
        in {"1", "true", "yes"},
        tms_grounding_always_verify=os.getenv("TMS_GROUNDING_ALWAYS_VERIFY", "0")
        .strip()
        .lower()
        in {"1", "true", "yes"},
        tms_answer_cache_ttl_sec=max(
            0, min(int(os.getenv("TMS_ANSWER_CACHE_TTL_SEC", "120")), 3600)
        ),
        tms_history_token_budget=max(
            200, min(int(os.getenv("TMS_HISTORY_TOKEN_BUDGET", "2000")), 50000)
        ),
        tms_openai_timeout_sec=max(
            5.0, min(float(os.getenv("TMS_OPENAI_TIMEOUT_SEC", "60")), 600.0)
        ),
        tms_openai_max_retries=max(
            0, min(int(os.getenv("TMS_OPENAI_MAX_RETRIES", "5")), 12)
        ),
        tms_schema_exclude_tables=tuple(
            t.strip().lower()
            for t in os.getenv(
                "TMS_SCHEMA_EXCLUDE_TABLES", "cleaner_log_rejected"
            ).split(",")
            if t.strip()
        ),
    )
