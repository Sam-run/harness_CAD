"""Kimi 真实调用测试。需要 RUN_LIVE_TESTS=1 和有效的 KIMI_* 环境变量，否则跳过。

这些测试会产生费用，并访问真实网关。输出只报告结果摘要，不打印密钥、地址或完整回答。
运行方式：set -a; . ./.env; set +a; RUN_LIVE_TESTS=1 .venv/bin/pytest tests/live/test_llm_live.py -q -s
"""

from __future__ import annotations

import asyncio
import os
import struct
import zlib

import pytest

from app.config import get_settings
from app.contracts import check_scene
from app.llm import LLMError, analyze_scene
from app.llm.agents import ImageInput

pytestmark = pytest.mark.skipif(os.environ.get("RUN_LIVE_TESTS") != "1", reason="设置 RUN_LIVE_TESTS=1 才运行真实调用")

REQUEST = "做一个法兰盘：外径 120 mm，中心孔直径 40 mm，厚度 12 mm，圆周均布 6 个直径 12 mm 的螺栓孔，螺栓孔分布圆直径 90 mm"


def _png_1kb() -> bytes:
    """生成一张约 1 KB 的纯色 PNG（64x64 RGB），不依赖任何图像库。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    width = height = 64
    raw = b"".join(b"\x00" + b"\x40\x80\xc0" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def test_真实文字分析通过场景校验():
    settings = get_settings()
    if not (settings.llm_base_url and settings.llm_model and settings.llm_api_key.get_secret_value()):
        pytest.skip("KIMI_* 环境变量未设置")
    try:
        result = asyncio.run(analyze_scene(request=REQUEST, settings=settings))
    except LLMError as exc:
        pytest.fail(f"真实调用失败：{exc}")
    errors = check_scene(result.value, REQUEST)["errors"]
    print(f"\n文字分析：通过，尝试 {result.attempts} 次，输入 {result.input_tokens}，输出 {result.output_tokens} tokens")
    print(f"组件数 {len(result.value['components'])}，尺寸数 {len(result.value['dimensions'])}")
    assert errors == []


def test_真实图片输入被网关接受():
    settings = get_settings()
    if not (settings.llm_base_url and settings.llm_model and settings.llm_api_key.get_secret_value()):
        pytest.skip("KIMI_* 环境变量未设置")
    png = _png_1kb()
    print(f"\n测试图片大小：{len(png)} 字节")
    try:
        result = asyncio.run(
            analyze_scene(
                request="根据图片做一个简单的圆盘零件，直径 80 mm，厚度 10 mm",
                images=[ImageInput(media_type="image/png", data=png)],
                settings=settings,
            )
        )
    except LLMError as exc:
        # 只报告错误类型和中文说明。说明已经不含密钥和地址
        pytest.fail(f"图片请求失败（开放问题 4 待确认）：{exc}")
    print(f"图片输入：网关接受，尝试 {result.attempts} 次，输出 {result.output_tokens} tokens")
    assert result.value["machine_type"]
