"""Tests for app.config: defaults, env loading, and secret masking."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import SECRET_FIELDS, Settings

ENV_NAMES = [
    "KIMI_BASE_URL",
    "KIMI_MODEL",
    "KIMI_API_KEY",
    "E2B_DOMAIN",
    "E2B_API_KEY",
    "SANDBOX_TOOL",
    "DATABASE_URL",
    "COS_BUCKET",
    "COS_REGION",
    "COS_SECRET_ID",
    "COS_SECRET_KEY",
    "LLM_PROVIDER",
    "AICAD_JOB_TIMEOUT",
    "AI_CAD_THINKING",
]

REQUIRED_ENV_NAMES = [
    "KIMI_BASE_URL",
    "KIMI_MODEL",
    "KIMI_API_KEY",
    "DATABASE_URL",
    "COS_BUCKET",
    "COS_REGION",
    "COS_SECRET_ID",
    "COS_SECRET_KEY",
]

SECRET_VALUES = {
    "KIMI_API_KEY": "sk-kimi-SECRETVALUE111",
    "E2B_API_KEY": "e2b-SECRETVALUE222",
    "DATABASE_URL": "postgresql://user:DBPASSVALUE333@db.internal:5432/aicad",
    "COS_SECRET_ID": "AKID-SECRETVALUE444",
    "COS_SECRET_KEY": "cos-SECRETVALUE555",
}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.fixture
def full_env(clean_env: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    values = {
        "KIMI_BASE_URL": "https://gateway.example/v1",
        "KIMI_MODEL": "kimi-k2",
        "LLM_PROVIDER": "deepseek",
        "E2B_DOMAIN": "ap-guangzhou.tencentags.com",
        "SANDBOX_TOOL": "aicad-freecad",
        "COS_BUCKET": "aicad-1250000000",
        "COS_REGION": "ap-guangzhou",
        "AICAD_JOB_TIMEOUT": "900",
        "AI_CAD_THINKING": "enabled",
        **SECRET_VALUES,
    }
    for name, value in values.items():
        clean_env.setenv(name, value)
    return clean_env


def test_defaults_without_env(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings()

    assert settings.llm_provider == "kimi"
    assert settings.aicad_job_timeout == 600
    assert settings.thinking_enabled is False
    assert settings.llm_base_url == ""
    assert settings.e2b_api_key.get_secret_value() == ""


def test_reads_all_values_from_env(full_env: pytest.MonkeyPatch) -> None:
    settings = Settings()

    assert settings.llm_base_url == "https://gateway.example/v1"
    assert settings.llm_model == "kimi-k2"
    assert settings.llm_provider == "deepseek"
    assert settings.e2b_domain == "ap-guangzhou.tencentags.com"
    assert settings.sandbox_tool == "aicad-freecad"
    assert settings.cos_bucket == "aicad-1250000000"
    assert settings.cos_region == "ap-guangzhou"
    assert settings.aicad_job_timeout == 900
    assert settings.thinking_enabled is True
    assert settings.llm_api_key.get_secret_value() == SECRET_VALUES["KIMI_API_KEY"]
    assert settings.database_url.get_secret_value() == SECRET_VALUES["DATABASE_URL"]


def test_env_names_are_case_insensitive(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("kimi_model", "kimi-k3.1-pro")

    assert Settings().llm_model == "kimi-k3.1-pro"


@pytest.mark.parametrize("raw", ["enabled", "ENABLED", "  Enabled "])
def test_thinking_enabled_accepts_enabled(clean_env: pytest.MonkeyPatch, raw: str) -> None:
    clean_env.setenv("AI_CAD_THINKING", raw)

    assert Settings().thinking_enabled is True


@pytest.mark.parametrize("raw", ["", "disabled", "true", "1"])
def test_thinking_disabled_for_other_values(clean_env: pytest.MonkeyPatch, raw: str) -> None:
    clean_env.setenv("AI_CAD_THINKING", raw)

    assert Settings().thinking_enabled is False


def test_rejects_unknown_provider(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("LLM_PROVIDER", "openai")

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("raw", ["0", "-5", "abc"])
def test_rejects_bad_job_timeout(clean_env: pytest.MonkeyPatch, raw: str) -> None:
    clean_env.setenv("AICAD_JOB_TIMEOUT", raw)

    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_job_timeout_uses_default(clean_env: pytest.MonkeyPatch, raw: str) -> None:
    clean_env.setenv("AICAD_JOB_TIMEOUT", raw)

    assert Settings().aicad_job_timeout == 600


def test_job_timeout_accepts_float(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("AICAD_JOB_TIMEOUT", "1.5")

    assert Settings().aicad_job_timeout == 1.5


def test_missing_required_lists_empty_names(clean_env: pytest.MonkeyPatch) -> None:
    missing = Settings().missing_required()

    assert missing == REQUIRED_ENV_NAMES


def test_missing_required_empty_when_all_set(full_env: pytest.MonkeyPatch) -> None:
    assert Settings().missing_required() == []


def test_secret_fields_are_listed_and_secret_typed() -> None:
    from pydantic import SecretStr

    for name in SECRET_FIELDS:
        assert isinstance(Settings.model_fields[name].default, SecretStr), name


def test_repr_and_str_do_not_leak_secrets(full_env: pytest.MonkeyPatch) -> None:
    settings = Settings()

    for text in (repr(settings), str(settings)):
        for secret in SECRET_VALUES.values():
            assert secret not in text
        assert "DBPASSVALUE333" not in text
        assert "**********" in text


def test_json_dump_masks_secrets(full_env: pytest.MonkeyPatch) -> None:
    dumped = Settings().model_dump_json()

    for secret in SECRET_VALUES.values():
        assert secret not in dumped
    assert "kimi-k2" in dumped


def test_freecad_node_settings_default_empty(clean_env: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    s = Settings()
    assert s.freecad_node_host == ""
    assert s.freecad_node_key_path == ""
    assert s.freecad_node_known_hosts == ""


def test_freecad_node_settings_read_from_env(clean_env: pytest.MonkeyPatch) -> None:
    from app.config import Settings

    clean_env.setenv("FREECAD_NODE_HOST", "freecad-node.test")
    clean_env.setenv("FREECAD_NODE_KEY_PATH", "/etc/harness_cad/freecad_node_key")
    clean_env.setenv("FREECAD_NODE_KNOWN_HOSTS", "/etc/harness_cad/known_hosts")
    s = Settings()
    assert s.freecad_node_host == "freecad-node.test"
    assert s.freecad_node_key_path == "/etc/harness_cad/freecad_node_key"
    assert s.freecad_node_known_hosts == "/etc/harness_cad/known_hosts"


@pytest.mark.parametrize(("raw", "expected"), [(None, False), ("", False), ("  ", False), ("0", False), ("1", True), ("true", True)])
def test_AICAD_PLAN_WITH_IMAGES_默认关闭_空值也按关闭处理(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: bool) -> None:
    """.env.example 里这个变量是空的，复制后不填也要能启动。"""
    if raw is None:
        monkeypatch.delenv("AICAD_PLAN_WITH_IMAGES", raising=False)
    else:
        monkeypatch.setenv("AICAD_PLAN_WITH_IMAGES", raw)
    assert Settings(_env_file=None).plan_with_images is expected
