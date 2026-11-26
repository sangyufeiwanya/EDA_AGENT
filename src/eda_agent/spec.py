from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, model_validator


Point = tuple[float, float]


class DesignError(Exception):
    pass


class AgentError(DesignError):
    pass


class AgentUnavailable(AgentError):
    pass


class AgentOutputLimit(AgentError):
    pass


class AgentResearchLoop(AgentError):
    pass


class MaterialSourceUnavailable(AgentError):
    pass


class TemplateError(DesignError):
    pass


@dataclass(frozen=True)
class Pin:
    ref: str
    pin: str

    def __str__(self) -> str:
        return f"{self.ref}.{self.pin}"


@dataclass(frozen=True)
class Component:
    ref: str
    footprint: str
    value: str
    symbol_path: str
    at: Point | None = None
    rotation: int = 0
    sheet_file: str = ""


class BoardRules(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    width: float = Field(default=32, ge=8, le=120)
    height: float = Field(default=18, ge=8, le=120)
    clearance: float = Field(default=0.25, ge=0.2, le=2)
    edge_clearance: float = Field(default=0.5, ge=0.3, le=3)
    track_width: float = Field(default=0.25, ge=0.2, le=2)
    via_diameter: float = Field(default=0.75, ge=0.6, le=3)
    via_drill: float = Field(default=0.3, ge=0.3, le=2)

    @model_validator(mode="after")
    def check_rules(self) -> "BoardRules":
        if self.via_diameter < self.via_drill + 0.3 - 1e-9:
            raise ValueError("via_diameter must leave at least 0.15 mm annular ring")
        return self


@dataclass(frozen=True)
class BoardDesign:
    name: str
    board: BoardRules
    components: list[Component]
