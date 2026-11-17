"""工具层：LLM 可调用的工具定义、参数校验与执行门控。

门控原则——LLM 只能“提议”，Harness 决定“能不能做”：
- 物理动作只能通过 ``execute_plan`` 执行，且必须是用户刚确认过的计划；
- 计划在提交确认前由代码校验（积木存在、格子合法、目标空闲、保护区）；
- 解除保护需要用户本人确认；
- 每一步执行后重新观察，只有观测符合预期才记为完成。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from .backends import PickPlaceRequest, make_instruction
from .world import COLOR_ZH, Scene, describe_change, render_grid, scene_table, track

if TYPE_CHECKING:
    from .agent import Harness

MAX_PLAN_STEPS = 12


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[["Harness", dict], dict]

    def schema(self) -> dict:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description,
                             "parameters": self.parameters}}


@dataclass
class Plan:
    version: int
    summary: str
    steps: list[dict]
    status: str = "confirmed"   # confirmed | running | done | aborted
    cursor: int = 0
    log: list[dict] = field(default_factory=list)


# --------------------------------------------------------------------------
# 计划校验（纯函数，便于测试）
# --------------------------------------------------------------------------
def validate_steps(harness: "Harness", scene: Scene, raw_steps: Any) -> tuple[list[dict], list[str], Scene]:
    layout = harness.layout
    protected = harness.memory.protected
    errors: list[str] = []
    steps: list[dict] = []
    if not isinstance(raw_steps, list) or not raw_steps:
        return [], ["steps 必须是非空列表"], scene
    if len(raw_steps) > MAX_PLAN_STEPS:
        return [], [f"一次计划最多 {MAX_PLAN_STEPS} 步，请拆分"], scene

    sim = scene
    for i, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            errors.append(f"第{i}步格式错误")
            continue
        block_id = str(raw.get("block", "")).strip()
        to_cell = str(raw.get("to", "")).strip().upper()
        block = sim.get(block_id)
        if block is None:
            errors.append(f"第{i}步：积木 {block_id or '(空)'} 不存在")
            continue
        if to_cell not in layout.all_cells:
            errors.append(f"第{i}步：目标格 {to_cell or '(空)'} 不存在")
            continue
        if to_cell == block.cell:
            errors.append(f"第{i}步：{block_id} 已经在 {to_cell}")
            continue
        occupant = sim.at(to_cell)
        if occupant is not None:
            errors.append(f"第{i}步：目标格 {to_cell} 已被 {occupant.id}({COLOR_ZH[occupant.color]}) 占用，"
                          f"需先把它移走")
            continue
        if block.cell in protected:
            info = harness.memory.protection_info(block.cell)
            errors.append(f"第{i}步：{block_id} 所在的 {block.cell} 受保护（{info['reason']}），不能移动")
            continue
        if to_cell in protected:
            info = harness.memory.protection_info(to_cell)
            errors.append(f"第{i}步：目标格 {to_cell} 受保护（{info['reason']}）")
            continue
        steps.append({"block": block_id, "color": block.color, "from": block.cell, "to": to_cell})
        sim = sim.moved(block_id, to_cell)
    return steps, errors, sim


def plan_preview(harness: "Harness", before: Scene, after: Scene, steps: list[dict], summary: str) -> str:
    changed = {s["from"] for s in steps} | {s["to"] for s in steps}
    protected = harness.memory.protected
    lines = [f"计划：{summary}", ""]
    for i, s in enumerate(steps, start=1):
        lines.append(f"  {i}. {s['block']}({COLOR_ZH[s['color']]}) {s['from']} → {s['to']}")
    lines += ["", "执行前：", render_grid(harness.layout, before, protected, changed),
              "", "执行后（预期）：", render_grid(harness.layout, after, protected, changed)]
    if protected:
        lines.append(f"\n保护区（不会被触碰）：{', '.join(sorted(protected))}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 工具实现
# --------------------------------------------------------------------------
def t_observe_scene(h: "Harness", args: dict) -> dict:
    changes = h.sync_scene()
    scene = h.memory.scene
    return {
        "manual_changes_since_last_check": [describe_change(c) for c in changes],
        "grid": render_grid(h.layout, scene, h.memory.protected),
        "blocks": scene_table(h.layout, scene, h.memory.protected),
    }


def t_propose_plan(h: "Harness", args: dict) -> dict:
    summary = str(args.get("summary", "")).strip() or "（未写摘要）"
    changes = h.sync_scene()
    if changes:
        return {"ok": False, "reason": "提交计划前桌面发生了人工修改，请基于最新场景重新规划",
                "manual_changes": [describe_change(c) for c in changes]}
    scene = h.memory.scene
    steps, errors, after = validate_steps(h, scene, args.get("steps"))
    if errors:
        return {"ok": False, "errors": errors,
                "hint": "修正后重新提交；若与保护区冲突，向用户说明冲突并询问是否解除保护"}

    preview = plan_preview(h, scene, after, steps, summary)
    approved, feedback = h.confirm("请确认执行计划", preview)
    h.plan_version += 1
    if not approved:
        h.active_plan = None
        h.memory.add_event("plan_rejected", plan_version=h.plan_version, summary=summary, feedback=feedback)
        return {"ok": False, "user_rejected": True, "user_feedback": feedback or "（无）",
                "hint": "根据用户意见修改计划，或询问用户想怎么改"}
    h.active_plan = Plan(h.plan_version, summary, steps)
    h.memory.add_event("plan_confirmed", plan_version=h.plan_version, summary=summary, steps=steps)
    return {"ok": True, "plan_version": h.plan_version, "steps": len(steps),
            "next": "调用 execute_plan 执行"}


def t_execute_plan(h: "Harness", args: dict) -> dict:
    plan = h.active_plan
    if plan is None or plan.status not in ("confirmed", "running"):
        return {"ok": False, "reason": "没有已确认待执行的计划，必须先 propose_plan 并获得用户确认"}
    plan.status = "running"
    try:
        result = _run_plan(h, plan)
    except KeyboardInterrupt:
        h.arm.stop()
        obs = h.perception.observe()
        new_scene, changes = track(h.memory.scene, obs)
        h.memory.set_scene(new_scene)
        if changes:
            h.memory.add_event("robot_unexpected", changes=changes, reason="执行被用户急停")
        plan.status = "aborted"
        h.memory.add_event("plan_aborted", plan_version=plan.version, reason="用户急停")
        result = {"ok": False, "interrupted": True, "completed_steps": plan.cursor,
                  "changes_at_stop": [describe_change(c) for c in changes],
                  "hint": "告诉用户已急停，询问下一步"}
    if plan.status in ("done", "aborted"):
        h.active_plan = None
    return result


def _abort(h: "Harness", plan: Plan, reason: str, **extra) -> dict:
    plan.status = "aborted"
    h.memory.add_event("plan_aborted", plan_version=plan.version, reason=reason)
    return {"ok": False, "aborted": True, "reason": reason, "completed_steps": plan.cursor,
            "total_steps": len(plan.steps), "step_log": plan.log, **extra}


def _run_plan(h: "Harness", plan: Plan) -> dict:
    while plan.cursor < len(plan.steps):
        step = plan.steps[plan.cursor]
        index = plan.cursor + 1
        h.emit("progress", f"第 {index}/{len(plan.steps)} 步：{step['block']} {step['from']}→{step['to']}")

        # 1) 执行前重新观察：发现人工修改则停止，剩余计划失效
        changes = h.sync_scene()
        if changes:
            return _abort(h, plan, "执行过程中桌面被人工修改，剩余步骤需重新规划",
                          manual_changes=[describe_change(c) for c in changes])
        scene = h.memory.scene
        block = scene.get(step["block"])
        if block is None or block.cell != step["from"] or scene.at(step["to"]) is not None:
            return _abort(h, plan, f"第{index}步前置条件不满足（积木位置或目标占用已变化）")
        if step["from"] in h.memory.protected or step["to"] in h.memory.protected:
            return _abort(h, plan, f"第{index}步涉及的格子已被设为保护区")

        request = PickPlaceRequest(step["from"], step["to"], step["color"],
                                   make_instruction(step["color"], step["from"], step["to"]))
        expected = scene.moved(step["block"], step["to"]).occupancy()
        before = scene.occupancy()

        # 2) 执行 + 核验，抓空时重试
        for attempt in range(1, h.max_retries + 2):
            exec_result = h.arm.pick_and_place(request)
            obs = h.perception.observe()
            entry = {"step": index, "attempt": attempt, "controller": exec_result.message}
            if obs == expected:
                new_scene, changes = track(scene, obs, [(step["from"], step["to"])])
                h.memory.set_scene(new_scene)
                h.memory.add_event("robot_move", plan_version=plan.version, step=index, changes=changes)
                plan.log.append(entry | {"verified": "ok"})
                break
            if obs == before:
                plan.log.append(entry | {"verified": "no_change"})
                h.memory.add_event("robot_fail", plan_version=plan.version, step=index,
                                   reason=f"第{index}步第{attempt}次尝试后积木未移动（疑似抓空）")
                h.emit("progress", f"  核验：积木未移动，第 {attempt} 次尝试失败")
                continue
            # 观测既不是预期也不是原状：放错、掉落或碰到其他积木
            new_scene, changes = track(scene, obs, [(step["from"], step["to"])])
            h.memory.set_scene(new_scene)
            h.memory.add_event("robot_unexpected", plan_version=plan.version, step=index, changes=changes)
            touched = sorted(({c.get("from") for c in changes} | {c.get("to") for c in changes}) - {None})
            hit_protected = [c for c in touched if c in h.memory.protected]
            plan.log.append(entry | {"verified": "unexpected"})
            return _abort(h, plan, f"第{index}步结果与预期不符", observed_changes=[describe_change(c) for c in changes],
                          protected_cells_affected=hit_protected,
                          hint="向用户如实说明发生了什么，询问是否需要人工处理或重新规划")
        else:
            return _abort(h, plan, f"第{index}步重试 {h.max_retries} 次后仍未成功",
                          hint="请用户检查积木位置或人工协助")
        plan.cursor += 1

    h.arm.move_home()
    plan.status = "done"
    h.memory.add_event("plan_done", plan_version=plan.version)
    return {"ok": True, "verified": True, "completed_steps": len(plan.steps), "step_log": plan.log,
            "grid": render_grid(h.layout, h.memory.scene, h.memory.protected)}


def _resolve_targets(h: "Harness", targets: Any) -> tuple[list[str], list[str]]:
    cells, errors = [], []
    if isinstance(targets, str):
        targets = [targets]
    for ref in targets or []:
        try:
            for c in h.layout.resolve(str(ref)):
                if c not in cells:
                    cells.append(c)
        except KeyError as e:
            errors.append(str(e).strip("'\""))
    return cells, errors


def t_protect(h: "Harness", args: dict) -> dict:
    cells, errors = _resolve_targets(h, args.get("targets"))
    if errors or not cells:
        return {"ok": False, "errors": errors or ["没有指定格子或区域"]}
    reason = str(args.get("reason", "")).strip() or "用户要求保留"
    event = h.memory.add_event("protect", cells=cells, reason=reason)
    h.memory.protect(cells, reason, source="user", event=event)
    return {"ok": True, "protected": cells}


def t_unprotect(h: "Harness", args: dict) -> dict:
    cells, errors = _resolve_targets(h, args.get("targets"))
    if errors or not cells:
        return {"ok": False, "errors": errors or ["没有指定格子或区域"]}
    cells = [c for c in cells if c in h.memory.protected]
    if not cells:
        return {"ok": False, "reason": "这些格子本来就不在保护区"}
    body = "\n".join(f"  {c}：{h.memory.protection_info(c)['reason']}" for c in cells)
    approved, feedback = h.confirm("确认解除以下保护？", body)
    if not approved:
        return {"ok": False, "user_rejected": True, "user_feedback": feedback or "（无）"}
    removed = h.memory.unprotect(cells)
    h.memory.add_event("unprotect", cells=removed)
    return {"ok": True, "unprotected": removed}


def t_remember(h: "Harness", args: dict) -> dict:
    text = str(args.get("text", "")).strip()
    if not text:
        return {"ok": False, "reason": "内容为空"}
    return {"ok": True, "note_id": h.memory.add_note(text)}


def t_forget(h: "Harness", args: dict) -> dict:
    note_id = str(args.get("note_id", "")).strip()
    return {"ok": h.memory.remove_note(note_id)}


def t_query_history(h: "Harness", args: dict) -> dict:
    events = h.memory.history(kind=args.get("kind") or None, block=args.get("block") or None,
                              limit=int(args.get("limit") or 20))
    return {"events": [e | {"text": h.memory._event_text(e)} for e in events]}


def t_move_home(h: "Harness", args: dict) -> dict:
    r = h.arm.move_home()
    return {"ok": r.finished, "message": r.message}


_STR_LIST = {"type": "array", "items": {"type": "string"}}

TOOLS: list[Tool] = [
    Tool("observe_scene",
         "重新观察桌面，返回积木表（编号、颜色、格子、区域、是否受保护）和自上次以来的人工修改。"
         "开始规划前、用户说动过积木后调用。",
         {"type": "object", "properties": {}}, t_observe_scene),
    Tool("propose_plan",
         "提交取放计划。Harness 会校验并向用户展示预览、等待用户确认，返回确认结果。"
         "每步把一块积木从当前位置搬到一个空格。换色 = 先把旧积木移到回收区空格，再把备料区对应颜色积木移到该格。"
         "步骤按顺序执行，后一步可以使用前一步腾出的格子。",
         {"type": "object", "properties": {
             "summary": {"type": "string", "description": "一句话说明这次修改做什么"},
             "steps": {"type": "array", "items": {"type": "object", "properties": {
                 "block": {"type": "string", "description": "积木编号，如 b03"},
                 "to": {"type": "string", "description": "目标格子，如 C2、R1"}},
                 "required": ["block", "to"]}}},
          "required": ["summary", "steps"]}, t_propose_plan),
    Tool("execute_plan",
         "执行用户刚确认的计划。逐步取放并在每步后重新观察核验，抓空会自动重试。返回核验结果。",
         {"type": "object", "properties": {}}, t_execute_plan),
    Tool("protect", "把格子或区域（如“窗户”）加入保护区，之后的计划不会移动或占用这些格子。",
         {"type": "object", "properties": {"targets": _STR_LIST, "reason": {"type": "string"}},
          "required": ["targets"]}, t_protect),
    Tool("unprotect", "解除格子或区域的保护（会请用户确认）。",
         {"type": "object", "properties": {"targets": _STR_LIST}, "required": ["targets"]}, t_unprotect),
    Tool("remember", "记住用户的偏好或长期约定（例如“我喜欢蓝色屋顶”）。",
         {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, t_remember),
    Tool("forget", "删除一条用户笔记。",
         {"type": "object", "properties": {"note_id": {"type": "string"}}, "required": ["note_id"]}, t_forget),
    Tool("query_history",
         "查询事件历史，用于理解“刚才移动的那块”“上次那个计划”等指代。"
         "kind 可选：manual_change, robot_move, robot_fail, robot_unexpected, plan_confirmed, plan_rejected, "
         "plan_done, plan_aborted, protect, unprotect。",
         {"type": "object", "properties": {"kind": {"type": "string"}, "block": {"type": "string"},
                                           "limit": {"type": "integer"}}}, t_query_history),
    Tool("move_home", "让机械臂回到等待位置。", {"type": "object", "properties": {}}, t_move_home),
]

TOOL_MAP = {t.name: t for t in TOOLS}


def run_tool(h: "Harness", name: str, arguments: str) -> dict:
    tool = TOOL_MAP.get(name)
    if tool is None:
        return {"ok": False, "error": f"未知工具 {name}"}
    try:
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")
    except (json.JSONDecodeError, ValueError) as e:
        return {"ok": False, "error": f"参数不是合法 JSON：{e}"}
    return tool.handler(h, args)
