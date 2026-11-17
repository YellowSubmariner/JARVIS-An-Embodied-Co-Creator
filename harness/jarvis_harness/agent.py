"""Harness 主体：对话循环 + 工具调用 + 记忆维护。

一次用户输入的处理流程::

    sync_scene()  ── 观察桌面，发现人工修改 → 记入历史、自动保护
        │
    构造上下文：系统提示 + Memory 状态块（每次实时渲染）+ 裁剪后的对话窗口
        │
    ┌─► LLM ──► 有工具调用？──否──► 返回文字回复
    │            │是
    │       run_tool()（门控/校验/确认/执行/核验）
    └────────────┘ 结果写回对话，最多 max_rounds 轮
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from .backends import Arm, Perception
from .llm import LLM
from .memory import Memory
from .tools import TOOLS, Plan, run_tool
from .world import Layout, Scene, describe_change, track

ConfirmFn = Callable[[str, str], tuple[bool, str]]
EventFn = Callable[[str, object], None]

SYSTEM_PROMPT = """你是 JARVIS，一个与用户共同搭建桌面积木作品的具身智能体，控制一台机械臂。

## 世界
- 桌面是固定网格：拼图区（行 A-D、列 1-4，如 A1、C2）、备料区 S1-S8、回收区 R1-R6。
- 积木只有红(red)、黄(yellow)、蓝(blue)三色，同尺寸，每格最多一块。积木有编号（如 b03）。
- 机械臂的唯一物理能力：把一块积木从所在格搬到一个空格。不能涂色。
- “换颜色”= 先把旧积木搬到回收区空格，再从备料区拿对应颜色积木放到该格。备料不足要告诉用户。
- 用户随时可能亲手摆动积木。系统会在消息开头用【系统观察】告诉你检测到的人工修改，
  用户手动放置的格子默认会被自动保护。

## 工作流程
1. 理解用户意图。目标不明确、指代不清、颜色或位置有歧义时，先简短追问，不要猜。
2. 需要时调用 observe_scene 获取最新积木表；指代“刚才那块”等用状态块里的事件历史或 query_history 查证。
3. 用 propose_plan 提交计划（Harness 会校验并让用户确认）。只修改用户要求的部分，搬动次数尽量少。
4. 用户确认后调用 execute_plan。用户拒绝时根据意见修改或追问。
5. 依据 execute_plan 返回的核验结果如实汇报。没有核验通过，绝不能说“已完成”。

## 规则
- 保护区内的格子不能被移出或放入。若用户新要求与保护冲突，说明具体冲突（哪个格子、为什么受保护），
  询问用户是否解除保护；只有用户明确同意才调用 unprotect。
- 用户说“保留/别动 X”时调用 protect；表达长期偏好时调用 remember。
- 工具报错时根据错误修正，最多重试两次，仍失败就向用户说明。
- 回复用简短口语化中文（会被语音播报），一般不超过三句；不要输出 JSON、不要复述整张积木表。
"""


class RunLogger:
    """把每次 LLM 调用和工具调用写入 JSONL，供调试和测试统计。"""

    def __init__(self, directory: str | Path | None):
        self.path = None
        if directory:
            d = Path(directory)
            d.mkdir(parents=True, exist_ok=True)
            self.path = d / f"session-{datetime.now():%Y%m%d-%H%M%S}.jsonl"

    def write(self, kind: str, **fields) -> None:
        if not self.path:
            return
        record = {"t": datetime.now().isoformat(timespec="milliseconds"), "kind": kind, **fields}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


class Harness:
    def __init__(self, *, llm: LLM, layout: Layout, perception: Perception, arm: Arm, memory: Memory,
                 confirm: ConfirmFn, on_event: EventFn | None = None, log_dir: str | Path | None = None,
                 max_retries: int = 2, max_rounds: int = 12, history_turns: int = 8,
                 auto_protect_manual: bool = True):
        self.llm = llm
        self.layout = layout
        self.perception = perception
        self.arm = arm
        self.memory = memory
        self.confirm = confirm
        self.on_event = on_event or (lambda kind, payload: None)
        self.logger = RunLogger(log_dir)
        self.max_retries = max_retries
        self.max_rounds = max_rounds
        self.history_turns = history_turns
        self.auto_protect_manual = auto_protect_manual
        self.messages: list[dict] = []
        self.active_plan: Plan | None = None
        self.plan_version = max([e.get("plan_version", 0) for e in memory.data["history"]] + [0])
        self.tool_schemas = [t.schema() for t in TOOLS]

    # ------------------------------------------------------------------
    def emit(self, kind: str, payload: object) -> None:
        self.on_event(kind, payload)

    def sync_scene(self) -> list[dict]:
        """观察桌面并与最近核验的场景比较；差异视为人工修改。"""
        obs = self.perception.observe()
        prev = self.memory.scene
        if prev is None:
            self.memory.set_scene(Scene.from_observation(obs, self.layout))
            return []
        scene, changes = track(prev, obs)
        if not changes:
            return []
        self.memory.set_scene(scene)
        event = self.memory.add_event("manual_change", changes=changes)
        protected_now, released = [], []
        for c in changes:
            src = c.get("from")
            if src and src in self.memory.protected and self.memory.protection_info(src)["source"] == "manual":
                released += self.memory.unprotect([src])
            dst = c.get("to")
            if self.auto_protect_manual and dst and self.layout.zone(dst) == "puzzle":
                protected_now += self.memory.protect(
                    [dst], f"用户手动放置的 {c['block']}（{event}）", source="manual", event=event)
        if protected_now or released:
            self.memory.data["history"][-1].update(auto_protected=protected_now, released=released)
            self.memory.save()
        self.emit("observation", {"changes": changes, "auto_protected": protected_now, "released": released})
        self.logger.write("manual_change", changes=changes, auto_protected=protected_now, released=released)
        return changes

    def _observation_note(self, changes: list[dict]) -> str:
        if not changes:
            return ""
        last = self.memory.data["history"][-1]
        text = "【系统观察】自上次核验以来检测到人工修改：" + "；".join(describe_change(c) for c in changes)
        if last.get("auto_protected"):
            text += f"。已自动保护：{', '.join(last['auto_protected'])}"
        if last.get("released"):
            text += f"。原手动保护位置已释放：{', '.join(last['released'])}"
        return text + "。\n"

    def _context(self) -> list[dict]:
        system = SYSTEM_PROMPT + "\n\n# 当前状态（Harness 实时维护，以此为准）\n" + self.memory.render()
        if self.active_plan:
            p = self.active_plan
            system += f"\n\n### 待执行计划 v{p.version}（{p.status}，已完成 {p.cursor}/{len(p.steps)} 步）：{p.summary}"
        return [{"role": "system", "content": system}] + self.messages

    def _trim(self) -> None:
        user_idx = [i for i, m in enumerate(self.messages) if m["role"] == "user"]
        if len(user_idx) > self.history_turns:
            self.messages = self.messages[user_idx[-self.history_turns]:]

    # ------------------------------------------------------------------
    def chat(self, user_text: str) -> str:
        changes = self.sync_scene()
        self.messages.append({"role": "user", "content": self._observation_note(changes) + user_text})
        self._trim()
        self.logger.write("user", text=user_text, manual_changes=changes)

        for _ in range(self.max_rounds):
            started = time.monotonic()
            reply = self.llm.complete(self._context(), self.tool_schemas)
            self.logger.write("llm", latency_s=round(time.monotonic() - started, 3), content=reply.content,
                              tool_calls=[vars(c) for c in reply.tool_calls], usage=reply.usage)
            self.messages.append(reply.message)
            if not reply.tool_calls:
                return reply.content
            if reply.content:
                self.emit("say", reply.content)
            for call in reply.tool_calls:
                self.emit("tool_call", {"name": call.name, "arguments": call.arguments})
                result = run_tool(self, call.name, call.arguments)
                self.emit("tool_result", {"name": call.name, "result": result})
                self.logger.write("tool", name=call.name, arguments=call.arguments, result=result)
                self.messages.append({"role": "tool", "tool_call_id": call.id,
                                      "content": json.dumps(result, ensure_ascii=False)})
        text = "这次操作步骤太多，我先停下来。请告诉我接下来怎么做。"
        self.messages.append({"role": "assistant", "content": text})
        return text
