"""建模失败摘要：把节点上的一条失败信息拆成逐项，并标出失败的步骤。"""

from __future__ import annotations

import copy

from app.services.build_failure import describe_failure, split_error

VALIDATE_ERROR = (
    "几何检查未通过：Roller 在 Housing 之外：X 方向 [-15, 15] 超出 [0, 180]（单位 mm）；"
    "Roller 在 Housing 之外：Y 方向 [-15, 15] 超出 [0, 45]（单位 mm）；"
    "Roller 在 Housing 之外：Z 方向 [0, 145] 超出 [0, 50]（单位 mm）"
)


def plan_of(*step_ids):
    return {"steps": [{"step_id": step_id, "tool": "cad_create_primitive", "arguments": {}} for step_id in step_ids]}


def step(index, tool, state, error=None, log=None):
    record = {"index": index, "tool": tool, "job_id": f"fc-{index:012x}", "state": state, "error": error, "result": None}
    if log is not None:
        record["log"] = log
    return record


# ---------------------------------------------------------------- split_error


def test_validation_error_is_split_into_one_item_per_failure():
    headline, items = split_error(VALIDATE_ERROR)
    assert headline == "几何检查未通过"
    assert len(items) == 3
    assert items[0].startswith("Roller 在 Housing 之外：X 方向")
    assert items[2].endswith("Z 方向 [0, 145] 超出 [0, 50]（单位 mm）")


def test_items_keep_their_inner_colon_and_the_full_text():
    """失败项自己带冒号，只在最前面的短前缀处切一次，不能把失败项再切碎。"""
    _, items = split_error(VALIDATE_ERROR)
    assert all("之外：" in item for item in items)
    assert "；".join(items) == VALIDATE_ERROR.split("：", 1)[1]


# 旧版节点把同一部件几个方向的详情也用“；”连接（会话 sess-ff7cf4b70a2c9560 的实际报错）
OLD_MULTI_AXIS_ERROR = (
    "几何检查未通过：ChargingContact_R1 在 MainHousing_R、MainHousing_L 之外：X 方向 [-5, -3] 超出 [0, 67]；"
    "Y 方向 [-1, 1] 超出 [0, 22]（单位 mm）；"
    "ChargingContact_R2 在 MainHousing_R、MainHousing_L 之外：Y 方向 [-1, 1] 超出 [0, 22]（单位 mm）；"
    "SensorWindow_R 在 MainHousing_R、MainHousing_L 之外：Y 方向 [-6, -3] 超出 [0, 22]（单位 mm）"
)


def test_old_format_multi_axis_detail_stays_with_its_component():
    """同一部件的第二个方向不能被拆成没有部件名的单独一项。"""
    headline, items = split_error(OLD_MULTI_AXIS_ERROR)
    assert headline == "几何检查未通过"
    assert len(items) == 3
    assert items[0].startswith("ChargingContact_R1 在 MainHousing_R、MainHousing_L 之外：X 方向 [-5, -3]")
    assert items[0].endswith("Y 方向 [-1, 1] 超出 [0, 22]（单位 mm）")
    assert all("之外：" in item for item in items)


def test_new_format_multi_axis_detail_is_one_item_per_component():
    """节点现在用“，”连接同一部件的多个方向，按“；”拆就是每个部件一项。"""
    error = (
        "几何检查未通过：A 在 B 之外：X 方向 [-5, -3] 超出 [0, 67]，Y 方向 [-1, 1] 超出 [0, 22]（单位 mm）；"
        "C 在 B 之外：Y 方向 [-6, -3] 超出 [0, 22]（单位 mm）；另有 2 个部件也在 B 之外"
    )
    _, items = split_error(error)
    assert items == [
        "A 在 B 之外：X 方向 [-5, -3] 超出 [0, 67]，Y 方向 [-1, 1] 超出 [0, 22]（单位 mm）",
        "C 在 B 之外：Y 方向 [-6, -3] 超出 [0, 22]（单位 mm）",
        "另有 2 个部件也在 B 之外",
    ]


def test_old_format_radial_detail_is_merged_and_other_items_are_not():
    error = (
        "几何检查未通过：A 在 B 之外：Z 方向 [0, 30] 超出 [0, 10]；径向最大半径 80 超过内孔半径 68（Z=5 处），平移解决不了，要缩小部件或加大内孔（单位 mm）；"
        "实体数量 3，期望 1"
    )
    _, items = split_error(error)
    assert len(items) == 2
    assert items[0].startswith("A 在 B 之外：Z 方向") and "径向最大半径 80" in items[0]
    assert items[1] == "实体数量 3，期望 1"


def test_error_without_item_separator_is_one_item():
    assert split_error("几何检查未通过：Shape 无效") == ("几何检查未通过", ["Shape 无效"])


def test_error_without_a_short_prefix_stays_whole():
    text = "文件 Model_ab12cd34.FCStd 已存在。覆盖需要用户确认，确认后带 overwrite=true 重新调用"
    assert split_error(text) == ("", [text])


def test_a_long_text_before_the_first_colon_is_not_a_prefix():
    text = "这是一段很长的描述文字，一直写到超过二十个字符以后才出现冒号：后面的内容"
    assert split_error(text) == ("", [text])


def test_ascii_colon_prefix_is_recognised():
    assert split_error("Error: a；b") == ("Error", ["a", "b"])


def test_empty_and_non_string_errors_have_no_items():
    for value in (None, "", "   ", 5, {"message": "x"}, ["x"]):
        assert split_error(value) == ("", [])


def test_blank_pieces_are_dropped_but_text_is_kept():
    assert split_error("检查未通过：；a；；b；") == ("检查未通过", ["a", "b"])
    assert split_error("检查未通过：；；") == ("", ["检查未通过：；；"])


# ---------------------------------------------------------------- describe_failure


def test_failed_validation_reports_step_id_counts_and_items():
    plan = plan_of("S1", "S2", "S3", "S4", "S5")
    steps = [
        step(0, "cad_create_document", "COMPLETED"),
        step(1, "cad_create_primitive", "COMPLETED"),
        step(2, "cad_create_primitive", "COMPLETED"),
        step(3, "cad_validate", "FAILED", VALIDATE_ERROR, log="[10:00:00] 失败"),
        step(4, "cad_export", "CANCELLED", "前面的步骤失败"),
    ]
    failure = describe_failure(steps, plan)
    assert failure["step_index"] == 3
    assert failure["step_id"] == "S4"
    assert failure["tool"] == "cad_validate"
    assert failure["job_id"] == "fc-000000000003"
    assert failure["headline"] == "几何检查未通过"
    assert len(failure["items"]) == 3
    assert (failure["completed"], failure["cancelled"], failure["total"]) == (3, 1, 5)
    assert failure["log"] == "[10:00:00] 失败"


def test_first_step_failing_is_not_confused_with_a_missing_index():
    failure = describe_failure([step(0, "cad_create_document", "FAILED", "文件已存在")], plan_of("S1"))
    assert failure["step_index"] == 0
    assert failure["step_id"] == "S1"
    assert failure["items"] == ["文件已存在"]
    assert (failure["completed"], failure["cancelled"]) == (0, 0)


def test_only_the_first_failed_step_is_described():
    steps = [step(0, "cad_create_document", "FAILED", "a"), step(1, "cad_create_primitive", "FAILED", "b")]
    assert describe_failure(steps, plan_of("S1", "S2"))["items"] == ["a"]


def test_no_failed_step_means_no_failure():
    steps = [step(0, "cad_create_document", "COMPLETED"), step(1, "cad_export", "COMPLETED")]
    assert describe_failure(steps, plan_of("S1", "S2")) is None
    assert describe_failure([], plan_of("S1")) is None


def test_unmatched_plan_keeps_the_rest_of_the_summary():
    steps = [step(2, "cad_validate", "FAILED", VALIDATE_ERROR)]
    for plan in (None, {}, {"steps": "x"}, plan_of("S1")):
        failure = describe_failure(steps, plan)
        assert failure["step_id"] is None
        assert failure["step_index"] == 2
        assert len(failure["items"]) == 3


def test_failed_step_without_error_text_has_no_items():
    failure = describe_failure([step(0, "cad_create_document", "FAILED", None)], plan_of("S1"))
    assert failure["items"] == []
    assert failure["headline"] == ""


def test_log_is_empty_string_when_missing():
    assert describe_failure([step(0, "cad_export", "FAILED", "x")], plan_of("S1"))["log"] == ""


def test_job_id_is_none_when_the_node_result_has_none():
    failed = {"index": 0, "tool": "cad_export", "state": "FAILED", "error": "x"}
    assert describe_failure([failed], plan_of("S1"))["job_id"] is None


def test_describe_failure_does_not_modify_its_input():
    steps = [step(0, "cad_create_document", "COMPLETED"), step(1, "cad_validate", "FAILED", VALIDATE_ERROR)]
    plan = plan_of("S1", "S2")
    before = copy.deepcopy((steps, plan))
    describe_failure(steps, plan)
    assert (steps, plan) == before
