"""Kinova Gen3 and Robotiq position control for a supervised tabletop trial."""
import math
import time
from contextlib import ExitStack, contextmanager
from queue import Empty, Queue

REFS = (0, 340, 180, 214, 0, 310, 90)
WINDOW = 10  # 0.5 s of a 20 Hz demonstration
MAX_RAW_DEG = 8.0
MAX_STEP_DEG = 1.5
REACH_STEP_DEG = 4.0
MAX_SPEED_DPS = 2.0
MIN_SPEED_DPS = 0.5
MIN_DURATION_S = 3.0
MAX_GRIP_STEP = 0.04
WAYPOINT_SETTLE_SECONDS = 3.0
MANUAL_HANDOFF_SETTLE_SECONDS = 10.0
MAX_HANDOFF_SPEED_DPS = 0.2
APPROACH_HEIGHT_TOLERANCE_M = 0.005
FIELD_MAX_DESCENT_M = 0.012
FIELD_MIN_HEIGHT_M = 0.170
HEIGHT_RETRY_FRACTIONS = (0.50, 0.35, 0.25, 0.15, 0.08)

def height_roundoff_m(z):
    """Half a binary32 spacing, for a Kortex Pose.z rounded to nearest."""
    if abs(z) < 2.0 ** -126:
        return 2.0 ** -150  # includes zero and subnormals
    return math.ldexp(1.0, math.frexp(z)[1] - 25)


def measured_state(feedback):
    motors = feedback.interconnect.gripper_feedback.motor
    joints = feedback.actuators
    if len(joints) != 7 or len(motors) != 1:
        raise ValueError("需要 7 个关节和 1 个夹爪电机的反馈")
    components = (feedback.base, feedback.interconnect, feedback.interconnect.gripper_feedback, *joints)
    if any(p.fault_bank_a or p.fault_bank_b for p in components):
        raise RuntimeError("机械臂报告故障")
    q = [math.radians(ref + (j.position - ref + 180) % 360 - 180) for j, ref in zip(joints, REFS)]
    grip = motors[0].position / 100
    if not all(map(math.isfinite, q)) or not 0 <= grip <= 1:
        raise ValueError("关节或夹爪反馈无效")
    return [*q, grip]


def difference_deg(a, b):
    # Both arguments use the training branches, so a 2π error must be rejected.
    return max(abs(math.degrees(x - y)) for x, y in zip(a[:7], b[:7]))


def limited_grip(goal, measured):
    delta = max(-MAX_GRIP_STEP, min(MAX_GRIP_STEP, goal - measured))
    return max(0.0, min(1.0, measured + delta))


def limited_target(goal, measured, *, reach=False):
    """Shrink the entire joint displacement vector by one factor to preserve its direction."""
    distance = difference_deg(goal, measured)
    limit = REACH_STEP_DEG if reach else MAX_STEP_DEG
    scale = limit / distance if distance > limit else 1.0
    joints = [q + (t - q) * scale for t, q in zip(goal[:7], measured[:7])]
    grip = measured[-1] + (goal[-1] - measured[-1]) * scale if reach else goal[-1]
    return joints + [limited_grip(grip, measured[-1])]


def waypoint_duration(speed, distance=None):
    if not MIN_SPEED_DPS <= speed <= MAX_SPEED_DPS:
        raise ValueError(f"关节速度范围为 {MIN_SPEED_DPS}–{MAX_SPEED_DPS} °/s")
    if distance is not None:
        return max(1.0, 2.0 * distance / speed)
    return MIN_DURATION_S * MAX_SPEED_DPS / speed


def target_for(actions, measured, *, reach=False, horizon=WINDOW, complete=False):
    if horizon not in (5, 10):
        raise ValueError("动作窗口只支持 5 或 10 步")
    if not isinstance(actions, list) or len(actions) != 50 or any(
        not isinstance(a, list) or len(a) != 8 or
        not all(type(x) in (int, float) and math.isfinite(x) for x in a) for a in actions
    ):
        raise ValueError("云端动作应为 50 × 8 个有限数值")
    for step, action in enumerate(actions[:horizon], 1):
        for axis, (actual, goal) in enumerate(zip(measured[:7], action[:7]), 1):
            delta = math.degrees(goal - actual)
            if abs(delta) > MAX_RAW_DEG:
                raise ValueError(f"第{step}步 J{axis} 越界：实测 {math.degrees(actual):.2f}°，"
                                 f"预测 {math.degrees(goal):.2f}°，偏差 {delta:+.2f}°，限值 ±{MAX_RAW_DEG:g}°")
        if not -0.05 <= action[7] <= 1.05:
            raise ValueError(f"第{step}步夹爪越界：预测 {action[7]:.4f}，允许范围 [-0.05, 1.05]")
    goal = actions[horizon - 1]
    if complete:
        return [*goal[:7], max(0., min(1., goal[-1]))]
    return limited_target(goal, measured, reach=reach)


# The seven-axis Gen3 has bounded joints J2, J4 and J6. Keep the dataset's
# continuous branches for policy input and use the controller's branch on the wire.
BOUNDED_AXES = (1, 3, 5)


def waypoint_angles(pose):
    degrees = [math.degrees(q) % 360 for q in pose[:7]]
    for axis in BOUNDED_AXES:
        if degrees[axis] >= 180:
            degrees[axis] -= 360
    return degrees


def feasible_fraction(errors, invalid_position, current_deg, sent_deg):
    """A shorter point on this segment, only for a confirmed endpoint limit."""
    fraction = 1.0
    for error in errors:
        axis = error.index
        if error.error_type != invalid_position or axis not in BOUNDED_AXES:
            return None
        lo, hi = error.min_value, error.max_value
        start, goal = current_deg[axis], sent_deg[axis]
        if (not all(map(math.isfinite, (lo, hi, start, goal)))
                or not lo < hi or not lo <= start <= hi or lo <= goal <= hi
                or not math.isclose(error.error_value, goal, rel_tol=0, abs_tol=0.001)
                or abs(goal - start) > MAX_RAW_DEG):
            return None
        # Leave half the available travel on the limited joint as clearance.
        edge = hi if goal > hi else lo
        fraction = min(fraction, 0.5 * (edge - start) / (goal - start))
    return fraction if 0 < fraction < 1 else None


def check_cancel(event):
    if event is not None and event.is_set():
        raise InterruptedError("操作已取消")


class ArmInMotion(RuntimeError):
    """Transient state between a waypoint notification and stationary feedback."""


class ApproachHeightError(RuntimeError):
    """A proposed approach segment exceeds the configured height band."""


class Robot:
    def __init__(self, base, cyclic, pb, options):
        self.base, self.cyclic, self.pb, self.options = base, cyclic, pb, options

        self.last_tool_xyz = None

    def remember_tool_position(self, feedback):
        xyz = (feedback.base.tool_pose_x, feedback.base.tool_pose_y, feedback.base.tool_pose_z)
        self.last_tool_xyz = xyz if all(map(math.isfinite, xyz)) else None

    def state(self):
        feedback = self.cyclic.RefreshFeedback(options=self.options)
        state = measured_state(feedback)
        if feedback.base.active_state == self.pb.ARMSTATE_SERVOING_PLAYING_SEQUENCE:
            raise ArmInMotion("机械臂仍在执行航点")
        if feedback.base.active_state != self.pb.ARMSTATE_SERVOING_READY:
            raise RuntimeError(f"机械臂未处于可执行高层指令的静止状态 ({feedback.base.active_state})")
        if any(not math.isfinite(j.velocity) for j in feedback.actuators):
            raise ValueError("关节速度反馈无效")
        if any(abs(j.velocity) > 1 for j in feedback.actuators):
            raise ArmInMotion("机械臂仍在运动")
        self.remember_tool_position(feedback)
        return state

    def settled_state(self, target, grip_before, *, cancel=None, log=print):
        started = time.monotonic()
        deadline = started + WAYPOINT_SETTLE_SECONDS
        ready_reads = 0
        handoff_pose = None
        mode = None
        ready = self.pb.ARMSTATE_SERVOING_READY
        manual = self.pb.ARMSTATE_SERVOING_MANUALLY_CONTROLLED
        playing = self.pb.ARMSTATE_SERVOING_PLAYING_SEQUENCE
        while time.monotonic() < deadline:
            check_cancel(cancel)
            feedback = self.cyclic.RefreshFeedback(options=self.options)
            mode = feedback.base.active_state
            if mode not in (ready, manual, playing):
                raise RuntimeError(f"航点结束后机械臂状态异常 ({mode})")
            state = measured_state(feedback)
            speeds = [joint.velocity for joint in feedback.actuators]
            if not all(map(math.isfinite, speeds)):
                raise ValueError("关节速度反馈无效")
            max_speed = max(map(abs, speeds))

            if mode == manual and handoff_pose is None:
                handoff_pose = state
                deadline = started + MANUAL_HANDOFF_SETTLE_SECONDS
                log(f"正在等待机械臂从状态 9 恢复就绪（航点结束后最多 {MANUAL_HANDOFF_SETTLE_SECONDS:g} 秒）…", flush=True)
            if handoff_pose is not None and (
                mode == playing or max_speed > MAX_HANDOFF_SPEED_DPS
                or difference_deg(state, handoff_pose) > 0.2
                or abs(state[-1] - grip_before) > 0.025
                or difference_deg(state, target) > 0.8
            ):
                raise RuntimeError("航点结束后恢复就绪期间姿态或夹爪发生变化，本轮中止")

            ready_reads = ready_reads + 1 if mode == ready and max_speed <= 1 else 0
            if ready_reads == 3:
                ready_at = time.monotonic()
                if ready_at > deadline:
                    break
                check_cancel(cancel)
                elapsed = ready_at - started
                if handoff_pose is not None:
                    log(f"机械臂已恢复就绪 (7) | 航点结束后等待 {elapsed:.2f} 秒", flush=True)
                self.remember_tool_position(feedback)
                return state, elapsed > WAYPOINT_SETTLE_SECONDS
            time.sleep(0.05)
        raise TimeoutError(f"航点结束后等待 {deadline - started:g} 秒，未连续三次读到就绪且停稳的反馈（最后状态 {mode}），本轮中止")

    def stop(self):
        self.base.Stop(options=self.options)

    def tool_height(self, pose):
        angles = self.pb.JointAngles()
        for axis, value in enumerate(pose[:7]):
            angles.joint_angles.add(joint_identifier=axis, value=math.degrees(value) % 360)
        z = self.base.ComputeForwardKinematics(angles, options=self.options).z
        if not math.isfinite(z):
            raise ValueError("Kortex 返回的末端高度无效")
        return z

    def check_approach_height(self, current, target, reference, *, field_descent=False, cancel=None, log=print):
        # Check sampled positions of the proposed joint segment, not the physical clearance.
        travel_deg = difference_deg(current, target)
        divisions = max(1, math.ceil(travel_deg))
        start_z = bottom = top = self.tool_height(current)
        for step in range(1, divisions + 1):
            check_cancel(cancel)
            # Anchor interior samples at whole degrees of travel from the start.
            # Shortening a segment retains previously checked points along its prefix.
            fraction = step / travel_deg if step < divisions else 1.0
            pose = [q + fraction * (t - q) for q, t in zip(current[:7], target[:7])]
            height = self.tool_height(pose)
            bottom, top = min(bottom, height), max(top, height)
        if field_descent and bottom < FIELD_MIN_HEIGHT_M:
            raise RuntimeError(f"低于现场下限 170.0 mm，本轮中止 | 最低采样 {bottom * 1000:.4f} mm")
        lower_reference = start_z if field_descent else reference
        lower = lower_reference - (FIELD_MAX_DESCENT_M if field_descent else APPROACH_HEIGHT_TOLERANCE_M)
        upper = reference + APPROACH_HEIGHT_TOLERANCE_M
        if not math.isfinite(reference):
            raise ValueError("接近检查的起始参考高度无效")
        detail = (f"起始 {reference * 1000:.4f} mm，允许 [{lower * 1000:.4f}, {upper * 1000:.4f}] mm，"
                  f"本轮采样 [{bottom * 1000:.4f}, {top * 1000:.4f}] mm，"
                  f"从本轮起点最大下降 {(start_z - bottom) * 1000:.4f} mm")
        # Both the reference and each sampled Pose.z arrive rounded to binary32.
        lower_roundoff = height_roundoff_m(lower_reference) + height_roundoff_m(bottom)
        upper_roundoff = height_roundoff_m(reference) + height_roundoff_m(top)
        below, above = max(0.0, lower - bottom), max(0.0, top - upper)
        detail += (f"，低于下限 {below * 1e6:.6g} µm，高于上限 {above * 1e6:.6g} µm"
                   f"，舍入容差（下限 / 上限）{lower_roundoff * 1e6:.6g} / {upper_roundoff * 1e6:.6g} µm")
        if below > lower_roundoff or above > upper_roundoff:
            raise ApproachHeightError(f"蓝块接近高度越界：{detail}")
        log(f"接近高度检查通过 | {detail}", flush=True)

    def shorter_approach(self, current, target, reference, trajectory, expires, field_descent, cancel, log):
        point = trajectory.waypoints[0].angular_waypoint
        last_reason = "所有候选均低于 0.15° 运动门槛"
        for fraction in HEIGHT_RETRY_FRACTIONS:
            check_cancel(cancel)
            if time.monotonic() >= expires:
                raise TimeoutError("高度复检时观测已过期")
            candidate = [q + fraction * (t - q) for q, t in zip(current[:7], target[:7])] + [current[-1]]
            if difference_deg(current, candidate) <= 0.15:
                break
            try:
                self.check_approach_height(current, candidate, reference, field_descent=field_descent,
                                           cancel=cancel, log=log)
            except ApproachHeightError as exc:
                last_reason = str(exc)
                log(f"{fraction:.0%} 候选未通过 | {exc}", flush=True)
                continue
            point.angles[:] = waypoint_angles(candidate)
            check_cancel(cancel)
            if time.monotonic() >= expires:
                raise TimeoutError("Kortex 复检前观测已过期")
            report = self.base.ValidateWaypointList(trajectory, options=self.options)
            errors = report.trajectory_error_report.trajectory_error_elements
            if not errors:
                log(f"候选已缩短至 {fraction:.0%}，通过高度与 Kortex 两项复检", flush=True)
                return candidate
            if any(e.error_type != self.pb.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_POSITION for e in errors):
                raise RuntimeError(f"Kortex 拒绝缩短航点，停止复检：{report.trajectory_error_report}")
            last_reason = str(report.trajectory_error_report)
            log(f"Kortex 拒绝 {fraction:.0%} 候选 | {last_reason}", flush=True)
        raise ApproachHeightError(f"没有可执行的缩短航点 | {last_reason}")

    def wait_after_gripper(self, pose, goal, *, cancel=None, log=print):
        deadline = time.monotonic() + MANUAL_HANDOFF_SETTLE_SECONDS
        ready = self.pb.ARMSTATE_SERVOING_READY
        manual = self.pb.ARMSTATE_SERVOING_MANUALLY_CONTROLLED
        first_grip = last_grip = pose[-1]
        grip_low, grip_high = sorted((first_grip, goal))
        mode = None
        ready_reads = 0
        log("正在等待夹爪动作完成、控制器恢复就绪…", flush=True)
        while time.monotonic() < deadline:
            check_cancel(cancel)
            feedback = self.cyclic.RefreshFeedback(options=self.options)
            mode = feedback.base.active_state
            if mode not in (ready, manual):
                raise RuntimeError(f"夹爪动作后机械臂状态异常 ({mode})")
            state = measured_state(feedback)
            if difference_deg(state, pose) > 0.2 or any(
                not math.isfinite(j.velocity) or abs(j.velocity) > MAX_HANDOFF_SPEED_DPS
                for j in feedback.actuators
            ):
                raise RuntimeError("夹爪动作后检测到机械臂姿态变化，本轮中止")
            grip = state[-1]
            if not grip_low - 0.01 <= grip <= grip_high + 0.01:
                raise RuntimeError(f"夹爪实际位置超出本轮指令范围（实测 {grip:.2%}）")
            responded = abs(grip - first_grip) >= 0.005 or abs(grip - goal) <= 0.005
            settled = abs(grip - last_grip) <= 0.002
            ready_reads = ready_reads + 1 if mode == ready and responded and settled else 0
            last_grip = grip
            if ready_reads == 3 and time.monotonic() <= deadline:
                check_cancel(cancel)
                log(f"夹爪已停稳，控制器已就绪 (7) | 实测 {grip:.2%} | 目标 {goal:.2%}", flush=True)
                return
            time.sleep(0.05)
        raise TimeoutError(f"夹爪动作后未确认停稳就绪（最后状态 {mode}，实测 {last_grip:.2%}，目标 {goal:.2%}）")

    def execute_validated(self, trajectory, duration, expires, cancel, log):
        events = Queue()

        def on_action(n):
            if (n.handle.action_type == self.pb.EXECUTE_WAYPOINT_LIST
                    and n.action_event in (self.pb.ACTION_END, self.pb.ACTION_ABORT)):
                events.put(n)

        handle = self.base.OnNotificationActionTopic(on_action, self.pb.NotificationOptions(), options=self.options)
        try:
            if time.monotonic() >= expires:
                raise TimeoutError("预测已过期")
            check_cancel(cancel)
            self.base.ExecuteWaypointTrajectory(trajectory, options=self.options)
            log("航点已下发给 Kortex", flush=True)
            until = time.monotonic() + duration + 4
            while True:
                check_cancel(cancel)
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("等待 Kortex 航点结束超时")
                try:
                    event = events.get(timeout=min(0.1, remaining))
                    break
                except Empty:
                    continue
            if event.action_event != self.pb.ACTION_END:
                raise RuntimeError(f"Kortex 中止了航点\n{event}")
            log("已收到 Kortex 航点结束通知", flush=True)
        finally:
            self.base.Unsubscribe(handle, options=self.options)

    def complete_joint_trajectory(self, current, target, speed, reference, field_descent, expires, cancel, log):
        """Time-scale the full joint segment. Preflight the whole list before dispatch."""
        trajectory = self.pb.WaypointList()
        distance = difference_deg(current, target)
        segments = max(1, math.ceil(distance)) if field_descent else 1
        previous = current
        duration = 0.0
        for step in range(1, segments + 1):
            check_cancel(cancel)
            if time.monotonic() >= expires:
                raise TimeoutError("完整动作校验前观测已过期")
            ratio = step / segments
            pose = target if step == segments else [q + ratio * (t - q) for q, t in zip(current[:7], target[:7])]
            if reference is not None:
                self.check_approach_height(previous, pose, reference, field_descent=field_descent,
                                           cancel=cancel, log=log)
            point = trajectory.waypoints.add().angular_waypoint
            point.angles.extend(waypoint_angles(pose))
            point.maximum_velocities.extend([speed] * 7)
            point.duration = waypoint_duration(speed, difference_deg(previous, pose))
            duration += point.duration
            previous = pose
        check_cancel(cancel)
        report = self.base.ValidateWaypointList(trajectory, options=self.options)
        if report.trajectory_error_report.trajectory_error_elements:
            raise RuntimeError(f"Kortex 拒绝完整动作，整条轨迹未执行\n{report.trajectory_error_report}")
        return trajectory, duration

    def move_complete(self, target, origin, expires, speed, reference, *, cancel=None, log=print):
        current = self.state()
        start_xyz = self.last_tool_xyz
        if difference_deg(current, origin) > 0.75 or abs(current[-1] - origin[-1]) > 0.04:
            raise ValueError("推理期间实测姿态发生变化")
        distance = difference_deg(current, target)
        if distance > MAX_RAW_DEG:
            raise ValueError(f"原目标与最新状态相差 {distance:.2f}°，超过 {MAX_RAW_DEG:g}°")
        # The floor also applies to stationary gripper commands.
        if self.tool_height(current) < FIELD_MIN_HEIGHT_M:
            raise RuntimeError("当前末端低于现场下限 170 mm，停止")
        if time.monotonic() >= expires:
            raise TimeoutError("观测已过期")
        check_cancel(cancel)
        if distance > 0.15:
            trajectory, duration = self.complete_joint_trajectory(current, target, speed, reference, True,
                                                                  expires, cancel, log)
            checked = self.state()
            if difference_deg(checked, current) > 0.15 or abs(checked[-1] - current[-1]) > 0.01:
                raise RuntimeError("完整轨迹校验期间起点变化，请重新观察")
            log(f"原目标位移 {distance:.3f}°，完整轨迹 {len(trajectory.waypoints)} 个航点，"
                f"时长 {duration:.2f} 秒", flush=True)
            self.execute_validated(trajectory, duration, expires, cancel, log)
            current, late = self.settled_state(target, current[-1], cancel=cancel, log=log)
            error = difference_deg(current, target)
            if error > 0.8:
                raise RuntimeError(f"完整动作未到位，最大目标误差 {error:.2f}°")
            if start_xyz is not None and self.last_tool_xyz is not None:
                dx, dy, dz = [1000 * (b - a) for a, b in zip(start_xyz, self.last_tool_xyz)]
                log(f"原目标到位 | 误差 {error:.3f}° | 实测 X {dx:+.2f}、Y {dy:+.2f}、Z {dz:+.2f} mm", flush=True)
            if late:
                log("就绪恢复较慢，重新观察后更新夹爪目标", flush=True)
                return current
        if self.last_tool_xyz is not None and self.last_tool_xyz[2] < FIELD_MIN_HEIGHT_M:
            raise RuntimeError("实测末端低于现场下限 170 mm，停止")
        # Small gripper increments cover the entire requested travel. Stop pushing on a stall.
        goal = target[-1]
        for _ in range(26):
            if abs(goal - current[-1]) <= 0.01:
                return current
            check_cancel(cancel)
            before = current[-1]
            step = limited_grip(goal, before)
            command = self.pb.GripperCommand(mode=self.pb.GRIPPER_POSITION)
            command.gripper.finger.add(finger_identifier=1, value=step)
            self.base.SendGripperCommand(command, options=self.options)
            self.wait_after_gripper(current, step, cancel=cancel, log=log)
            current = self.state()
            if difference_deg(current, target) > 0.8:
                raise RuntimeError("夹爪执行期间关节偏离目标")
            if abs(current[-1] - step) > 0.01:
                log("夹爪已停稳但未到达分段目标，停止继续加压，重新观察", flush=True)
                return current
        if abs(goal - current[-1]) > 0.01:
            raise RuntimeError("夹爪未到达完整目标")
        return current

    def move(self, target, origin, expires, speed=MAX_SPEED_DPS, *, reach=False, cancel=None, log=print,
             approach_height=None, field_descent=False):
        current = self.state()
        start_xyz = self.last_tool_xyz
        if difference_deg(current, origin) > 0.75 or abs(current[-1] - origin[-1]) > 0.04:
            raise ValueError("推理期间实测姿态发生变化")
        target = limited_target(target, current, reach=reach)
        distance = difference_deg(current, target)
        trajectory = self.pb.WaypointList()
        point = trajectory.waypoints.add().angular_waypoint
        point.angles.extend(waypoint_angles(target))
        point.maximum_velocities.extend([speed] * 7)
        point.duration = waypoint_duration(speed, distance if reach else None)
        shortened = False
        if distance > 0.15:
            report = self.base.ValidateWaypointList(trajectory, options=self.options)
            errors = report.trajectory_error_report.trajectory_error_elements
            if errors:
                fraction = feasible_fraction(errors, self.pb.TRAJECTORY_ERROR_TYPE_INVALID_JOINT_POSITION,
                                             waypoint_angles(current), list(point.angles))
                if fraction is None or distance * fraction <= 0.15:
                    raise RuntimeError(f"Kortex 拒绝航点（最大位移 {distance:.2f}°，速度上限 {speed:g}°/s，"
                                       f"时长 {point.duration:.2f}s）\n{report.trajectory_error_report}")
                log(f"Kortex 目标位置超限，原目标未下发；按 {fraction:.1%} 缩短整段后重新校验。"
                    f"\n{report.trajectory_error_report}", flush=True)
                shortened = True
                target = [q + fraction * (t - q) for q, t in zip(current[:7], target[:7])] + [current[-1]]
                distance = difference_deg(current, target)
                point.angles[:] = waypoint_angles(target)
                # Keep the original duration: this correction only slows the segment.
                check_cancel(cancel)
                if time.monotonic() >= expires:
                    raise TimeoutError("重新校验前预测已过期")
                retry = self.base.ValidateWaypointList(trajectory, options=self.options)
                if retry.trajectory_error_report.trajectory_error_elements:
                    raise RuntimeError(f"Kortex 拒绝缩短后的航点\n{retry.trajectory_error_report}")
            if approach_height is not None:
                try:
                    self.check_approach_height(current, target, approach_height, field_descent=field_descent,
                                               cancel=cancel, log=log)
                except ApproachHeightError as exc:
                    log(f"当前候选未通过高度检查 | {exc}", flush=True)
                    target = self.shorter_approach(current, target, approach_height, trajectory, expires,
                                                   field_descent, cancel, log)
                    distance = difference_deg(current, target)
                    shortened = True
            self.execute_validated(trajectory, point.duration, expires, cancel, log)
        elif time.monotonic() >= expires:
            raise TimeoutError("预测已过期")
        settled_late = False
        if distance > 0.15:
            current, settled_late = self.settled_state(target, current[-1], cancel=cancel, log=log)
        else:
            current = self.state()
        if difference_deg(current, target) > 0.8:
            raise RuntimeError("实测关节未到达本轮航点")
        log(f"到位反馈 | 最大实测关节位移 {difference_deg(origin, current):.2f}° | "
              f"目标误差 {difference_deg(current, target):.2f}°", flush=True)
        if start_xyz is not None and self.last_tool_xyz is not None:
            dx, dy, dz = [(end - start) * 1000 for start, end in zip(start_xyz, self.last_tool_xyz)]
            log(f"末端实测位移（基座系）| X {dx:+.2f} mm，Y {dy:+.2f} mm，Z {dz:+.2f} mm，"
                f"水平移动 {math.hypot(dx, dy):.2f} mm", flush=True)
        if shortened:
            log("仅完成缩短航点，本轮夹爪跳过，下一轮重新观察。", flush=True)
            return
        if settled_late:
            log("就绪恢复较慢，本轮夹爪目标已丢弃；下一轮重新取图后再预测", flush=True)
            return
        if approach_height is not None:
            log("蓝块接近检查：夹爪保持当前位置。", flush=True)
            return
        grip_target = limited_grip(target[-1], current[-1])
        send_grip = abs(current[-1] - grip_target) > 0.01
        log(f"夹爪 | 实测 {current[-1]:.2%} | 受限目标 {grip_target:.2%} | "
              f"{'请求下发' if send_grip else '差值未过门槛'}", flush=True)
        if send_grip:
            command = self.pb.GripperCommand(mode=self.pb.GRIPPER_POSITION)
            finger = command.gripper.finger.add()
            finger.finger_identifier, finger.value = 1, grip_target
            check_cancel(cancel)
            if time.monotonic() >= expires:
                log("夹爪目标已过期，本轮跳过，等待重新观察。", flush=True)
                return
            self.base.SendGripperCommand(command, options=self.options)
            self.wait_after_gripper(current, grip_target, cancel=cancel, log=log)


@contextmanager
def connect(ip, username, password):
    from kortex_api.RouterClient import RouterClient, RouterClientSendOptions
    from kortex_api.SessionManager import SessionManager
    from kortex_api.TCPTransport import TCPTransport
    from kortex_api.autogen.client_stubs.BaseClientRpc import BaseClient
    from kortex_api.autogen.client_stubs.BaseCyclicClientRpc import BaseCyclicClient
    from kortex_api.autogen.messages import Base_pb2, Session_pb2

    with ExitStack() as stack:
        transport = TCPTransport()
        router = RouterClient(transport, lambda _: None)
        options = RouterClientSendOptions()
        options.timeout_ms = 2000
        transport.sock.settimeout(5)
        transport.connect(ip, 10000)
        stack.callback(transport.disconnect)
        transport.sock.settimeout(None)
        manager = SessionManager(router)
        info = Session_pb2.CreateSessionInfo(username=username, password=password,
                                             session_inactivity_timeout=60000, connection_inactivity_timeout=10000)
        try:
            manager.CreateSession(info, options=options)
        finally:
            info.ClearField("password")
        stack.callback(manager.CloseSession, options=options)
        yield Robot(BaseClient(router), BaseCyclicClient(router), Base_pb2, options)
