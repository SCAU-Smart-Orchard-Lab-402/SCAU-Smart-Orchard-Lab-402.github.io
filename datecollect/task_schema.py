"""Project API models, deliberately independent of the legacy annotation schema."""

from typing import Literal

from pydantic import Field, model_validator

from .schema import RecordingSelection, StrictModel

IDLE_SUBTASK = "idle"
ARMS = ("left", "right")


class Subtask(StrictModel):
    id: str = Field(min_length=1, max_length=100, pattern=r"^[\w-]+$")
    label: str = Field(min_length=1, max_length=200)
    label_en: str = Field(default="", max_length=200)
    criterion: str = Field(default="", max_length=4000)


def default_subtasks():
    return [Subtask(id=key, label=label, label_en=english, criterion=criterion)
            for key, label, english, criterion in (
        ("approach", "接近", "approach the lychee", "到达可抓取位置；遮挡或无法判断时标为不确定。"),
        ("hold_branch", "扶枝", "hold the branch steady", "一侧夹爪稳定扶住枝条，为另一侧抓取创造条件。"),
        ("grasp", "抓取", "grasp the lychee stem", "夹爪形成稳定夹持；抓空、滑脱应分别标记，不由闭爪动作推断成功。"),
        ("detach", "摘取", "detach the lychee from the branch", "观察到目标与枝条分离并仍被控制；已摘下果实的拾取任务可不使用。"),
        ("observe", "观察", "check that the lychee is held", "确认夹爪中有果实、果串已离开枝条。"),
        ("transfer", "搬运", "carry the lychee to the basket", "保持目标受控并移向容器；途中掉落不标成功。"),
        ("place", "放置", "place the lychee into the basket", "目标释放到指定容器内；仅移动到容器上方不等于完成。"),
        ("recovery", "调整恢复", "adjust and retry", "失败后的合理纠正或重试；动作是否值得学习须单独审核，不能仅凭最终成功。"),
        (IDLE_SUBTASK, "空闲", "stay still", "该手臂保持不动或不参与当前动作；未标注的时间段自动视为空闲。"),
        ("other", "待确认", "uncertain", "无法确定阶段或结果时保留待审阅，不进入动作训练。"))]


class ProjectCreate(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    fruit: Literal["荔枝"] = "荔枝"
    prompt: str = Field(min_length=1, max_length=4000)
    subtasks: list[Subtask] = Field(default_factory=default_subtasks, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_text(self):
        if not self.name.strip() or not self.prompt.strip():
            raise ValueError("总任务名称和 prompt 不能为空")
        if any(not item.label.strip() for item in self.subtasks):
            raise ValueError("子任务名称不能为空")
        if len({item.id for item in self.subtasks}) != len(self.subtasks):
            raise ValueError("子任务 ID 不能重复")
        return self


class ProjectUpdate(ProjectCreate):
    revision: int = Field(ge=1, strict=True)


class BindRequest(StrictModel):
    revision: int = Field(ge=1, strict=True)
    recordings: list[RecordingSelection] = Field(min_length=1, max_length=2000)


class TaskInterval(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=0, strict=True)
    label: str = Field(min_length=1, max_length=200)
    outcome: Literal["success", "failure", "uncertain"] = "uncertain"
    usage: Literal["keep", "analysis", "exclude", "review"] = "review"
    note: str = Field(default="", max_length=4000)
    subtask_id: str = Field(min_length=1, max_length=100)
    arm: Literal["left", "right", "both"] = "both"
    attempt: int = Field(default=1, ge=1, strict=True)
    role: Literal["normal", "recovery"] = "normal"
    quality: Literal["valid", "invalid", "review"] = "review"
    allow_failure_learning: bool = Field(default=False, strict=True)
    # From the moment a person moves the target until the operator starts redirecting: images already
    # show the new target while actions still head for the old one, so these frames must block training.
    perturbation: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_interval(self):
        if self.end < self.start or not self.label.strip():
            raise ValueError("结束帧不能小于开始帧，标签不能为空")
        if self.allow_failure_learning and (self.role != "recovery" or not self.note.strip()):
            raise ValueError("允许失败学习必须指定 recovery 并填写非空说明")
        if self.perturbation and (self.usage not in ("exclude", "analysis") or self.allow_failure_learning):
            raise ValueError("扰动空档只能标为排除或仅分析，不能参与动作学习")
        return self


class TaskAnnotation(StrictModel):
    revision: int = Field(ge=0, strict=True)
    prompt_override: str = Field(default="", max_length=4000)
    split: Literal["train", "validation", "test", "review"] = "review"
    intervals: list[TaskInterval] = Field(default_factory=list, max_length=10000)
    outcome: Literal["success", "failure", "uncertain"] = "uncertain"
    reviewed: bool = Field(default=False, strict=True)
    # Accept GET round-trips; these server-owned fields are checked, never silently dropped.
    project_id: str | None = None
    dataset_id: str | None = None
    episode_index: int | None = Field(default=None, ge=0, strict=True)
    dataset_signature: str | None = None
    task_revision: int | None = Field(default=None, ge=1, strict=True)
    updated_at: str | None = None

    def check(self, length: int, subtasks: set[str]):
        if any(item.end >= length for item in self.intervals):
            raise ValueError(f"区间超过 episode 边界：有效帧为 0–{length - 1}")
        if len({item.id for item in self.intervals}) != len(self.intervals):
            raise ValueError("区间 ID 不能重复")
        if any(item.subtask_id not in subtasks for item in self.intervals):
            raise ValueError("子任务不属于当前项目")


class CleanRequest(StrictModel):
    recordings: list[RecordingSelection] = Field(min_length=1, max_length=2000)
    horizon: int = Field(default=50, ge=1, le=10000, strict=True)


class TaskExportRequest(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    mode: Literal["archive", "training"]
    recordings: list[RecordingSelection] | None = Field(default=None, min_length=1, max_length=2000)
    report_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")

    @model_validator(mode="after")
    def training_report(self):
        if not self.name.strip():
            raise ValueError("导出名称不能为空")
        if self.mode == "training" and not self.report_id:
            raise ValueError("训练导出必须提供有效 report_id，请先清理")
        return self