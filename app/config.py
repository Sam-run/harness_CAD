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

    # Admission limits for POST /build (app/services/build_admission.py). Counted over running build
    # tasks: build_max_active for the whole service, build_max_per_client for one client address.
    build_max_active: int = Field(default=6, ge=1)
    build_max_per_client: int = Field(default=3, ge=1)

    # 规划时是否把用户的原图一起发给模型（复盘 P3b），只用来判断部件的相对位置和连接关系。
    # 默认关闭：会增加输入 token，效果要先对比验证。环境变量 AICAD_PLAN_WITH_IMAGES=1 打开。
    plan_with_images: bool = Field(default=False, validation_alias="AICAD_PLAN_WITH_IMAGES")

    @field_validator("plan_with_images", mode="before")
    @classmethod
    def _blank_plan_with_images_is_off(cls, value: object) -> object:
        """Treat an empty or whitespace-only value as unset. .env.example ships the variable empty."""
        if isinstance(value, str) and not value.strip():
            return False
        return value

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

    # Raw value of ai_cad_thinking. Only "enabled" turns thinking on (see thinking_enabled).
    ai_cad_thinking: str = ""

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
