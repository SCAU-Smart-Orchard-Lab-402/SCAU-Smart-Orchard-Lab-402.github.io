from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Interval(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=0, strict=True)
    label: str = Field(min_length=1, max_length=200)
    outcome: Literal["success", "failure", "uncertain"] = "uncertain"
    usage: Literal["keep", "exclude", "review"] = "review"
    note: str = Field(default="", max_length=4000)

    @model_validator(mode="after")
    def check_order(self):
        if self.end < self.start:
            raise ValueError("结束帧不能小于开始帧")
        if not self.label.strip():
            raise ValueError("动作阶段不能为空")
        return self


class Annotation(StrictModel):
    revision: int = Field(ge=0, strict=True)
    prompt_override: str = Field(default="", max_length=4000)
    split: Literal["train", "validation", "test", "review"] = "review"
    intervals: list[Interval] = Field(default_factory=list, max_length=10000)

    def check_length(self, length: int) -> None:
        if any(item.end >= length for item in self.intervals):
            raise ValueError(f"区间超过 episode 边界：有效帧为 0–{length - 1}")
        if len({item.id for item in self.intervals}) != len(self.intervals):
            raise ValueError("区间 ID 不能重复")


class WindowRequest(StrictModel):
    horizon: int = Field(default=50, ge=1, le=1000, strict=True)
    stride: int = Field(default=1, ge=1, le=10000, strict=True)


class RegisterRequest(StrictModel):
    path: str = Field(min_length=1, max_length=4096)
    name: str = Field(default="", max_length=200)


class ImportRequest(StrictModel):
    source: str = Field(min_length=1, max_length=16000)
    name: str = Field(default="", max_length=200)
    prompt: str = Field(min_length=1, max_length=4000)


class RecordingSelection(StrictModel):
    dataset_id: str = Field(pattern=r"^[a-f0-9]{16}$")
    episode_index: int = Field(ge=0, strict=True)


class LeRobotExportRequest(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    recordings: list[RecordingSelection] = Field(min_length=1, max_length=2000)
