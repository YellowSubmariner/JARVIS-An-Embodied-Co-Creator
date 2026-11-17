"""硬件抽象：感知与机械臂（VLA）后端。

Harness 只依赖这里的两个协议：

- ``Perception.observe() -> {cell: color}``：当前桌面占用观测；
- ``Arm.pick_and_place(PickPlaceRequest) -> ExecResult``：一次完整取放
  （粒度较粗，信任 π0.5 完成“抓起—搬运—放下”）。

``ExecResult`` 只表示“控制器说动作做完了”，**不代表修改成功**；
是否成功由 Harness 重新观察后核验。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

from .world import COLORS, Layout, Observation


@dataclass
class PickPlaceRequest:
    from_cell: str
    to_cell: str
    color: str
    instruction: str  # 交给 VLA 的自然语言子任务，须与训练数据的任务文字句式一致


@dataclass
class ExecResult:
    finished: bool
    message: str = ""
    duration_s: float = 0.0
    details: dict = field(default_factory=dict)


class Perception(Protocol):
    def observe(self) -> Observation: ...


class Arm(Protocol):
    def pick_and_place(self, request: PickPlaceRequest) -> ExecResult: ...
    def move_home(self) -> ExecResult: ...
    def stop(self) -> None: ...


def make_instruction(color: str, from_cell: str, to_cell: str) -> str:
    """VLA 任务文字模板。与微调组共同维护：部署句式必须是训练时见过的句式。"""
    return f"pick up the {color} block at {from_cell} and place it at {to_cell}"


# --------------------------------------------------------------------------
# Mock：桌面“物理真相” + 完美感知 + 可注入故障的机械臂
# --------------------------------------------------------------------------
class MockTable:
    """模拟真实桌面。人工修改通过 manual_* 方法完成（相当于人手摆积木）。"""

    def __init__(self, layout: Layout, initial: Observation | None = None):
        self.layout = layout
        self.cells: Observation = dict(layout.initial if initial is None else initial)
        self.lock = threading.Lock()

    def _check_cell(self, cell: str) -> str:
        cell = cell.upper()
        if cell not in self.layout.all_cells:
            raise ValueError(f"没有格子 {cell}")
        return cell

    def manual_move(self, src: str, dst: str) -> None:
        src, dst = self._check_cell(src), self._check_cell(dst)
        with self.lock:
            if src not in self.cells:
                raise ValueError(f"{src} 上没有积木")
            if dst in self.cells:
                raise ValueError(f"{dst} 已被占用")
            self.cells[dst] = self.cells.pop(src)

    def manual_remove(self, cell: str) -> None:
        cell = self._check_cell(cell)
        with self.lock:
            if self.cells.pop(cell, None) is None:
                raise ValueError(f"{cell} 上没有积木")

    def manual_add(self, color: str, cell: str) -> None:
        cell = self._check_cell(cell)
        if color not in COLORS:
            raise ValueError(f"颜色只能是 {COLORS}")
        with self.lock:
            if cell in self.cells:
                raise ValueError(f"{cell} 已被占用")
            self.cells[cell] = color


class MockPerception:
    def __init__(self, table: MockTable):
        self.table = table

    def observe(self) -> Observation:
        with self.table.lock:
            return dict(self.table.cells)


class MockArm:
    """模拟 VLA 取放。``inject(mode)`` 让后续动作按指定方式失败：

    - ``miss``：没抓到，积木留在原处；
    - ``wrong``：放错到另一个空格；
    - ``drop``：搬运途中掉落（积木从桌面消失）。
    """

    FAILURE_MODES = ("miss", "wrong", "drop")

    def __init__(self, table: MockTable, delay_s: float = 0.0):
        self.table = table
        self.delay_s = delay_s
        self.failures: list[str] = []
        self.calls: list[PickPlaceRequest] = []
        self.stopped = False

    def inject(self, mode: str, times: int = 1) -> None:
        if mode not in self.FAILURE_MODES:
            raise ValueError(f"故障类型只能是 {self.FAILURE_MODES}")
        self.failures.extend([mode] * times)

    def pick_and_place(self, request: PickPlaceRequest) -> ExecResult:
        start = time.monotonic()
        self.calls.append(request)
        self.stopped = False
        if self.delay_s:
            time.sleep(self.delay_s)
        mode = self.failures.pop(0) if self.failures else None
        cells = self.table.cells
        with self.table.lock:
            if cells.get(request.from_cell) != request.color:
                mode = "miss"
            if mode == "miss":
                pass
            elif mode == "drop":
                cells.pop(request.from_cell, None)
            elif mode == "wrong":
                free = [c for c in self.table.layout.puzzle_cells
                        if c not in cells and c != request.to_cell]
                color = cells.pop(request.from_cell)
                cells[free[0] if free else request.from_cell] = color
            elif request.to_cell in cells:
                mode = "miss"  # 目标被占，模拟放不下而放回原处
            else:
                cells[request.to_cell] = cells.pop(request.from_cell)
        # 控制器层面总是报告“完成”，故意不暴露真实结果：成功与否交给视觉核验。
        return ExecResult(True, "动作序列结束", time.monotonic() - start, {"mock_mode": mode or "ok"})

    def move_home(self) -> ExecResult:
        return ExecResult(True, "已回到等待位置")

    def stop(self) -> None:
        self.stopped = True


# --------------------------------------------------------------------------
# 真机：π0.5 远程策略 + Kortex。占位，等待微调组与控制层交付。
# --------------------------------------------------------------------------
class Pi05RemoteArm:
    """真机后端占位。

    预期实现：
    1. 用确定性动作把机械臂移到 ``from_cell`` 上方（可选，取决于 π0.5 训练数据起点）；
    2. 循环：采集两路图像 + 8 维状态 → 发送到远程 policy server（云端或 4090）
       → 取回动作块 → 安全检查（速度/工作空间）→ 下发 Kortex 关节目标；
    3. 满足终止条件（夹爪状态、步数/时间上限）后回到等待位置，返回 ExecResult。
    """

    def __init__(self, policy_url: str, robot_ip: str = "192.168.1.10"):
        self.policy_url = policy_url
        self.robot_ip = robot_ip

    def pick_and_place(self, request: PickPlaceRequest) -> ExecResult:
        raise NotImplementedError("π0.5 远程推理尚未接入")

    def move_home(self) -> ExecResult:
        raise NotImplementedError("Kortex 控制尚未接入")

    def stop(self) -> None:
        raise NotImplementedError("Kortex 控制尚未接入")
