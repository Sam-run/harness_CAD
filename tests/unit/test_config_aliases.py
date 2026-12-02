"""Kimi settings are read from KIMI_*. The llm_* names belong to the DeepSeek Harness and are not read."""

from __future__ import annotations

import pytest

from app.config import Settings

KIMI_NAMES = ("KIMI_BASE_URL", "KIMI_MODEL", "KIMI_API_KEY")
OTHER_NAMES = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "llm_url", "llm_model", "llm_key")


@pytest.fixture
def clean(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in KIMI_NAMES + OTHER_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_kimi_names_are_read(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("KIMI_BASE_URL", "https://api.moonshot.cn/v1")
    clean.setenv("KIMI_MODEL", "kimi-k3.1-pro")
    clean.setenv("KIMI_API_KEY", "kimi-SECRETVALUE999")

    settings = Settings()

    assert settings.llm_base_url == "https://api.moonshot.cn/v1"
    assert settings.llm_model == "kimi-k3.1-pro"
    assert settings.llm_api_key.get_secret_value() == "kimi-SECRETVALUE999"


def test_other_llm_names_are_ignored(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("llm_url", "https://deepseek.example/v1")
    clean.setenv("llm_model", "deepseek-chat")
    clean.setenv("llm_key", "deepseek-SECRETVALUE888")
    clean.setenv("LLM_BASE_URL", "https://gateway.example/v1")
    clean.setenv("LLM_API_KEY", "gateway-SECRETVALUE777")

    settings = Settings()

    assert settings.llm_base_url == ""
    assert settings.llm_model == ""
    assert settings.llm_api_key.get_secret_value() == ""


def test_kimi_key_is_masked(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("KIMI_API_KEY", "kimi-SECRETVALUE999")

    assert "SECRETVALUE999" not in repr(Settings())
    assert "SECRETVALUE999" not in str(Settings())
