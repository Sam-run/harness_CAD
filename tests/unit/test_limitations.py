"""做不到的部分的兜底：模型没写 limitations 时，按组件的 geometry_type 补。"""

from __future__ import annotations

from app.services.limitations import (
    ACCEPTED_PREFIX,
    accepted_message,
    limitation_items,
    pending_limitations,
)


def scene(*geometry_types, limitations=None):
    out = {"components": [{"id": f"C{i}", "name": f"部件{i}", "geometry_type": g} for i, g in enumerate(geometry_types)]}
    if limitations is not None:
        out["limitations"] = limitations
    return out


def test_other要用户确认_说明只能近似():
    items = limitation_items(scene("cylinder", "other"))
    assert len(items) == 1 and "部件1" in items[0] and "other" in items[0]


def test_loft是沿路径扫掠的弯曲件_能直接建_不要求用户确认():
    assert limitation_items(scene("loft")) == []
    assert limitation_items(scene("cylinder", "loft", "box")) == []


def test_loft和other同时出现时只列other():
    items = limitation_items(scene("loft", "other"))
    assert len(items) == 1 and "部件1" in items[0]


def test_模型写了limitations就按它的原文_不再按类型补():
    items = limitation_items(scene("loft", "other", limitations=["透明显示做不到，改开窗"]))
    assert items == ["透明显示做不到，改开窗"]


def test_只有loft时没有待接受的限制_可以直接规划():
    assert pending_limitations(scene("loft", "cylinder"), None, []) == []


def test_有other时需要接受_接受之后放行():
    sc = scene("other")
    items = limitation_items(sc)
    assert pending_limitations(sc, None, []) == items
    messages = [{"role": "system", "content": accepted_message(items)}]
    assert pending_limitations(sc, None, messages) == []
    assert accepted_message(items).startswith(ACCEPTED_PREFIX)
