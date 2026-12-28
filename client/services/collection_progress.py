"""采集器按实际核对结果发布的任务进度。"""
from collections.abc import Callable
from typing import Literal, TypedDict

CollectionUnit = Literal["只", "项", "天", "家"]


class CollectionProgress(TypedDict):
    """同一范围内已核对的单位数与当前执行步骤。"""

    phase: str
    unit: CollectionUnit
    done: int
    total: int | None
    current: str | None
    batch: str | None
    metrics: dict[str, tuple[int, str]]


CollectionProgressCallback = Callable[[CollectionProgress], None]


def publish_collection_progress(
    update: CollectionProgressCallback | None, phase: str, unit: CollectionUnit, *,
    done: int = 0, total: int | None = None, current: str | None = None,
    batch: str | None = None, metrics: dict[str, tuple[int, str]] | None = None,
) -> None:
    """发布一帧可独立读取的进度。目标未知时将总数留空。"""
    if update is not None:
        update({"phase": phase, "unit": unit, "done": done, "total": total,
                "current": current, "batch": batch, "metrics": metrics or {}})
