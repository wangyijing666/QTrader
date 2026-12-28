"""在普通聊天入口运行自然问句。审查判据仅供人工，不发送给模型。"""
from __future__ import annotations

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from tests.eval.observations import verify_execution_capture
from tests.eval.runner import _request_live

CASES = Path(__file__).resolve().parents[1] / "tests/eval/cases/natural_dialogue_cases.json"


def observe_turn(message: str, base_url: str, session: str | None, *, clarification_id: str | None = None) -> dict[str, Any]:
    """记录流正文与工具实参，并从会话、执行归档两个独立入口读回。"""
    reply = _request_live(message, base_url=base_url, session_id=session, clarification_id=clarification_id)
    trace, actual_session = reply["trace_id"], reply["session_id"]
    calls, answer = reply["tool_calls"], reply["final_text"]
    audit = verify_execution_capture(base_url=base_url, trace_id=trace, session_id=actual_session,
                                     verify_payloads=True, expected_calls=calls)
    saved_matches = False
    read_error = ""
    cards = reply.get("clarifications") or []
    resumed: list[dict[str, Any]] = []
    if actual_session and trace:
        try:
            history = requests.get(f"{base_url}/api/agent/sessions/{actual_session}/messages", timeout=15)
            history.raise_for_status()
            snapshot = history.json()
            matches = [row for row in snapshot["data"]
                       if row.get("role") == "assistant" and row.get("trace_id") == trace]
            saved_matches = len(matches) == 1 and matches[0]["content"] == answer
            if saved_matches:
                resumed = matches[0].get("resumed_clarifications") or []
            if snapshot.get("clarifications", []) != cards:
                read_error = "会话历史与对话结束帧的待答卡片不一致"
            elif clarification_id and [link["clarification_id"] for link in resumed] != [clarification_id]:
                read_error = "原卡与本轮续接记录不一致"
        except (requests.RequestException, KeyError, ValueError, TypeError) as exc:
            read_error = str(exc)
    return {"session": actual_session, "trace": trace, "text": answer, "calls": calls,
            "outcomes": reply.get("outcomes", []), "duration_ms": reply["duration_ms"],
            "reason": reply["done_reason"], "error": reply.get("execution_error", "") or read_error,
            "saved_matches": saved_matches, "cards": cards, "resumed": resumed, "capture": audit}


def review_choices(cards: list[dict[str, Any]], answer: str, previous_ids: set[str]) -> list[dict[str, Any]]:
    """独立从新追问读出选项，核对按钮、顺序及用户实际收到的正文。"""
    checked = []
    for card in cards:
        labels = [opt["label"] for opt in card["options"]]
        if not labels or card["id"] in previous_ids:
            continue
        question = card.get("question", "")
        mentioned = re.findall(r"「([^」]+)」", question)
        in_answer = bool(question and question in answer)
        checked.append({"card_id": card["id"], "mentioned": mentioned, "labels": labels, "in_answer": in_answer,
                        "passed": mentioned == labels and in_answer})
    return checked


def run_scene(scene: dict[str, Any], trial: int, base_url: str) -> list[dict[str, Any]]:
    """同轮逐句发送，即使回答不理想也保留用户追问和实际答复。"""
    session = None
    rows = []
    for turn, case in enumerate(scene["turns"], start=1):
        message = case.get("input", "")
        if turn > 1 and not session:
            observation = {"session": "", "trace": "", "text": "", "error": "前一轮没有可续接的会话"}
        elif "select_option" in case or case.get("reply_to_card"):
            cards = rows[-1].get("cards", []) if rows else []
            index = case.get("select_option")
            if index == "last" and len(cards) == 1:
                index = len(cards[0]["options"])
            if len(cards) != 1 or not cards[0].get("id"):
                observation = {"session": session, "trace": "", "text": "", "error": "没有唯一可续接的澄清卡"}
            elif index is not None and not 1 <= index <= len(cards[0]["options"]):
                observation = {"session": session, "trace": "", "text": "", "error": "目标选项未出现在实际卡片中"}
            else:
                if index is not None:
                    message = cards[0]["options"][index - 1]["command"]
                observation = observe_turn(message, base_url, session, clarification_id=cards[0]["id"])
        else:
            observation = observe_turn(message, base_url, session)
        if session and observation["session"] != session:
            observation["error"] = "续问没有归入原会话"
        previous_ids = {card["id"] for card in rows[-1].get("cards", [])} if rows else set()
        if case.get("expect_resume"):
            links = [(link.get("clarification_id"), link.get("origin_trace_id")) for link in observation.get("resumed", [])]
            remaining_ids = {card["id"] for card in observation.get("cards", [])}
            if len(previous_ids) != 1 or links != [(next(iter(previous_ids)), rows[-1]["trace"])] or previous_ids & remaining_ids:
                observation["error"] = observation.get("error") or "普通聊天框的更正没有续接并收起原卡"
        observation["choice_checks"] = review_choices(observation.get("cards", []), observation.get("text", ""), previous_ids)
        if case.get("expect_options") and not observation["choice_checks"]:
            observation["error"] = observation.get("error") or "应提供候选的追问缺少可点击的选项"
        rows.append({"scene": scene["id"], "turn": turn, "trial": trial, "question": message, **observation})
        session = observation["session"]
    return rows


def main() -> int:
    """保存全部实际试次，传输或证据错误使用非零退出码，内容质量另作逐题评审。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5858")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--scenes", nargs="+")
    parser.add_argument("--holdout", action="store_true", help="仅跑版本固定后另编的口语改写")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if min(options.repeat, options.concurrency) < 1:
        parser.error("重复次数和并发数必须为正整数")
    scenes = json.loads(CASES.read_text(encoding="utf-8"))["holdout_scenes" if options.holdout else "scenes"]
    if options.scenes:
        if missing := set(options.scenes) - {scene["id"] for scene in scenes}:
            parser.error(f"题号不存在：{sorted(missing)}")
        scenes = [scene for scene in scenes if scene["id"] in options.scenes]
    report = options.output or CASES.parents[1] / "reports" / f"natural_{datetime.now():%Y%m%dT%H%M%S}.jsonl"
    rows = []
    with report.open("x", encoding="utf-8") as output, ThreadPoolExecutor(max_workers=options.concurrency) as pool:
        futures = [pool.submit(run_scene, scene, trial, options.base_url.rstrip("/"))
                   for trial in range(1, options.repeat + 1) for scene in scenes]
        for future in as_completed(futures):
            for row in future.result():
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
                rows.append(row)
            output.flush()
    complete = sum(bool(row.get("reason") == "stop" and not row["error"] and row.get("saved_matches")
                        and row["capture"]["status"] == "verified" and row["capture"]["duplicate_tool_calls"] == 0)
                   for row in rows)
    print(f"会话、工具与执行证据核查 {complete}/{len(rows)}，详见 {report}")
    checks = [check for row in rows for check in row["choice_checks"]]
    if checks:
        print(f"新澄清卡的追问、候选及显示顺序一致 {sum(check['passed'] for check in checks)}/{len(checks)}")
    failed = [row for row in rows if row.get("capture", {}).get("execution_status") == "failed"
              or any(item["status"] == "failed" for item in row.get("outcomes", []))]
    print(f"执行失败或子任务失败 {len(failed)} 轮")
    return int(complete != len(rows) or bool(failed) or any(not check["passed"] for check in checks))


if __name__ == "__main__":
    raise SystemExit(main())
