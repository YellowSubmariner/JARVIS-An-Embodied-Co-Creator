"""Regression tests for stale predictions, target units, aborts and dry runs."""
import math
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from blue_replay import compare_episode, windows
from pi05_arm.__main__ import run
from pi05_arm.robot import ArmInMotion, measured_state, target_for, waypoint_duration, Robot

STATE = [math.radians(x) for x in (0, 340, 180, 214, 0, 310, 90)] + [0.3]


def actions():
    return [STATE.copy() for _ in range(50)]


class TrialTest(unittest.TestCase):
    def test_gripper_only_command_expiring_after_feedback_is_skipped(self):
        robot = Robot(Mock(), None, Mock(), object())
        robot.state = Mock(return_value=STATE)
        target = STATE.copy()
        target[-1] += 0.03
        with patch("pi05_arm.robot.time.monotonic", side_effect=[0.9, 1.01]):
            robot.move(target, STATE, 1, log=Mock())
        robot.base.SendGripperCommand.assert_not_called()
        robot.base.ExecuteWaypointTrajectory.assert_not_called()

    def test_local_check_does_not_connect_to_policy_or_move(self):
        from contextlib import nullcontext
        from pi05_arm.__main__ import main
        robot = Mock()
        robot.settled_state.return_value = STATE
        with patch("sys.argv", ["jarvis-arm", "--local-check"]), \
             patch.dict("os.environ", {"JARVIS_KORTEX_PASSWORD": "fixture"}), \
             patch("pi05_arm.__main__.connect", return_value=nullcontext(robot)), \
             patch("pi05_arm.__main__.policy_session") as policy, \
             patch("pi05_arm.cameras.cameras", return_value=nullcontext(())), \
             patch("pi05_arm.cameras.observe") as observe:
            self.assertEqual(main(), 0)
        policy.assert_not_called()
        observe.assert_called_once()
        robot.move.assert_not_called()
        robot.stop.assert_not_called()

    def test_circular_feedback_and_gripper(self):
        part = dict(fault_bank_a=0, fault_bank_b=0)
        grip = SimpleNamespace(**part, motor=[SimpleNamespace(position=30)])
        f = SimpleNamespace(base=SimpleNamespace(**part), interconnect=SimpleNamespace(**part, gripper_feedback=grip),
                            actuators=[SimpleNamespace(position=x, **part) for x in (359, 1, 180, 214, 0, 310, 90)])
        state = measured_state(f)
        self.assertAlmostEqual(math.degrees(state[0]), -1)
        self.assertAlmostEqual(math.degrees(state[1]), 361)
        self.assertAlmostEqual(state[-1], 0.3)
        grip.fault_bank_b = 1
        with self.assertRaises(RuntimeError):
            measured_state(f)

    def test_reject_bad_prefix_and_malformed_chunk(self):
        for value in [math.nan, STATE[0] + math.tau, math.radians(9)]:
            chunk = actions()
            chunk[3][0] = value
            with self.assertRaises(ValueError):
                target_for(chunk, STATE)
        with self.assertRaises(ValueError):
            target_for(actions()[:49], STATE)

    def test_short_horizon_and_grip_rate(self):
        chunk = actions()
        chunk[9][0], chunk[9][1], chunk[9][-1] = math.radians(6), STATE[1] - math.radians(4), 1.01
        target = target_for(chunk, STATE)
        self.assertAlmostEqual(math.degrees(target[0]), 1.5)
        self.assertAlmostEqual(math.degrees(target[1] - STATE[1]), -1.0)
        self.assertAlmostEqual(target[-1], 0.34)

    def test_replay_uses_tenth_label_in_the_same_episode(self):
        rows = []
        for i in range(22):
            goal = STATE.copy()
            if i == 14:
                goal[1] += math.radians(4)
            if i == 18:
                goal[-1] += 0.2
            rows.append(dict(frame_index=i, action=goal, **{"observation.state": STATE}))
        result = windows(rows[::-1])
        self.assertEqual([r["frame_index"] for _, r, _ in result], [0, 5, 9])
        self.assertEqual(result[1][2], rows[14]["action"])
        with self.assertRaisesRegex(ValueError, "缺帧"):
            windows(rows[:4] + rows[5:])

    def test_window_checks_prefix_and_chooses_matching_endpoint(self):
        chunk = actions()
        chunk[4][0] = math.radians(0.7)
        chunk[5][1] += math.radians(9)
        self.assertAlmostEqual(math.degrees(target_for(chunk, STATE, horizon=5)[0]), 0.7)
        with self.assertRaisesRegex(ValueError, "第6步 J2"):
            target_for(chunk, STATE)
        chunk[2][7] = 1.08
        with self.assertRaisesRegex(ValueError, "第3步夹爪"):
            target_for(chunk, STATE, horizon=5)
        chunk[49][0] = math.nan
        with self.assertRaises(ValueError):
            target_for(chunk, STATE, horizon=5)

    def test_paired_denominator_and_grip_timing(self):
        rows = []
        for i in range(26):
            state = STATE.copy()
            state[-1] += 0.2 if i >= 13 else 0
            goal = state.copy()
            if i == 12:
                goal[-1] += 0.2
            rows.append(dict(frame_index=i, episode_index=0, **{"observation.state":state, "action":goal}))
        def predict(row):
            frame = row["frame_index"]
            chunk = actions()
            chunk[7][1] += math.radians(12)
            for idx, action in enumerate(chunk):
                if frame + idx + 1 >= 15:
                    action[-1] += 0.2
            return chunk
        model = Mock(side_effect=predict)
        records = []
        stats = compare_episode(rows, model, lambda **r: records.append(r))
        self.assertEqual(model.call_count, 17)
        self.assertEqual(stats[5]["paired"], stats[10]["paired"])
        self.assertEqual(stats[5]["model_joint"], 0)
        self.assertEqual(stats[10]["model_joint"], 17)
        eps = [r for r in records if r["kind"] == "episode"]
        self.assertEqual([r["all_labels"]["windows"] for r in eps], [22, 17])
        self.assertEqual([r["onset_error_ms"] for r in eps], [100, 100])

    def test_duration_and_speed_range(self):
        for speed, duration in [(2, 3), (1, 6), (0.5, 12)]:
            self.assertEqual(waypoint_duration(speed), duration)
        for speed in [0.4, 2.1, math.nan, math.inf]:
            with self.assertRaises(ValueError):
                waypoint_duration(speed)

    def test_reach_displacement_and_duration(self):
        chunk = actions()
        chunk[9][0] = math.radians(6)
        chunk[9][1] -= math.radians(3)
        goal = target_for(chunk, STATE, reach=True)
        self.assertAlmostEqual(math.degrees(goal[0]), 4)
        self.assertAlmostEqual(math.degrees(goal[1] - STATE[1]), -2)
        self.assertEqual(waypoint_duration(1, 4), 8)
        chunk[9][0], chunk[9][1] = math.radians(0.2), STATE[1]
        self.assertAlmostEqual(math.degrees(target_for(chunk, STATE, reach=True)[0]), 0.2)
        self.assertEqual(waypoint_duration(1, 0.2), 1)
        chunk[3][1] -= math.radians(9)
        with self.assertRaises(ValueError):
            target_for(chunk, STATE, reach=True)

    @patch("builtins.input", return_value="执行")
    @patch("pi05_arm.cameras.observe")
    def test_preview_execution_uses_fresh_observation(self, observe, _input):
        robot = Mock()
        observe.side_effect = lambda *_: ({"state": STATE.copy()}, time.monotonic())
        first, second = actions(), actions()
        first[9][0], second[9][0] = math.radians(-4), math.radians(6)
        predict = Mock(side_effect=[first, second])
        run("拿起蓝色方块", robot, (), predict, True, 1, 1, reach=True, preview_first=True)
        self.assertEqual(observe.call_count, 2)
        self.assertEqual([args.args[1] for args in predict.call_args_list], [0, 1])
        robot.move.assert_called_once()
        self.assertAlmostEqual(math.degrees(robot.move.call_args.args[0][0]), 4)
        self.assertTrue(robot.move.call_args.kwargs["reach"])

    @patch("builtins.input", return_value="")
    @patch("pi05_arm.cameras.observe")
    def test_preview_cancel(self, observe, _input):
        robot = Mock()
        observe.return_value = ({"state": STATE.copy()}, time.monotonic())
        run("拿起蓝色方块", robot, (), Mock(return_value=actions()), True, 1, preview_first=True)
        robot.move.assert_not_called()

    @patch("pi05_arm.cameras.observe")
    def test_preview_and_stale_response_never_move(self, observe):
        robot = Mock()
        observe.return_value = ({"state": STATE}, time.monotonic() - 5)
        predict = Mock(return_value=actions())
        run("拿起蓝色方块", robot, (), predict, False, 2)
        with self.assertRaises(TimeoutError):
            run("拿起蓝色方块", robot, (), predict, True, 2)
        robot.move.assert_not_called()
        robot.stop.assert_not_called()

    @patch("pi05_arm.cameras.observe")
    def test_new_observation_after_every_target_and_stop_on_error(self, observe):
        robot = Mock()
        observe.side_effect = lambda *_: ({"state": STATE}, time.monotonic())
        predict = Mock(side_effect=[actions(), actions(), ConnectionError()])
        with self.assertRaises(ConnectionError):
            run("拿起蓝色方块", robot, (), predict, True, 2)
        self.assertEqual(observe.call_count, 3)
        robot.move.assert_called_once()
        robot.stop.assert_called_once()


try:
    from kortex_api.autogen.messages import Base_pb2 as B
except ImportError:
    B = None


@unittest.skipIf(B is None, "requires the team's Kortex SDK")
class KortexTest(unittest.TestCase):
    def exercise(self, event):
        base = Mock()
        base.ValidateWaypointList.return_value = B.WaypointValidationReport()
        robot = Robot(base, None, B, object())
        target = STATE.copy()
        target[0], target[-1] = math.radians(-1.5), 0.4
        # The arm drifted +0.4° since observation. The actual command may only move
        # 1.5° from its latest feedback. Grip must also use the post-waypoint reading.
        current = STATE.copy()
        current[0] = math.radians(0.4)
        arrived = STATE.copy()
        arrived[0], arrived[-1] = math.radians(-1.1), 0.28
        robot.state = Mock(side_effect=[current, ArmInMotion(), arrived, arrived, arrived])

        def subscribe(callback, *_args, **_kwargs):
            self.notify = callback
            return 42

        def execute(trajectory, **_kwargs):
            self.assertAlmostEqual(trajectory.waypoints[0].angular_waypoint.angles[0], 358.9, places=4)
            self.assertEqual(list(trajectory.waypoints[0].angular_waypoint.maximum_velocities), [1] * 7)
            self.assertEqual(trajectory.waypoints[0].angular_waypoint.duration, 6)
            n = B.ActionNotification(action_event=event)
            n.handle.action_type = B.EXECUTE_WAYPOINT_LIST
            self.notify(n)

        base.OnNotificationActionTopic.side_effect = subscribe
        base.ExecuteWaypointTrajectory.side_effect = execute
        if event == B.ACTION_ABORT:
            with self.assertRaises(RuntimeError):
                robot.move(target, STATE, time.monotonic() + 3, speed=1)
            base.SendGripperCommand.assert_not_called()
        else:
            robot.move(target, STATE, time.monotonic() + 3, speed=1)
            cmd = base.SendGripperCommand.call_args.args[0]
            self.assertEqual(cmd.mode, B.GRIPPER_POSITION)
            self.assertAlmostEqual(cmd.gripper.finger[0].value, 0.32)
        base.Unsubscribe.assert_called_once()

    def test_controller_rejection_never_dispatches(self):
        base = Mock()
        report = B.WaypointValidationReport()
        report.trajectory_error_report.trajectory_error_elements.add(
            error_type=B.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_SPEED)
        base.ValidateWaypointList.return_value = report
        robot = Robot(base, None, B, object())
        robot.state = Mock(return_value=STATE)
        target = STATE.copy()
        target[0] = math.radians(1)
        with self.assertRaisesRegex(RuntimeError, "INVALID_JOINT_SPEED"):
            robot.move(target, STATE, time.monotonic() + 3)
        base.ExecuteWaypointTrajectory.assert_not_called()
        base.SendGripperCommand.assert_not_called()
        point = base.ValidateWaypointList.call_args.args[0].waypoints[0].angular_waypoint
        self.assertEqual(list(point.maximum_velocities), [2] * 7)
        self.assertEqual(point.duration, 3)

    @patch("pi05_arm.robot.time.sleep")
    @patch("pi05_arm.robot.time.monotonic", side_effect=[0, 0, 0.1, 0.2, 1.6])
    def test_transient_ready_does_not_complete_settling(self, _clock, _sleep):
        robot = Robot(Mock(), None, B, object())
        robot.state = Mock(side_effect=[STATE, ArmInMotion(), STATE])
        with self.assertRaises(TimeoutError):
            robot.settled_state()

    def test_reach_wire_limit_after_drift(self):
        base = Mock()
        report = B.WaypointValidationReport()
        report.trajectory_error_report.trajectory_error_elements.add(error_type=B.TRAJECTORY_ERROR_TYPE_INVALID_DURATION)
        base.ValidateWaypointList.return_value = report
        robot = Robot(base, None, B, object())
        current, target = STATE.copy(), STATE.copy()
        current[0], target[0] = math.radians(-0.4), math.radians(4)
        robot.state = Mock(return_value=current)
        with self.assertRaisesRegex(RuntimeError, "INVALID_DURATION"):
            robot.move(target, STATE, time.monotonic() + 3, speed=1, reach=True)
        point = base.ValidateWaypointList.call_args.args[0].waypoints[0].angular_waypoint
        self.assertAlmostEqual(point.angles[0], 3.6, places=5)
        self.assertEqual(point.duration, 8)
        self.assertEqual(list(point.maximum_velocities), [1] * 7)
        base.ExecuteWaypointTrajectory.assert_not_called()

    def test_signed_limit_revalidates_and_only_executes_accepted_point(self):
        base = Mock()
        robot = Robot(base, None, B, object())
        current = STATE.copy()
        current[3] = math.radians(214.0)  # -146°, a synthetic in-range starting pose
        target = current.copy()
        target[3], target[-1] = math.radians(211.81078), 0.34
        expected = (math.degrees(current[3]) - 360 - 147.8231) / 2
        arrived = current.copy()
        arrived[3], arrived[-1] = math.radians(expected + 360), 0.28
        robot.state = Mock(side_effect=[current, arrived, arrived, arrived])
        inspected = []

        def validate(traj, **_):
            point = traj.waypoints[0].angular_waypoint
            inspected.append((point.angles[3], point.duration))
            report = B.WaypointValidationReport()
            if len(inspected) == 1:
                report.trajectory_error_report.trajectory_error_elements.add(
                    error_type=B.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_POSITION, index=3,
                    error_value=point.angles[3], min_value=-147.8231, max_value=147.8231)
            return report

        def subscribe(callback, *_args, **_kwargs):
            self.notify = callback
            return 42

        def execute(traj, **_):
            self.assertAlmostEqual(traj.waypoints[0].angular_waypoint.angles[3], expected, places=4)
            event = B.ActionNotification(action_event=B.ACTION_END)
            event.handle.action_type = B.EXECUTE_WAYPOINT_LIST
            self.notify(event)

        base.ValidateWaypointList.side_effect = validate
        base.OnNotificationActionTopic.side_effect = subscribe
        base.ExecuteWaypointTrajectory.side_effect = execute
        robot.move(target, current, time.monotonic()+3, speed=1, reach=True)
        self.assertEqual(len(inspected), 2)
        self.assertAlmostEqual(inspected[0][0], -148.18922, places=4)
        self.assertAlmostEqual(inspected[1][0], expected, places=4)
        self.assertEqual(inspected[0][1], inspected[1][1])
        base.ExecuteWaypointTrajectory.assert_called_once()
        base.SendGripperCommand.assert_not_called()

    def test_second_validation_failure_never_executes(self):
        base = Mock()
        robot = Robot(base, None, B, object())
        current = STATE.copy()
        current[3] = math.radians(214)
        target = current.copy()
        target[3] = math.radians(211.81078)
        robot.state = Mock(return_value=current)
        report = B.WaypointValidationReport()
        report.trajectory_error_report.trajectory_error_elements.add(
            error_type=B.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_POSITION, index=3,
            error_value=-148.18922, min_value=-147.8231, max_value=147.8231)
        base.ValidateWaypointList.return_value = report
        with self.assertRaisesRegex(RuntimeError, "拒绝缩短后的航点"):
            robot.move(target, current, time.monotonic() + 3, speed=1, reach=True)
        self.assertEqual(base.ValidateWaypointList.call_count, 2)
        base.ExecuteWaypointTrajectory.assert_not_called()
        base.SendGripperCommand.assert_not_called()

    def test_limit_correction_fails_closed(self):
        from pi05_arm.robot import feasible_fraction
        code = B.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_POSITION
        e = B.TrajectoryErrorElement(error_type=code, index=3, min_value=-147.8231,
                                    max_value=147.8231, error_value=-148.18922)
        target = [0, 0, 0, -148.18922, 0, 0, 0]
        start = [0, 0, 0, -146, 0, 0, 0]
        self.assertIsNone(feasible_fraction([e], code, target, target))
        e.error_value = 211.81078
        self.assertIsNone(feasible_fraction([e], code, start, target))
        e.error_value = target[3]
        mixed = [e, B.TrajectoryErrorElement(error_type=B.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_SPEED)]
        self.assertIsNone(feasible_fraction(mixed, code, start, target))

    def test_kortex_endpoint_and_grip(self):
        self.exercise(B.ACTION_END)

    def test_aborted_waypoint_skips_grip(self):
        self.exercise(B.ACTION_ABORT)
