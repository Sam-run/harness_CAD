"""FreeCAD MCP 工具的入参模型。

这些模型必须与 contracts/cad-tools.json 保持一致（tests/py/test_schemas.py 会逐项比对），
因为 Node 侧的 CADPlan 校验用的是那份 JSON，这里用的是 pydantic。两边不一致时，
计划能通过 Node 校验却在这里被拒绝，或者反过来。

所有模型 extra="forbid"：模型多传的字段（比如 script、code）直接被拒绝，不会被静默忽略。
"""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Name = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]
PositiveFloat = Annotated[float, Field(gt=0, le=100_000)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateDocument(_Strict):
    document: Name
    parameters: dict[str, float] | None = None
    overwrite: bool = False

    @field_validator("parameters")
    @classmethod
    def _param_names(cls, value: dict[str, float] | None) -> dict[str, float] | None:
        # 参数名要能作为电子表格别名使用
        if value:
            for key, number in value.items():
                if not key.isidentifier() or key.startswith("_"):
                    raise ValueError(f"参数名 {key!r} 不合法，只能用字母数字下划线且以字母开头")
                if number != number or abs(number) == float("inf"):
                    raise ValueError(f"参数 {key} 不是有限数值")
        return value


class Position(_Strict):
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0


class Rotation(_Strict):
    """绕固定世界轴的旋转角（度）：先 X，再 Y，最后 Z。没写的轴为 0。"""

    x: Annotated[float, Field(ge=-360, le=360)] = 0.0
    y: Annotated[float, Field(ge=-360, le=360)] = 0.0
    z: Annotated[float, Field(ge=-360, le=360)] = 0.0

    @model_validator(mode="after")
    def _not_empty(self) -> Rotation:
        # 契约要求至少写一个轴（minProperties: 1）。全 0 的旋转写出来也没有意义
        if not any(self.model_fields_set):
            raise ValueError("rotation 至少要写 x、y、z 中的一个")
        return self


PRIMITIVE_PARAMS: dict[str, tuple[str, ...]] = {
    "cylinder": ("radius", "height"),
    "box": ("length", "width", "height"),
    "sphere": ("radius",),
    "cone": ("radius1", "radius2", "height"),
    "tube": ("outer_radius", "inner_radius", "height"),
}
# 可选参数。open_angle_deg：管体沿轴向开一个扇形窗口（中心朝 -Y），用来露出内部结构，范围 (0, 300]
PRIMITIVE_OPTIONAL: dict[str, tuple[str, ...]] = {"tube": ("open_angle_deg",)}
MAX_OPEN_ANGLE_DEG = 300.0


class CreatePrimitive(_Strict):
    document: Name
    component_name: Name
    primitive_type: Literal["cylinder", "box", "sphere", "cone", "tube"]
    parameters: dict[str, float]
    position: Position | None = None
    rotation: Rotation | None = None

    @model_validator(mode="after")
    def _check_parameters(self) -> "CreatePrimitive":
        needed = PRIMITIVE_PARAMS[self.primitive_type]
        optional = PRIMITIVE_OPTIONAL.get(self.primitive_type, ())
        given = set(self.parameters)
        if not set(needed) <= given or not given <= set(needed) | set(optional):
            extra = f"，可选 {', '.join(optional)}" if optional else ""
            raise ValueError(
                f"{self.primitive_type} 需要参数 {', '.join(needed)}{extra}，实际收到 {', '.join(sorted(given)) or '无'}"
            )
        angle = self.parameters.get("open_angle_deg")
        if angle is not None and not 0 < angle <= MAX_OPEN_ANGLE_DEG:
            raise ValueError(f"open_angle_deg = {angle} 不合理，应大于 0 且不超过 {MAX_OPEN_ANGLE_DEG:g}（至少留 60° 的管壁）")
        for key, value in self.parameters.items():
            lower_ok = value >= 0 if (self.primitive_type == "cone" and key in ("radius1", "radius2")) else value > 0
            if not lower_ok or value > 100_000:
                raise ValueError(f"参数 {key} = {value} 不合理，应大于 0 且不超过 100000 mm")
        if self.primitive_type == "tube" and self.parameters["inner_radius"] >= self.parameters["outer_radius"]:
            raise ValueError("tube 的 inner_radius 必须小于 outer_radius")
        if self.primitive_type == "cone" and self.parameters["radius1"] == 0 and self.parameters["radius2"] == 0:
            raise ValueError("cone 的两个半径不能同时为 0")
        return self


class PathPoint(_Strict):
    """扫掠路径上的一个点，三个坐标都必须写。"""

    x: float
    y: float
    z: float


MAX_PATH_POINTS = 40
MAX_COORDINATE_MM = 100_000


class CreateSweep(_Strict):
    document: Name
    component_name: Name
    path: Annotated[list[PathPoint], Field(min_length=2, max_length=MAX_PATH_POINTS)]
    profile: Literal["ellipse", "rect"] = "ellipse"
    width: Annotated[float, Field(gt=0, le=100_000)]
    thickness: Annotated[float, Field(gt=0, le=100_000)]
    end_width: Annotated[float, Field(gt=0, le=100_000)] | None = None
    end_thickness: Annotated[float, Field(gt=0, le=100_000)] | None = None
    corner_radius: Annotated[float, Field(ge=0, le=100_000)] = 0.0
    thickness_direction: Position | None = None

    @model_validator(mode="after")
    def _check_geometry(self) -> CreateSweep:
        for i, point in enumerate(self.path, start=1):
            if any(not math.isfinite(v) or abs(v) > MAX_COORDINATE_MM for v in (point.x, point.y, point.z)):
                raise ValueError(f"路径第 {i} 个点的坐标必须是有限数，绝对值不超过 {MAX_COORDINATE_MM} mm")
        if self.thickness_direction is not None:
            d = self.thickness_direction
            if any(not math.isfinite(v) for v in (d.x, d.y, d.z)) or not any((d.x, d.y, d.z)):
                raise ValueError("thickness_direction 必须是有限的非零向量")
        if self.corner_radius > 0:
            if self.profile != "rect":
                raise ValueError("corner_radius 只用于 profile 为 rect 的截面，椭圆截面不要写它")
            smallest = min(
                self.width, self.thickness,
                self.end_width if self.end_width is not None else self.width,
                self.end_thickness if self.end_thickness is not None else self.thickness,
            )
            if self.corner_radius >= smallest / 2:
                raise ValueError(f"corner_radius = {self.corner_radius:g} 必须小于截面最小边 {smallest:g} 的一半")
        return self


class CreateBlade(_Strict):
    document: Name
    component_name: Name
    hub_radius: PositiveFloat
    tip_radius: PositiveFloat
    root_chord: PositiveFloat
    tip_chord: PositiveFloat
    thickness_ratio: Annotated[float, Field(gt=0, le=0.4)]
    twist_deg: Annotated[float, Field(ge=-180, le=180)]
    sections: Annotated[int, Field(ge=2, le=12)] = 5
    overlap_into_hub: Annotated[float, Field(ge=0, le=10_000)] = 5.0

    @model_validator(mode="after")
    def _check_geometry(self) -> "CreateBlade":
        if self.tip_radius <= self.hub_radius:
            raise ValueError(f"叶尖半径 {self.tip_radius} 必须大于叶根半径 {self.hub_radius}")
        span = self.tip_radius - self.hub_radius
        if self.root_chord > 3 * span or self.tip_chord > 3 * span:
            raise ValueError(f"弦长相对叶片长度 {span:g} mm 过大，请检查输入")
        if self.overlap_into_hub >= self.hub_radius:
            raise ValueError("overlap_into_hub 必须小于叶根半径")
        return self


class CreatePattern(_Strict):
    document: Name
    component_name: Name | None = None
    source_component: Name
    count: Annotated[int, Field(ge=2, le=1000)]
    angle_deg: Annotated[float, Field(gt=0, le=360)] = 360.0


class CreateLinearPattern(_Strict):
    document: Name
    component_name: Name | None = None
    source_component: Name
    count: Annotated[int, Field(ge=2, le=1000)]
    spacing_mm: float

    @field_validator("spacing_mm")
    @classmethod
    def _spacing(cls, value: float) -> float:
        if not math.isfinite(value) or value == 0 or abs(value) > 100_000:
            raise ValueError("spacing_mm 必须是非零的有限数，绝对值不超过 100000 mm")
        return value


class Assemble(_Strict):
    document: Name
    assembly_name: Name
    components: Annotated[list[Name], Field(min_length=2)]
    mode: Literal["fuse", "compound"] = "fuse"

    @field_validator("components")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("components 里有重复项")
        return value


class ModifyComponent(_Strict):
    document: Name
    component_name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
    parameters: Annotated[dict[str, float], Field(min_length=1)]


class Offset(_Strict):
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0


class MoveComponent(_Strict):
    document: Name
    component_names: Annotated[list[Name], Field(min_length=1, max_length=60)]
    offset: Offset

    @field_validator("component_names")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("component_names 里有重复项")
        return value

    @model_validator(mode="after")
    def _check_offset(self) -> "MoveComponent":
        values = (self.offset.x, self.offset.y, self.offset.z)
        if any(not math.isfinite(v) or abs(v) > 100_000 for v in values):
            raise ValueError("offset 必须是有限数，绝对值不超过 100000 mm")
        if not any(values):
            raise ValueError("offset 不能全为 0")
        return self


class RotateComponent(_Strict):
    document: Name
    component_names: Annotated[list[Name], Field(min_length=1, max_length=60)]
    rotation: Rotation
    pivot: Position | None = None

    @field_validator("component_names")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("component_names 里有重复项")
        return value

    @model_validator(mode="after")
    def _check(self) -> RotateComponent:
        if not any((self.rotation.x, self.rotation.y, self.rotation.z)):
            raise ValueError("rotation 不能全为 0")
        if self.pivot is not None and any(
            not math.isfinite(v) or abs(v) > MAX_COORDINATE_MM for v in (self.pivot.x, self.pivot.y, self.pivot.z)
        ):
            raise ValueError(f"pivot 必须是有限数，绝对值不超过 {MAX_COORDINATE_MM} mm")
        return self


class WithinSpec(_Strict):
    container: Annotated[list[Name], Field(min_length=1, max_length=60)]
    components: Annotated[list[Name], Field(min_length=1, max_length=100)]


class Validate(_Strict):
    document: Name
    component_name: Name | None = None
    expect_solids: Annotated[int, Field(ge=1)] | None = None
    expect_part_solids: dict[Name, Annotated[int, Field(ge=1)]] | None = None
    expect_bbox_diameter_mm: Annotated[float, Field(gt=0)] | None = None
    expect_length_mm: Annotated[float, Field(gt=0)] | None = None
    bbox_tolerance_ratio: Annotated[float, Field(ge=0, le=0.5)] | None = None
    expect_within: WithinSpec | None = None


class Export(_Strict):
    document: Name
    formats: Annotated[list[Literal["FCStd", "STEP", "STL", "GLB"]], Field(min_length=1)]
    component_name: Name | None = None
    overwrite: bool = False

    @field_validator("formats")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("formats 里有重复项")
        return value


class RenderPreview(_Strict):
    document: Name
    views: list[Literal["iso", "front", "side", "top"]] | None = None


class GetJob(_Strict):
    job_id: str


# 批量执行里可以放的工具：除了它自己（不嵌套）和只读的 cad_get_job
BATCH_TOOLS = (
    "cad_create_document", "cad_create_primitive", "cad_create_sweep", "cad_create_blade", "cad_create_pattern",
    "cad_create_linear_pattern", "cad_assemble", "cad_modify_component", "cad_move_component", "cad_rotate_component",
    "cad_validate", "cad_export", "cad_render_preview",
)
MAX_BATCH_STEPS = 60


class BatchStep(_Strict):
    tool: Literal[BATCH_TOOLS]  # type: ignore[valid-type]
    arguments: dict[str, Any]


class RunSteps(_Strict):
    steps: Annotated[list[BatchStep], Field(min_length=1, max_length=MAX_BATCH_STEPS)]


# 工具名 -> 入参模型。server.py 与一致性测试都用它
TOOL_MODELS: dict[str, type[BaseModel]] = {
    "cad_create_document": CreateDocument,
    "cad_create_primitive": CreatePrimitive,
    "cad_create_sweep": CreateSweep,
    "cad_create_blade": CreateBlade,
    "cad_create_pattern": CreatePattern,
    "cad_create_linear_pattern": CreateLinearPattern,
    "cad_assemble": Assemble,
    "cad_modify_component": ModifyComponent,
    "cad_move_component": MoveComponent,
    "cad_rotate_component": RotateComponent,
    "cad_validate": Validate,
    "cad_export": Export,
    "cad_render_preview": RenderPreview,
    "cad_run_steps": RunSteps,
    "cad_get_job": GetJob,
}
