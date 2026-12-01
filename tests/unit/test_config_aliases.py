"""Legacy llm_* variable names are accepted as aliases for LLM_* (Harness ~/.dsh/.env naming)."""

from __future__ import annotations

import pytest

from app.config import Settings


@pytest.fixture
def clean(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("LLM_BASE_URL", "LLM_API_KEY", "llm_url", "llm_key"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_legacy_llm_names_are_read(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("llm_url", "https://gateway.example/v1")
    clean.setenv("llm_key", "legacy-SECRETVALUE999")

    settings = Settings()

    assert settings.llm_base_url == "https://gateway.example/v1"
    assert settings.llm_api_key.get_secret_value() == "legacy-SECRETVALUE999"


def test_legacy_key_is_masked(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("llm_key", "legacy-SECRETVALUE999")

    assert "SECRETVALUE999" not in repr(Settings())
    assert "SECRETVALUE999" not in str(Settings())


def test_new_names_win_over_legacy(clean: pytest.MonkeyPatch) -> None:
    clean.setenv("LLM_API_KEY", "new-value")
    clean.setenv("llm_key", "legacy-value")

    assert Settings().llm_api_key.get_secret_value() == "new-value"
