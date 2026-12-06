"""Capture a supervised hover pose and validate a horizontal approach without movement."""

import getpass
import json
import math
import os
from pathlib import Path

from . import windows_credentials
from .robot import REACH_STEP_DEG, connect, difference_deg

XYZ = ("x", "y", "z")
ROTATION = ("theta_x", "theta_y", "theta_z")
MAX_PREVIEW_STEP_M = 0.010


def horizontal_candidate(pb, current, target):
    if any(type(target[key]) not in (int, float) or not math.isfinite(target[key])
           for key in XYZ + ROTATION):
        raise ValueError("示教点位姿无效")
    if abs(current.z - target["z"]) > 0.005:
        raise ValueError("当前高度和示教点相差超过 5 mm，请现场核对安全接近姿态")
    if any(abs((getattr(current, key) - target[key] + 180) % 360 - 180) > 5 for key in ROTATION):
        raise ValueError("当前夹爪朝向与示教点不同，请现场核对姿态")
    dx, dy = target["x"] - current.x, target["y"] - current.y
    distance = math.hypot(dx, dy)
    candidate = pb.Pose()
    candidate.CopyFrom(current)
    if distance:
        scale = min(1.0, MAX_PREVIEW_STEP_M / distance)
        candidate.x += dx * scale
        candidate.y += dy * scale
    return candidate, distance


def preview(device, current, measured, reference):
    pb, base, options = device.pb, device.base, device.options
    candidate, distance = horizontal_candidate(pb, current, reference)
    report = {"起点(mm)": [round(getattr(current, axis) * 1000, 2) for axis in XYZ],
              "候选末端(mm)": [round(getattr(candidate, axis) * 1000, 2) for axis in XYZ],
              "距示教点水平距离(mm)": round(distance * 1000, 2)}
    if distance <= 0.001:
        report["状态"] = "已在示教点水平位置附近"
        return report

    ik = pb.IKData()
    ik.cartesian_pose.CopyFrom(candidate)
    ik.guess.CopyFrom(measured)
    solution = base.ComputeInverseKinematics(ik, options=options)
    if len(solution.joint_angles) != 7 or len(measured.joint_angles) != 7:
        raise ValueError("逆解关节数量不匹配")
    ordered = pb.JointAngles()
    delta = []
    for old, new in zip(measured.joint_angles, solution.joint_angles):
        if not math.isfinite(new.value):
            raise ValueError("逆解包含无效关节角")
        ordered.joint_angles.add(joint_identifier=old.joint_identifier, value=new.value % 360)
        delta.append(abs((new.value - old.value + 180) % 360 - 180))
    endpoint = base.ComputeForwardKinematics(ordered, options=options)
    error = math.dist((endpoint.x, endpoint.y, endpoint.z), (candidate.x, candidate.y, candidate.z))
    if not math.isfinite(error) or error > 0.001 or max(delta) > REACH_STEP_DEG:
        raise RuntimeError(f"定高候选逆解未通过：末端误差 {error * 1000:.2f} mm，最大关节变化 {max(delta):.2f}°")

    trajectory = pb.WaypointList()
    point = trajectory.waypoints.add().cartesian_waypoint
    point.reference_frame = pb.CARTESIAN_REFERENCE_FRAME_BASE
    point.pose.CopyFrom(candidate)
    point.maximum_linear_velocity = 0.01
    point.maximum_angular_velocity = 5
    errors = base.ValidateWaypointList(trajectory, options=options).trajectory_error_report.trajectory_error_elements
    if errors:
        raise RuntimeError("Kortex 拒绝定高候选：" + "；".join(error.message for error in errors))
    report.update({"状态": "定高候选通过逆解及 Kortex 航点校验，仅预览",
                   "最大关节变化(°)": round(max(delta), 2), "逆解末端误差(mm)": round(error * 1000, 3)})
    return report


def run(ip, username, *, record=None, goal=None):
    reference = None if record is not None else json.loads(Path(goal).read_text(encoding="utf-8-sig"))
    if reference is not None and reference.get("robot_ip") != ip:
        raise ValueError("示教点记录与当前机械臂地址不同")
    password = (os.environ.get("JARVIS_KORTEX_PASSWORD") or windows_credentials.load(ip, username)
                or getpass.getpass("现场 Kortex 密码："))
    with connect(ip, username, password) as device:
        before = device.state()
        current = device.base.GetMeasuredCartesianPose(options=device.options)
        measured = device.base.GetMeasuredJointAngles(options=device.options)
        if difference_deg(before, device.state()) > 0.2:
            raise RuntimeError("读取位姿时机械臂仍在变化，请停稳后重试")
        if record is not None:
            path = Path(record).resolve()
            with path.open("x", encoding="utf-8") as file:
                json.dump({"robot_ip": ip, "hover_pose": {key: getattr(current, key) for key in XYZ + ROTATION}},
                          file, ensure_ascii=False, indent=2)
            print(f"已记录现场示教位姿：{path}")
        else:
            report = preview(device, current, measured, reference["hover_pose"])
            print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0
