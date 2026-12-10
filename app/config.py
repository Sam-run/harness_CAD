"""Runtime settings, read from environment variables only (doc section 9).

Secrets are typed as ``SecretStr`` so ``repr``, ``str`` and JSON dumps show
``**********``. Call ``.get_secret_value()`` only at the point where the value is
sent to a service. Never log a settings object or a secret field.

Required variables default to empty values here so that the app can start
(for example, ``/healthz``) and tests can build a ``Settings`` without a full
environment. ``missing_required()`` lists the empty ones for startup checks.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REQUIRED_FIELDS: tuple[str, ...] = (
    "llm_base_url",
    "llm_model",
    "llm_api_key",
    "database_url",
    "cos_bucket",
    "cos_region",
    "cos_secret_id",
    "cos_secret_key",
)

SECRET_FIELDS: tuple[str, ...] = (
    "llm_api_key",
    "e2b_api_key",
    "database_url",
    "cos_secret_id",
    "cos_secret_key",
    "cls_secret_id",
    "cls_secret_key",
    "history_passcode",
)

# Environment variable that sets each required field whose name is not the field name in upper case.
ENV_VAR_NAMES: dict[str, str] = {
    "llm_base_url": "KIMI_BASE_URL",
    "llm_model": "KIMI_MODEL",
    "llm_api_key": "KIMI_API_KEY",
}


class Settings(BaseSettings):
    """Application settings. Field names map to environment variables (see ENV_VAR_NAMES and the aliases below)."""

    # No env_file: secrets come from the process environment only.
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False)

    # Kimi (Moonshot) OpenAI-compatible gateway, used by the Tencent Cloud deployment.
    # The llm_url / llm_model / llm_key names in ~/.dsh/.env belong to the DeepSeek Harness,
    # so they are not read here.
    llm_base_url: str = Field(default="", validation_alias="KIMI_BASE_URL")
    llm_model: str = Field(default="", validation_alias="KIMI_MODEL")
    llm_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="KIMI_API_KEY")
    llm_provider: Literal["kimi", "deepseek"] = "kimi"

    # Tencent Cloud Agent sandbox.
    e2b_domain: str = ""
    e2b_api_key: SecretStr = SecretStr("")
    sandbox_tool: str = ""

    # FreeCAD execution node, reached over SSH with a restricted key (see deploy/freecad-node/).
    # The key file is read by ssh; only its path is stored here.
    freecad_node_host: str = ""
    freecad_node_key_path: str = ""
    freecad_node_known_hosts: str = ""
    # SSH 登录用户。生产节点用 root；本机替身用运行 sshd 的 Mac 用户名。
    freecad_node_user: str = Field(default="root", min_length=1)

    # PostgreSQL connection string. It contains a password, so it is masked too.
    database_url: SecretStr = SecretStr("")

    # Tencent Cloud COS object storage.
    cos_bucket: str = ""
    cos_region: str = ""
    cos_secret_id: SecretStr = SecretStr("")
    cos_secret_key: SecretStr = SecretStr("")

    # Timeout for one FreeCAD job, in seconds. Accepts a float, as the legacy MCP server does.
    # An empty value falls back to the default (see _blank_timeout_uses_default).
    aicad_job_timeout: float = Field(default=600, gt=0)

    @field_validator("aicad_job_timeout", mode="before")
    @classmethod
    def _blank_timeout_uses_default(cls, value: object) -> object:
        """Treat an empty or whitespace-only value as unset, matching `float(env || 600)`."""
        if isinstance(value, str) and not value.strip():
            return 600
        return value

    # Tencent Cloud CLS log upload (app/observability/cls.py). All four must be set, or upload is off.
    # cls_region is the region of the log topic, for example ap-beijing. Upload goes through the official
    # UploadLog cloud API (cls.tencentcloudapi.com, TC3 signature). cls_topic_id is the log topic ID.
    cls_region: str = ""
    cls_topic_id: str = ""
    cls_secret_id: SecretStr = SecretStr("")
    cls_secret_key: SecretStr = SecretStr("")

    # 历史记录页（/?history）的口令，例如 0047。为空时历史记录页和 /api/history 接口都返回 404。
    # 口令只在登录接口里比对，不写日志（见 app/api/history.py）。
    history_passcode: SecretStr = SecretStr("")

    # Raw value of ai_cad_thinking. Only "enabled" turns thinking on (see thinking_enabled).
    ai_cad_thinking: str = ""

    # Raw value of aicad_measure_image. Only "enabled" turns it on (see measure_image_enabled).
    aicad_measure_image: str = ""

    # Raw value of aicad_deviation_feedback. Only "enabled" turns it on (see deviation_feedback_enabled).
    aicad_deviation_feedback: str = ""

    @property
    def deviation_feedback_enabled(self) -> bool:
        """True when aicad_deviation_feedback is "enabled". Off by default: tool results then carry no comparison with the original image."""
        return self.aicad_deviation_feedback.strip().lower() == "enabled"

    @property
    def measure_image_enabled(self) -> bool:
        """True when aicad_measure_image is "enabled". Off by default: the first turn then has no measured numbers."""
        return self.aicad_measure_image.strip().lower() == "enabled"

    @property
    def thinking_enabled(self) -> bool:
        """True when ai_cad_thinking is "enabled" (case-insensitive, surrounding spaces ignored)."""
        return self.ai_cad_thinking.strip().lower() == "enabled"

    def missing_required(self) -> list[str]:
        """Return the names of the environment variables for required fields that are empty.

        Secret values are not returned.
        """
        missing: list[str] = []
        for name in REQUIRED_FIELDS:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                empty = not value.get_secret_value()
            else:
                empty = not value
            if empty:
                missing.append(ENV_VAR_NAMES.get(name, name.upper()))
        return missing


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read once from the environment."""
    return Settings()
