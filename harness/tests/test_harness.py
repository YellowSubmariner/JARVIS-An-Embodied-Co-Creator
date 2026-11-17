"""JARVIS Harness 离线单元测试与端到端闭环测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jarvis_harness import (
    Harness,
    Layout,
    Memory,
    MockArm,
    MockPerception,
    MockTable,
    Scene,
    ScriptedLLM,
)
from jarvis_harness.tools import validate_steps
from jarvis_harness.world import track

LAYOUT_A = Path(__file__).resolve().parent.parent / "layouts" / "house_a.json"


def _make_harness(tmp: Path, script: list, confirm_fn=None):
    layout = Layout.load(LAYOUT_A)
    table = MockTable(layout)
    perception = MockPerception(table)
    arm = MockArm(table)
    memory = Memory(tmp / "memory.json", layout)
    llm = ScriptedLLM(script)
    harness = Harness(
        llm=llm,
        layout=layout,
        perception=perception,
        arm=arm,
        memory=memory,
        confirm=confirm_fn or (lambda _t, _b: (True, "")),
        log_dir=tmp / "logs",
    )
    harness.sync_scene()
    return harness, table, arm, memory


class WorldAndMemoryTests(unittest.TestCase):
    def test_track_preserves_ids_and_detects_manual_move(self):
        layout = Layout.load(LAYOUT_A)
        scene0 = Scene.from_observation(layout.initial, layout)
        win_id = scene0.at("C2").id
        obs1 = dict(layout.initial)
        obs1["D3"] = obs1.pop("C2")

        scene1, changes = track(scene0, obs1)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["type"], "move")
        self.assertEqual(changes[0]["block"], win_id)
        self.assertEqual(scene1.at("D3").id, win_id)
        self.assertIsNone(scene1.at("C2"))

    def test_memory_persists_protection_notes_and_scene(self):
        with tempfile.TemporaryDirectory() as td:
            layout = Layout.load(LAYOUT_A)
            mem_path = Path(td) / "mem.json"
            m1 = Memory(mem_path, layout)
            m1.set_scene(Scene.from_observation(layout.initial, layout))
            ev = m1.add_event("protect", cells=["C2"], reason="窗户")
            m1.protect(["C2"], "窗户", source="user", event=ev)
            nid = m1.add_note("喜欢蓝色屋顶")

            m2 = Memory(mem_path, layout)
            self.assertEqual(m2.protected, {"C2"})
            self.assertEqual(m2.scene.at("C2").color, "blue")
            rendered = m2.render()
            self.assertIn("喜欢蓝色屋顶", rendered)
            self.assertIn(nid, rendered)
            self.assertIn("C2", rendered)


class ToolValidationAndExecutionTests(unittest.TestCase):
    def test_validate_steps_checks_occupancy_protection_and_sequential_freeing(self):
        with tempfile.TemporaryDirectory() as td:
            h, _t, _a, mem = _make_harness(Path(td), [])
            scene = mem.scene
            mem.protect(["C2"], "窗户", source="user")

            # 1) 目标被占
            b_a2 = scene.at("A2").id
            _, errs, _ = validate_steps(h, scene, [{"block": b_a2, "to": "B1"}])
            self.assertTrue(any("已被" in e and "占用" in e for e in errs))

            # 2) 受保护格子不能动也不能放入
            b_c2 = scene.at("C2").id
            _, errs, _ = validate_steps(h, scene, [{"block": b_c2, "to": "A1"}])
            self.assertTrue(any("受保护" in e for e in errs))

            # 3) 顺序腾空：先把 A2 移到 R1，再把 S1 移到 A2 合法
            b_s1 = scene.at("S1").id
            steps, errs, _ = validate_steps(
                h, scene, [{"block": b_a2, "to": "R1"}, {"block": b_s1, "to": "A2"}]
            )
            self.assertEqual(errs, [])
            self.assertEqual(len(steps), 2)

    def test_execute_retries_on_miss_and_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            h, table, arm, mem = _make_harness(
                Path(td),
                [
                    [("propose_plan", {"summary": "把 A2 换成蓝色", "steps": [
                        {"block": "b01", "to": "R1"},
                        {"block": "b14", "to": "A2"},
                    ]})],
                    [("execute_plan", {})],
                    "已经把 A2 换成蓝色并核验通过。",
                ],
            )
            # 找到 A2 和 S1(blue) 的实际编号
            b_a2 = mem.scene.at("A2").id
            b_s1 = mem.scene.at("S1").id
            h.llm.script[0] = [("propose_plan", {"summary": "把 A2 换成蓝色", "steps": [
                {"block": b_a2, "to": "R1"},
                {"block": b_s1, "to": "A2"},
            ]})]

            # 第 1 次尝试抓空，第 2 次成功
            arm.inject("miss", times=1)
            reply = h.chat("把 A2 换成蓝色")
            self.assertIn("核验通过", reply)
            self.assertEqual(table.cells["A2"], "blue")
            self.assertEqual(table.cells["R1"], "red")
            self.assertEqual(len(arm.calls), 3)  # 1 miss + 1 ok + 1 ok
            self.assertTrue(any(e["kind"] == "robot_fail" for e in mem.data["history"]))
            self.assertTrue(any(e["kind"] == "plan_done" for e in mem.data["history"]))

    def test_execute_aborts_on_unexpected_wrong_placement(self):
        with tempfile.TemporaryDirectory() as td:
            h, _table, arm, mem = _make_harness(Path(td), [])
            b_a2 = mem.scene.at("A2").id
            h.llm.script = [
                [("propose_plan", {"summary": "移动 A2 到 R1", "steps": [{"block": b_a2, "to": "R1"}]})],
                [("execute_plan", {})],
                lambda msgs: f"执行中止：{json.loads(msgs[-1]['content'])['reason']}",
            ]
            arm.inject("wrong", times=1)
            reply = h.chat("把 A2 收进回收区")
            self.assertIn("结果与预期不符", reply)
            self.assertTrue(any(e["kind"] == "robot_unexpected" for e in mem.data["history"]))
            self.assertTrue(any(e["kind"] == "plan_aborted" for e in mem.data["history"]))


class EndToEndCoCreationTests(unittest.TestCase):
    def test_manual_edit_auto_protected_then_conflict_and_unprotect(self):
        with tempfile.TemporaryDirectory() as td:
            h, table, _arm, mem = _make_harness(Path(td), [])
            # 1) 用户手把窗户从 C2 移到 D3
            table.manual_move("C2", "D3")

            # 第 1 轮：用户说“把 A1 留空，把 D3 换成黄色” -> 检测到人工修改并自动保护 D3
            # 模型先尝试 propose_plan 到 D3，被校验拦截；模型说明冲突
            b_d3_after_move = mem.scene.at("C2").id  # track 会保留原 id
            h.llm.script = [
                [("propose_plan", {"summary": "换 D3", "steps": [{"block": b_d3_after_move, "to": "R1"}]})],
                "检测到你刚把窗户移到 D3 并已自动保护，是否解除保护再替换？",
            ]
            reply1 = h.chat("把 D3 换成黄色")
            self.assertIn("D3", mem.protected)
            self.assertIn("保护", reply1)

            # 第 2 轮：用户同意解除保护并执行
            b_s7 = mem.scene.at("S7").id  # yellow
            h.llm.script = [
                [("unprotect", {"targets": ["D3"]})],
                [("propose_plan", {"summary": "解除保护后将 D3 换为黄色", "steps": [
                    {"block": b_d3_after_move, "to": "R1"},
                    {"block": b_s7, "to": "D3"},
                ]})],
                [("execute_plan", {})],
                "已解除 D3 保护并换成黄色积木。",
            ]
            reply2 = h.chat("确认解除 D3 保护，换成黄色")
            self.assertNotIn("D3", mem.protected)
            self.assertEqual(table.cells["D3"], "yellow")
            self.assertIn("换成黄色", reply2)


if __name__ == "__main__":
    unittest.main()
