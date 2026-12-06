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

    def simulate(self, approve):
        config = desktop.defaults()
        config.update(server="test", identity="")
        cancel, accepted = threading.Event(), threading.Event()
        robot = Mock()
        state = [0.] * 8
        outputs = [[state[:] for _ in range(50)] for _ in range(2)]
        outputs[0][9][0] = -0.02
        outputs[1][9][0] = 0.02
        predict = Mock(side_effect=outputs)
        seen = []
        def post(kind, value):
            seen.append(kind)
            if kind == "confirm":
                robot.move.assert_not_called()
                if approve:
                    accepted.set()
                else:
                    cancel.set()

        with patch.object(desktop, "policy_session", return_value=nullcontext(predict)) as session, \
             patch.object(desktop, "cameras", return_value=nullcontext(())), \
             patch.object(desktop, "connect", return_value=nullcontext(robot)), \
             patch.object(desktop, "thumbnails", return_value=[]), \
             patch("pi05_arm.cameras.observe", side_effect=lambda *_: ({"state":state}, time.monotonic())):
            args = (config, "拿起蓝色方块", "dummy", 1, cancel, accepted, post)
            if approve:
                desktop.trial(*args)
                robot.move.assert_called_once()
                self.assertGreater(robot.move.call_args.args[0][0], 0)
                robot.stop.assert_called_once()
            else:
                with self.assertRaises(InterruptedError):
                    desktop.trial(*args)
                robot.move.assert_not_called()
            session.assert_called_once()
        self.assertLess(seen.index("photos"), seen.index("confirm"))
        self.assertLess(seen.index("plan"), seen.index("confirm"))

    def test_cancel_preview(self):
        self.simulate(False)

    def test_approve_reobserves_and_uses_one_model(self):
        self.simulate(True)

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
