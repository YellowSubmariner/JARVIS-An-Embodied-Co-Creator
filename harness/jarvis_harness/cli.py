"""交互式命令行控制台：同时支持正常对话与模拟人工摆积木/故障注入。"""
from __future__ import annotations

import argparse
from pathlib import Path

from .agent import Harness
from .backends import MockArm, MockPerception, MockTable
from .llm import DeepSeekLLM
from .memory import Memory
from .voice import Speaker, listen_once
from .world import Layout, render_grid

DEFAULT_LAYOUT_DIR = Path(__file__).resolve().parent.parent / "layouts"

HELP_TEXT = """可用调试命令（模拟人手操作与查看内部状态）：
  /grid                 显示当前桌面网格与保护区
  /memory               打印当前注入给 LLM 的 Memory 状态块
  /move <源> <目标>     模拟人手把积木从 <源> 移到 <目标>（如 /move C2 C3）
  /add <颜色> <格子>    模拟人手放一块积木（red/yellow/blue）
  /remove <格子>        模拟人手拿走一块积木
  /inject <模式> [次数] 注入机械臂故障：miss(抓空) / wrong(放错) / drop(掉落)
  /voice                用麦克风说一句话（需安装 SpeechRecognition）
  /reset                重置桌面和 Memory
  /help                 显示此帮助
  /quit                 退出
直接输入中文即可与 JARVIS 对话。"""


def _cli_confirm(title: str, body: str) -> tuple[bool, str]:
    print(f"\n=== {title} ===")
    print(body)
    ans = input("确认执行？[y/N，或直接输入修改意见]: ").strip()
    if ans.lower() in ("y", "yes", "是", "确认"):
        return True, ""
    if ans.lower() in ("n", "no", "否", "取消", ""):
        return False, ""
    return False, ans


def _on_event(kind: str, payload: object) -> None:
    if kind == "observation":
        print(f"\n[系统观察] 检测到人工修改：{payload}")
    elif kind == "tool_call" and isinstance(payload, dict):
        print(f"  -> 调用工具 {payload['name']}({payload['arguments']})")
    elif kind == "progress":
        print(f"  [执行] {payload}")
    elif kind == "say":
        print(f"JARVIS: {payload}")


def _handle_slash(cmd: str, table: MockTable, arm: MockArm, memory: Memory, harness: Harness) -> bool:
    parts = cmd.strip().split()
    op = parts[0].lower()
    if op in ("/quit", "/exit", "/q"):
        return False
    if op == "/help":
        print(HELP_TEXT)
    elif op == "/grid":
        harness.sync_scene()
        print(render_grid(table.layout, memory.scene, memory.protected))
    elif op == "/memory":
        harness.sync_scene()
        print(memory.render())
    elif op == "/move" and len(parts) == 3:
        table.manual_move(parts[1], parts[2])
        print(f"已模拟人工移动：{parts[1].upper()} -> {parts[2].upper()}")
    elif op == "/add" and len(parts) == 3:
        table.manual_add(parts[1].lower(), parts[2])
        print(f"已模拟人工放置：{parts[1]} -> {parts[2].upper()}")
    elif op == "/remove" and len(parts) == 2:
        table.manual_remove(parts[1])
        print(f"已模拟人工拿走：{parts[1].upper()}")
    elif op == "/inject" and len(parts) >= 2:
        times = int(parts[2]) if len(parts) >= 3 else 1
        arm.inject(parts[1].lower(), times=times)
        print(f"已注入 {times} 次 {parts[1].lower()} 故障")
    elif op == "/reset":
        table.cells = dict(table.layout.initial)
        memory.reset()
        harness.messages.clear()
        harness.active_plan = None
        harness.sync_scene()
        print("桌面与 Memory 已重置。")
    else:
        print("命令格式有误，输入 /help 查看帮助。")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JARVIS 具身智能体 Harness 交互控制台")
    parser.add_argument("--layout", default="house_a", help="布局名称（layouts/ 下）或 JSON 路径")
    parser.add_argument("--memory", default="data/memory.json", help="Memory 持久化文件路径")
    parser.add_argument("--log-dir", default="data/logs", help="运行日志目录")
    parser.add_argument("--model", default=None, help="LLM 模型名，默认 deepseek-flash")
    parser.add_argument("--tts", action="store_true", help="开启系统语音播报")
    args = parser.parse_args(argv)

    layout_path = Path(args.layout)
    if not layout_path.exists():
        layout_path = DEFAULT_LAYOUT_DIR / f"{args.layout}.json"
    layout = Layout.load(layout_path)

    table = MockTable(layout)
    perception = MockPerception(table)
    arm = MockArm(table)
    memory = Memory(args.memory, layout)
    llm = DeepSeekLLM(model=args.model)
    speaker = Speaker(enabled=args.tts)

    harness = Harness(
        llm=llm,
        layout=layout,
        perception=perception,
        arm=arm,
        memory=memory,
        confirm=_cli_confirm,
        on_event=_on_event,
        log_dir=args.log_dir,
    )
    harness.sync_scene()

    print(f"JARVIS Harness 已启动（布局：{layout.title}，模型：{llm.model}）")
    print(render_grid(layout, memory.scene, memory.protected))
    print("输入 /help 查看调试命令；直接输入中文与 JARVIS 对话。")

    while True:
        try:
            text = input("\n你: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见。")
            break
        if not text:
            continue
        if text.lower() == "/voice":
            spoken = listen_once()
            if not spoken:
                print("未能使用语音输入（请确认已安装 SpeechRecognition 及麦克风权限）。")
                continue
            print(f"识别到：{spoken}")
            text = spoken
        elif text.startswith("/"):
            try:
                if not _handle_slash(text, table, arm, memory, harness):
                    break
            except Exception as exc:
                print(f"操作失败：{exc}")
            continue

        reply = harness.chat(text)
        print(f"\nJARVIS: {reply}")
        speaker.say(reply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
