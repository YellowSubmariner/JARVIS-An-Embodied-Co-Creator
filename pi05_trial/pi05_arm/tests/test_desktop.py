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

    def simulate(self, approved_steps, *, field_descent=False):
        config = desktop.defaults()
        config.update(server="test", identity="")
        cancel, accepted = threading.Event(), threading.Event()
        robot = Mock()
        robot.tool_height.return_value = 0.2145
        state = [0.] * 8
        outputs = [[state[:] for _ in range(50)] for _ in range(approved_steps + 1)]
        outputs[0][9][0] = -0.02
        for output in outputs[1:]:
            output[9][0] = 0.02
        predict = Mock(side_effect=outputs)
        seen = []
        observed_rounds = []
        reviewed_rounds = []
        def post(kind, value):
            seen.append(kind)
            if kind == "photos":
                observed_rounds.append(value[0])
            if kind == "review_photos":
                reviewed_rounds.append(value[0])
            if kind == "confirm":
                self.assertEqual(robot.move.call_count, value)
                self.assertFalse(accepted.is_set())
                if value < approved_steps:
                    accepted.set()
                else:
                    cancel.set()

        with patch.object(desktop, "policy_session", return_value=nullcontext(predict)) as session, \
             patch.object(desktop, "cameras", return_value=nullcontext(())), \
             patch.object(desktop, "connect", return_value=nullcontext(robot)), \
             patch.object(desktop, "thumbnails", return_value=[]), \
             patch("pi05_arm.cameras.observe", side_effect=lambda *_: ({"state":state}, time.monotonic())):
            args = (config, "拿起蓝色方块", "dummy", cancel, accepted, post)
            with self.assertRaises(InterruptedError):
                desktop.trial(*args, field_descent=field_descent)
            self.assertEqual(robot.move.call_count, approved_steps)
            self.assertEqual(predict.call_count, approved_steps + 1)
            if approved_steps:
                self.assertEqual(robot.move.call_args.kwargs["field_descent"], field_descent)
                self.assertGreater(robot.move.call_args.args[0][0], 0)
                self.assertEqual(robot.move.call_args.kwargs["approach_height"], 0.2145)
            robot.stop.assert_not_called()
            session.assert_called_once()
        self.assertLess(seen.index("photos"), seen.index("confirm"))
        self.assertLess(seen.index("plan"), seen.index("confirm"))
        self.assertEqual(observed_rounds, list(range(approved_steps + 1)))
        self.assertEqual(reviewed_rounds, list(range(1, approved_steps + 1)))

    def test_cancel_preview(self):
        self.simulate(0)

    def test_two_separate_approvals_use_one_model(self):
        self.simulate(2)

    def test_field_descent_reaches_robot_only_after_approval(self):
        self.simulate(1, field_descent=True)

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
