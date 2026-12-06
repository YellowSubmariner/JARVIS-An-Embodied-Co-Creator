"""Exercise operator approval/cancellation without a network, camera or physical arm."""
from contextlib import nullcontext
import threading
import time
import unittest
from unittest.mock import Mock, patch

from pi05_arm import desktop
from pi05_arm.__main__ import ssh_command
from pi05_arm.robot import Robot


class OperatorTest(unittest.TestCase):
    def test_autodl_and_existing_ssh_alias(self):
        config = desktop.defaults()
        config["identity"] = ""
        config["server"] = "ssh -p 1234 lab@example.org"
        cmd = ssh_command(desktop.connection(config), "serve")
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[cmd.index("-p")+1], "1234")
        self.assertEqual(cmd[-2], "lab@example.org")
        config["server"] = "team-alias"
        self.assertNotIn("-p", ssh_command(desktop.connection(config), "serve"))
        for bad in ["ssh -p 0 lab@test", "-oProxyCommand=bad", "ssh -p 22 host extra"]:
            config["server"] = bad
            with self.assertRaises(ValueError):
                desktop.connection(config)

    def test_one_instruction_executes_fresh_targets_until_grasp_and_lift_feedback(self):
        config = desktop.defaults()
        config.update(server="test", identity="")
        cancel = threading.Event()
        robot = Mock()
        robot.tool_height.return_value = 0.210
        state = [0.] * 8
        def move(target, origin, *_args, **_kwargs):
            state[:] = target
            robot.last_tool_xyz = (0, 0, 0.18 if robot.move_complete.call_count == 1 else 0.197)
            return state.copy()
        robot.move_complete.side_effect = move
        outputs = [[state[:] for _ in range(50)] for _ in range(3)]
        for output in outputs[1:]:
            output[4][0], output[4][-1] = 0.10, 0.30
        predict = Mock(side_effect=outputs)
        with patch.object(desktop, "policy_session", return_value=nullcontext(predict)) as session, \
             patch.object(desktop, "cameras", return_value=nullcontext(())), \
             patch.object(desktop, "connect", return_value=nullcontext(robot)), \
             patch.object(desktop, "thumbnails", return_value=[]), \
             patch("pi05_arm.cameras.observe", side_effect=lambda *_: ({"state":state.copy()}, time.monotonic())):
            result = desktop.trial(config, "拿起蓝色方块", "dummy", cancel, Mock())
        self.assertIn("抬升", result)
        self.assertEqual(robot.move_complete.call_count, 2)
        self.assertEqual(robot.move_complete.call_args_list[0].args[0][0], 0.10)
        self.assertEqual(predict.call_count, 3)
        session.assert_called_once()
        robot.stop.assert_called_once()

    def test_cancel_during_waypoint(self):
        try:
            from kortex_api.autogen.messages import Base_pb2 as pb
        except ImportError:
            self.skipTest("requires team's Kortex SDK")
        controller = Mock()
        controller.ValidateWaypointList.return_value = pb.WaypointValidationReport()
        cancel = threading.Event()
        controller.ExecuteWaypointTrajectory.side_effect = lambda *a, **kw: cancel.set()
        robot = Robot(controller, None, pb, None)
        state = [0.] * 8
        robot.state = Mock(return_value=state)
        dst = state[:]
        dst[0], dst[-1] = 0.02, 0.03
        with self.assertRaises(InterruptedError):
            robot.move(dst, state, time.monotonic()+3, cancel=cancel)
        controller.Unsubscribe.assert_called_once()
        controller.SendGripperCommand.assert_not_called()
