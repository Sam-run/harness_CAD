"""FreeCAD MCP 工具的入参模型（设计文档 9.1、9.3）。

这些模型必须与 contracts/cad-tools.json 保持一致（tests/py/test_schemas.py 会逐项比对），
因为 Node 侧的 CADPlan 校验用的是那份 JSON，这里用的是 pydantic。两边不一致时，
计划能通过 Node 校验却在这里被拒绝，或者反过来。

所有模型 extra="forbid"：模型多传的字段（比如 script、code）直接被拒绝，不会被静默忽略。
"""

from __future__ import annotations

from typing import Annotated, Literal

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


PRIMITIVE_PARAMS: dict[str, tuple[str, ...]] = {
    "cylinder": ("radius", "height"),
    "box": ("length", "width", "height"),
    "sphere": ("radius",),
    "cone": ("radius1", "radius2", "height"),
    "tube": ("outer_radius", "inner_radius", "height"),
}


class CreatePrimitive(_Strict):
    document: Name
    component_name: Name
    primitive_type: Literal["cylinder", "box", "sphere", "cone", "tube"]
    parameters: dict[str, float]
    position: Position | None = None

    @model_validator(mode="after")
    def _check_parameters(self) -> "CreatePrimitive":
        needed = PRIMITIVE_PARAMS[self.primitive_type]
        given = set(self.parameters)
        if given != set(needed):
            raise ValueError(
                f"{self.primitive_type} 需要参数 {', '.join(needed)}，实际收到 {', '.join(sorted(given)) or '无'}"
            )
        for key, value in self.parameters.items():
            lower_ok = value >= 0 if (self.primitive_type == "cone" and key in ("radius1", "radius2")) else value > 0
            if not lower_ok or value > 100_000:
                raise ValueError(f"参数 {key} = {value} 不合理，应大于 0 且不超过 100000 mm")
        if self.primitive_type == "tube" and self.parameters["inner_radius"] >= self.parameters["outer_radius"]:
            raise ValueError("tube 的 inner_radius 必须小于 outer_radius")
        if self.primitive_type == "cone" and self.parameters["radius1"] == 0 and self.parameters["radius2"] == 0:
            raise ValueError("cone 的两个半径不能同时为 0")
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


class Validate(_Strict):
    document: Name
    component_name: Name | None = None
    expect_solids: Annotated[int, Field(ge=1)] | None = None
    expect_bbox_diameter_mm: Annotated[float, Field(gt=0)] | None = None
    bbox_tolerance_ratio: Annotated[float, Field(ge=0, le=0.5)] | None = None


class Export(_Strict):
    document: Name
    formats: Annotated[list[Literal["FCStd", "STEP", "STL"]], Field(min_length=1)]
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


# 工具名 -> 入参模型。server.py 与一致性测试都用它
TOOL_MODELS: dict[str, type[BaseModel]] = {
    "cad_create_document": CreateDocument,
    "cad_create_primitive": CreatePrimitive,
    "cad_create_blade": CreateBlade,
    "cad_create_pattern": CreatePattern,
    "cad_assemble": Assemble,
    "cad_modify_component": ModifyComponent,
    "cad_validate": Validate,
    "cad_export": Export,
    "cad_render_preview": RenderPreview,
    "cad_get_job": GetJob,
}
