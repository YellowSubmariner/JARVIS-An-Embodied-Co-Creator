"""Memory：Harness 持久维护的结构化记忆。

分三层：
1. 工作记忆（对话窗口）——在 agent.py 中维护，按轮次裁剪；
2. 世界记忆——最近一次**经过核验**的场景快照 + 保护区；
3. 情节/长期记忆——事件历史（机器人动作、人工修改、计划、保护变化）
   与用户笔记（偏好、约定）。

2、3 层持久化到 JSON，每次调用 LLM 时渲染成状态块注入系统提示，
使“刚才移动的那块”“保留我调整的窗户”这类指代有据可查。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from .world import COLOR_ZH, Layout, Scene, describe_change, render_grid


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Memory:
    VERSION = 1

    def __init__(self, path: str | Path | None, layout: Layout):
        self.path = Path(path) if path else None
        self.layout = layout
        self.data = self._empty()
        if self.path and self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if loaded.get("layout") == layout.name and loaded.get("version") == self.VERSION:
                self.data = loaded

    def _empty(self) -> dict:
        return {
            "version": self.VERSION,
            "layout": self.layout.name,
            "verified_scene": None,
            "protected": {},   # cell -> {reason, source, time, event}
            "history": [],     # 事件列表
            "notes": [],       # {id, text, time}
            "counters": {"event": 0, "note": 0},
        }

    # ---- 持久化 ----
    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def reset(self) -> None:
        self.data = self._empty()
        self.save()

    # ---- 场景 ----
    @property
    def scene(self) -> Scene | None:
        raw = self.data["verified_scene"]
        return Scene.from_dict(raw) if raw else None

    def set_scene(self, scene: Scene) -> None:
        self.data["verified_scene"] = scene.to_dict()
        self.save()

    # ---- 事件历史 ----
    def add_event(self, kind: str, **fields) -> str:
        self.data["counters"]["event"] += 1
        event_id = f"e{self.data['counters']['event']:03d}"
        self.data["history"].append({"id": event_id, "time": now_iso(), "kind": kind, **fields})
        self.save()
        return event_id

    def history(self, kind: str | None = None, limit: int = 20, block: str | None = None) -> list[dict]:
        items = self.data["history"]
        if kind:
            items = [e for e in items if e["kind"] == kind]
        if block:
            items = [e for e in items if block in json.dumps(e, ensure_ascii=False)]
        return items[-limit:]

    # ---- 保护区 ----
    @property
    def protected(self) -> set[str]:
        return set(self.data["protected"])

    def protect(self, cells: list[str], reason: str, source: str, event: str | None = None) -> list[str]:
        added = []
        for cell in cells:
            if cell not in self.data["protected"]:
                added.append(cell)
            self.data["protected"][cell] = {"reason": reason, "source": source,
                                            "time": now_iso(), "event": event}
        self.save()
        return added

    def unprotect(self, cells: list[str]) -> list[str]:
        removed = [c for c in cells if self.data["protected"].pop(c, None) is not None]
        self.save()
        return removed

    def protection_info(self, cell: str) -> dict | None:
        return self.data["protected"].get(cell)

    # ---- 笔记 ----
    def add_note(self, text: str) -> str:
        self.data["counters"]["note"] += 1
        note_id = f"n{self.data['counters']['note']:02d}"
        self.data["notes"].append({"id": note_id, "text": text, "time": now_iso()})
        self.save()
        return note_id

    def remove_note(self, note_id: str) -> bool:
        before = len(self.data["notes"])
        self.data["notes"] = [n for n in self.data["notes"] if n["id"] != note_id]
        self.save()
        return len(self.data["notes"]) != before

    # ---- 渲染进提示词 ----
    def render(self, recent: int = 12) -> str:
        scene = self.scene
        lines = [f"## 当前布局：{self.layout.title}"]
        lines.append("区域：" + "；".join(f"{k}={','.join(v)}" for k, v in self.layout.regions.items()))
        if scene:
            lines.append("\n### 最近一次核验的桌面（R红 Y黄 B蓝 .空 [x]受保护）")
            lines.append(render_grid(self.layout, scene, self.protected))
            lines.append("\n积木表（编号 颜色 格子）：")
            parts = []
            for cell in self.layout.all_cells:
                b = scene.at(cell)
                if b:
                    parts.append(f"{b.id} {COLOR_ZH[b.color]} {cell}")
            lines.append("；".join(parts))
        if self.data["protected"]:
            lines.append("\n### 保护区")
            for cell, info in sorted(self.data["protected"].items()):
                lines.append(f"- {cell}：{info['reason']}（来源 {info['source']}）")
        if self.data["notes"]:
            lines.append("\n### 用户笔记")
            for n in self.data["notes"]:
                lines.append(f"- [{n['id']}] {n['text']}")
        events = self.data["history"][-recent:]
        if events:
            lines.append(f"\n### 最近 {len(events)} 条事件（新的在后）")
            for e in events:
                lines.append(f"- {e['id']} {e['time'][11:]} {self._event_text(e)}")
        return "\n".join(lines)

    @staticmethod
    def _event_text(e: dict) -> str:
        kind = e["kind"]
        if kind in ("manual_change", "robot_move", "robot_unexpected"):
            label = {"manual_change": "人工修改", "robot_move": "机器人完成",
                     "robot_unexpected": "机器人异常结果"}[kind]
            return f"{label}：" + "；".join(describe_change(c) for c in e.get("changes", []))
        if kind == "robot_fail":
            return f"机器人失败：{e.get('reason', '')}"
        if kind == "plan_confirmed":
            return f"用户确认计划 v{e.get('plan_version')}：{e.get('summary', '')}"
        if kind == "plan_rejected":
            return f"用户拒绝计划：{e.get('summary', '')}；意见：{e.get('feedback') or '无'}"
        if kind == "plan_done":
            return f"计划 v{e.get('plan_version')} 全部完成并核验"
        if kind == "plan_aborted":
            return f"计划 v{e.get('plan_version')} 中止：{e.get('reason', '')}"
        if kind == "protect":
            return f"保护 {','.join(e.get('cells', []))}：{e.get('reason', '')}"
        if kind == "unprotect":
            return f"解除保护 {','.join(e.get('cells', []))}"
        if kind == "user_said":
            return f"用户说：{e.get('text', '')}"
        return json.dumps({k: v for k, v in e.items() if k not in ("id", "time")}, ensure_ascii=False)
