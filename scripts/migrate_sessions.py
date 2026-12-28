#!/usr/bin/env python
"""
迁移脚本：将旧格式的会话文件转换为新格式

旧格式：
- assistant消息的content可能为null
- tool消息是独立的行

新格式：
- assistant消息包含tool_results字段，合并了tool消息
- tool消息已合并到assistant消息中
"""
import json
import sys
from pathlib import Path

SESSION_DIR = Path.home() / ".qtrader" / "users" / "default" / "live" / "agents" / "sessions"


def merge_assistant_tool_messages(messages: list[dict]) -> list[dict]:
    """合并assistant和tool消息"""
    merged = []
    i = 0
    while i < len(messages):
        msg = messages[i]

        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            # 收集后续的tool消息
            tool_results = []
            j = i + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                tool_results.append(messages[j])
                j += 1

            # 合并到assistant消息
            merged_msg = {**msg}
            if tool_results:
                merged_msg["tool_results"] = tool_results
            merged.append(merged_msg)
            i = j  # 跳过已合并的tool消息
        else:
            merged.append(msg)
            i += 1

    return merged


def migrate_session_file(file_path: Path) -> bool:
    """迁移单个会话文件"""
    try:
        lines = file_path.read_text("utf-8").splitlines()
        if not lines:
            return False

        meta = json.loads(lines[0])
        messages = []
        for line in lines[1:]:
            if line.strip():
                messages.append(json.loads(line))

        # 检查是否需要迁移（是否有tool消息）
        has_tool_messages = any(m.get("role") == "tool" for m in messages)
        if not has_tool_messages:
            return False  # 无需迁移

        # 合并消息
        merged_messages = merge_assistant_tool_messages(messages)

        # 重新写入文件
        output_lines = [json.dumps(meta, ensure_ascii=False)]
        for msg in merged_messages:
            output_lines.append(json.dumps(msg, ensure_ascii=False))
        file_path.write_text("\n".join(output_lines) + "\n", encoding="utf-8")

        return True
    except Exception as e:
        print(f"迁移失败 {file_path.name}: {e}", file=sys.stderr)
        return False


def main():
    """主函数"""
    if not SESSION_DIR.is_dir():
        print("会话目录不存在，无需迁移")
        return

    migrated_count = 0
    failed_count = 0

    for file_path in sorted(SESSION_DIR.glob("*.jsonl")):
        if migrate_session_file(file_path):
            print(f"[OK] 已迁移: {file_path.name}")
            migrated_count += 1
        else:
            failed_count += 1

    print(f"\n迁移完成: 成功 {migrated_count} 个, 跳过 {failed_count} 个")


if __name__ == "__main__":
    main()
