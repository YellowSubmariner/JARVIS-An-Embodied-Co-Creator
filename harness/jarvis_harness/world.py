"""桌面世界模型：网格布局、积木表、场景跟踪与差分。

感知层（真实视觉或 Mock）只需给出 ``{格子: 颜色}`` 的占用观测；
积木编号由 Harness 在相邻两次观测之间跟踪维护，形成任务要求中的
“积木编号—颜色—所在网格—占用状态”数据表。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

COLORS = ("red", "yellow", "blue")
COLOR_ZH = {"red": "红", "yellow": "黄", "blue": "蓝"}
COLOR_CHAR = {"red": "R", "yellow": "Y", "blue": "B"}

Observation = dict[str, str]  # {cell: color}，只包含被占用的格子


@dataclass(frozen=True)
class Block:
    id: str
    color: str
    cell: str


@dataclass
class Layout:
    """固定网格：拼图区 + 备料区 + 回收区，以及预先标注的语义区域。"""

    name: str
    title: str
    rows: list[str]
    cols: int
    supply: list[str]
    recycle: list[str]
    regions: dict[str, list[str]]
    initial: Observation

    @classmethod
    def load(cls, path: str | Path) -> "Layout":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        layout = cls(
            name=data["name"],
            title=data.get("title", data["name"]),
            rows=list(data["rows"]),
            cols=int(data["cols"]),
            supply=list(data["supply"]),
            recycle=list(data["recycle"]),
            regions={k: list(v) for k, v in data.get("regions", {}).items()},
            initial=dict(data.get("initial", {})),
        )
        layout.check()
        return layout

    @property
    def puzzle_cells(self) -> list[str]:
        return [f"{r}{c}" for r in self.rows for c in range(1, self.cols + 1)]

    @property
    def all_cells(self) -> list[str]:
        return self.puzzle_cells + self.supply + self.recycle

    def check(self) -> None:
        cells = self.all_cells
        if len(set(cells)) != len(cells):
            raise ValueError(f"布局 {self.name} 存在重复格子名")
        known = set(cells)
        for name, region in self.regions.items():
            bad = [c for c in region if c not in self.puzzle_cells]
            if bad:
                raise ValueError(f"区域 {name} 含非拼图区格子: {bad}")
        for cell, color in self.initial.items():
            if cell not in known or color not in COLORS:
                raise ValueError(f"初始布局非法: {cell}={color}")

    def zone(self, cell: str) -> str:
        if cell in self.supply:
            return "supply"
        if cell in self.recycle:
            return "recycle"
        if cell in self.puzzle_cells:
            return "puzzle"
        raise KeyError(cell)

    def regions_of(self, cell: str) -> list[str]:
        return [name for name, cells in self.regions.items() if cell in cells]

    def resolve(self, ref: str) -> list[str]:
        """把区域名或格子名解析为格子列表。"""
        ref = ref.strip()
        if ref in self.regions:
            return list(self.regions[ref])
        upper = ref.upper()
        if upper in self.all_cells:
            return [upper]
        raise KeyError(f"未知的格子或区域: {ref}")


class Scene:
    """某一时刻经过跟踪的积木表（不可变使用）。"""

    def __init__(self, blocks: list[Block] | None = None, next_id: int = 1):
        self.blocks: dict[str, Block] = {b.id: b for b in (blocks or [])}
        self._by_cell = {b.cell: b for b in self.blocks.values()}
        if len(self._by_cell) != len(self.blocks):
            raise ValueError("同一格子出现多块积木")
        self.next_id = next_id

    # ---- 查询 ----
    def at(self, cell: str) -> Block | None:
        return self._by_cell.get(cell)

    def get(self, block_id: str) -> Block | None:
        return self.blocks.get(block_id)

    def occupancy(self) -> Observation:
        return {b.cell: b.color for b in self.blocks.values()}

    def moved(self, block_id: str, to_cell: str) -> "Scene":
        block = self.blocks[block_id]
        others = [b for b in self.blocks.values() if b.id != block_id]
        return Scene(others + [Block(block.id, block.color, to_cell)], self.next_id)

    # ---- 序列化 ----
    def to_dict(self) -> dict:
        return {
            "next_id": self.next_id,
            "blocks": [asdict(b) for b in sorted(self.blocks.values(), key=lambda b: b.id)],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Scene":
        return cls([Block(**b) for b in data.get("blocks", [])], data.get("next_id", 1))

    @classmethod
    def from_observation(cls, obs: Observation, layout: Layout) -> "Scene":
        order = {c: i for i, c in enumerate(layout.all_cells)}
        blocks = []
        for i, cell in enumerate(sorted(obs, key=lambda c: order.get(c, 1_000_000)), start=1):
            blocks.append(Block(f"b{i:02d}", obs[cell], cell))
        return cls(blocks, len(blocks) + 1)


def track(prev: Scene, obs: Observation, hint_moves: list[tuple[str, str]] = ()) -> tuple[Scene, list[dict]]:
    """在上一场景基础上根据新观测更新积木编号，并返回变化列表。

    - 格子颜色不变：保留编号；
    - ``hint_moves`` 中已知的 (from, to) 移动（例如刚执行的机器人动作）优先配对；
    - 其余“消失”和“出现”的积木按颜色配对视为移动；
    - 无法配对的出现记为新积木，无法配对的消失记为移除。
    """
    kept: list[Block] = []
    vanished: list[Block] = []
    appeared: dict[str, str] = {}

    for cell, color in obs.items():
        old = prev.at(cell)
        if old is not None and old.color == color:
            kept.append(old)
        else:
            appeared[cell] = color
    for block in prev.blocks.values():
        if obs.get(block.cell) != block.color:
            vanished.append(block)

    changes: list[dict] = []
    result = list(kept)
    next_id = prev.next_id

    def take_move(block: Block, to_cell: str) -> None:
        vanished.remove(block)
        color = appeared.pop(to_cell)
        result.append(Block(block.id, color, to_cell))
        changes.append({"type": "move", "block": block.id, "color": color,
                        "from": block.cell, "to": to_cell})

    for src, dst in hint_moves:
        block = next((b for b in vanished if b.cell == src), None)
        if block and appeared.get(dst) == block.color:
            take_move(block, dst)

    for block in sorted(vanished, key=lambda b: b.id):
        if block not in vanished:
            continue
        match = next((c for c in sorted(appeared) if appeared[c] == block.color), None)
        if match:
            take_move(block, match)

    for block in vanished:
        changes.append({"type": "removed", "block": block.id, "color": block.color, "from": block.cell})
    for cell in sorted(appeared):
        new = Block(f"b{next_id:02d}", appeared[cell], cell)
        next_id += 1
        result.append(new)
        changes.append({"type": "added", "block": new.id, "color": new.color, "to": cell})

    return Scene(result, next_id), changes


def describe_change(change: dict) -> str:
    color = COLOR_ZH.get(change["color"], change["color"])
    if change["type"] == "move":
        return f"{change['block']}({color}) {change['from']}→{change['to']}"
    if change["type"] == "removed":
        return f"{change['block']}({color}) 从 {change['from']} 被拿走"
    return f"{change['block']}({color}) 新出现在 {change['to']}"


def render_grid(layout: Layout, scene: Scene, protected: set[str] = frozenset(),
                highlight: set[str] = frozenset()) -> str:
    """ASCII 网格：R/Y/B 为颜色，. 为空；[x] 表示受保护，*x* 表示本次改动。"""

    def cell_text(cell: str) -> str:
        b = scene.at(cell)
        ch = COLOR_CHAR[b.color] if b else "."
        if cell in highlight:
            return f"*{ch}*"
        if cell in protected:
            return f"[{ch}]"
        return f" {ch} "

    header = "    " + "".join(f" {c} " for c in range(1, layout.cols + 1))
    lines = [header]
    for r in layout.rows:
        lines.append(f" {r}  " + "".join(cell_text(f"{r}{c}") for c in range(1, layout.cols + 1)))
    lines.append(" 备料 " + " ".join(f"{c}:{cell_text(c).strip() or '.'}" for c in layout.supply))
    lines.append(" 回收 " + " ".join(f"{c}:{cell_text(c).strip() or '.'}" for c in layout.recycle))
    return "\n".join(lines)


def scene_table(layout: Layout, scene: Scene, protected: set[str] = frozenset()) -> list[dict]:
    rows = []
    for cell in layout.all_cells:
        b = scene.at(cell)
        if b is None:
            continue
        rows.append({
            "block": b.id, "color": b.color, "cell": cell, "zone": layout.zone(cell),
            "regions": layout.regions_of(cell), "protected": cell in protected,
        })
    return rows
