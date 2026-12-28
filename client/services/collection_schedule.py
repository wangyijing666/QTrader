"""采集调度和数据缺口检查共用的时刻表。"""

# 频率：daily 为每个交易日；weekly_mon 为交易日周一。
TASK_SCHEDULE: dict[str, tuple[str, str]] = {
    "tdx_import": ("17:00", "daily"),
    "financial": ("07:00", "weekly_mon"),
    "macro": ("18:30", "daily"),
    "report": ("08:00", "daily"),
    "calendar": ("09:00", "daily"),
    "catalyst": ("09:10", "weekly_mon"),
}
