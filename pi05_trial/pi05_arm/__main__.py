"""Run one Chinese instruction on the lab PC using the team's remote π0.5 LoRA."""
import argparse
from contextlib import contextmanager
import getpass
import json
import os
from queue import Empty, Queue
import subprocess
import sys
import threading
import time

from .robot import MAX_SPEED_DPS, MIN_SPEED_DPS, WINDOW, check_cancel, connect, difference_deg, target_for, waypoint_duration

REMOTE = "/root/autodl-tmp/jarvis"
DEFAULT_HOST = "jarvis-gpu"


def ssh_command(args, mode):
    cmd = f"cd {REMOTE} && exec lerobot/.venv/bin/python -u instruction_arm/cloud.py {mode}"
    port = ["-p", str(args.port)] if args.port is not None else []
    options = []
    if getattr(args, "desktop", False):
        options.extend(["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"])
    if getattr(args, "identity", ""):
        options.extend(["-i", args.identity, "-o", "IdentitiesOnly=yes"])
    return ["ssh", "-T", *options, "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2", *port, args.host, cmd]


@contextmanager
def policy_session(args, *, cancel=None, log=print):
    started = time.monotonic()
    log("正在建立 SSH 会话、导入推理环境并加载 LoRA…", flush=True)
    proc = subprocess.Popen(ssh_command(args, "serve"), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    lines = Queue()

    def read():
        try:
            for line in proc.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    threading.Thread(target=read, daemon=True).start()

    def receive(timeout):
        until = time.monotonic() + timeout
        while True:
            check_cancel(cancel)
            remaining = until - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待云端策略响应超时")
            try:
                line = lines.get(timeout=min(0.2, remaining))
                break
            except Empty:
                continue
        if line is None:
            raise ConnectionError("SSH 或云端进程已退出。请检查 AutoDL 是否开机、SSH 地址、端口、密钥及后台窗口中的错误。")
        response = json.loads(line)
        if "error" in response:
            raise RuntimeError(response["error"])
        return response

    def predict(request, seq, timeout):
        request["id"] = seq
        proc.stdin.write((json.dumps(request, allow_nan=False) + "\n").encode("ascii"))
        proc.stdin.flush()
        reply = receive(timeout)
        if reply.get("id") != seq:
            raise ValueError("云端响应与当前观测不匹配")
        return reply["actions"]

    try:
        handshake = receive(240)
        if handshake.get("version") != 1 or handshake.get("ready") is not True:
            raise ValueError("云端策略未就绪")
        log(f"SSH 启动至模型就绪 {time.monotonic()-started:.2f}s | {handshake['checkpoint']}", flush=True)
        yield predict
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def run(task, robot, feeds, predict, execute, rounds, speed=MAX_SPEED_DPS, *, reach=False, preview_first=False,
        confirm=None, confirm_next=None, cancel=None, log=print, show_observation=None, show_plan=None, horizon=WINDOW,
        approach_only=False, field_descent=False, complete=False):
    from .cameras import observe
    approach_height = None
    open_grip = grasp_height = None

    def propose(seq, timeout):
        nonlocal approach_height
        check_cancel(cancel)
        start = time.monotonic()
        sample, observed_at = observe(robot, feeds, task)
        if show_observation:
            show_observation(seq, sample)
        sent = time.monotonic()
        check_cancel(cancel)
        actions = predict(sample, seq, timeout)
        received = time.monotonic()
        origin = sample["state"]
        try:
            target = target_for(actions, origin, reach=reach, horizon=horizon, complete=complete)
        except ValueError as exc:
            raise ValueError(f"第 {seq} 轮，{horizon}步窗口拒收：{exc}") from exc
        if (approach_only or complete) and approach_height is None:
            approach_height = robot.tool_height(origin)
            log(f"工作区检查 | 本次起始末端高度 {approach_height * 1000:.1f} mm", flush=True)
            log(f"候选末端高度 | 目标 {robot.tool_height(target) * 1000:.1f} mm", flush=True)
        distance = difference_deg(origin, target)
        if seq == 0 and show_plan:
            show_plan(distance, origin[-1], target[-1])
        raw = actions[horizon - 1]
        duration = waypoint_duration(speed, distance if reach else None)
        log(f"第 {seq} 轮 | 取图/停稳 {sent-start:.2f}s | 推理往返 {received-sent:.2f}s | "
              f"观测年龄 {received-observed_at:.2f}s | 第{horizon}步原始 {difference_deg(origin, raw):.2f}°"
              f" → 计划 {distance:.2f}° | 第50步原始 {difference_deg(origin, actions[-1]):.2f}°（仅诊断）"
              f" | 夹爪 实测 {origin[-1]:.2%} → 原始 {raw[-1]:.2%} → 计划 {target[-1]:.2%}"
              f" | 速度上限 {speed:g}°/s | 航点预算 {duration:.2f}s", flush=True)
        log("目标(rad, 夹爪0–1): " + " ".join(f"{v:.3f}" for v in target), flush=True)
        return target, origin, observed_at

    if execute:
        log("正在用现场图像预热，首次预测仅用于预览。", flush=True)
        if preview_first:
            propose(0, 90)
            approved = confirm() if confirm else input("确认现场可运动后输入 执行，其他输入退出：").strip() == "执行"
            if not approved:
                return
        else:
            sample, _ = observe(robot, feeds, task)
            started = time.monotonic()
            predict(sample, 0, 90)
            log(f"预热推理往返 {time.monotonic()-started:.2f}s", flush=True)
    moving = False
    try:
        for n in range(1, rounds + 1 if execute else 2):
            target, origin, observed_at = propose(n, 5 if execute else 90)
            if execute:
                if time.monotonic() > observed_at + 3:
                    raise TimeoutError("观测已超过 3 秒，本轮停止")
                check_cancel(cancel)
                moving = True
                started = time.monotonic()
                if complete:
                    state = robot.move_complete(target, origin, observed_at + 3, speed, approach_height,
                                                cancel=cancel, log=log)
                    if "蓝色方块" in task and robot.last_tool_xyz is not None:
                        z = robot.last_tool_xyz[2]
                        open_grip = origin[-1] if open_grip is None else min(open_grip, origin[-1])
                        if state[-1] < open_grip + 0.05:
                            grasp_height = None
                        elif state[-1] >= open_grip + 0.10 and grasp_height is None:
                            grasp_height = z
                        if grasp_height is not None and z - grasp_height >= 0.015:
                            result = "检测到夹爪收合后末端已抬升至少 15 mm，已停下。请核对蓝块是否随夹爪离桌。"
                            log(result, flush=True)
                            return result
                else:
                    robot.move(target, origin, observed_at + 3, speed, reach=reach, cancel=cancel, log=log,
                               approach_height=approach_height, field_descent=field_descent)
                log(f"执行与到位反馈 {time.monotonic()-started:.2f}s", flush=True)
                if confirm_next is not None:
                    # move() confirmed the arm and any gripper command had settled.
                    moving = False
                    if n < rounds:
                        check_cancel(cancel)
                        review, _ = observe(robot, feeds, task)
                        if not confirm_next(n, review):
                            return
        if execute:
            result = "已达到轮数上限。请根据积木是否被夹起并离开桌面判定结果。"
            log(result)
            return result
    finally:
        if moving:
            robot.stop()


def main():
    parser = argparse.ArgumentParser(description="JARVIS 单指令真机试跑（默认只预览一次）")
    parser.add_argument("task", nargs="?", help="原样送入模型的指令；省略时交互输入")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--execute", action="store_true", help="用实时观测循环预测并驱动机械臂")
    group.add_argument("--local-check", action="store_true", help="只读检查现场机械臂反馈及双相机，无需云服务器")
    for name, help_text in [("check", "检查 SSH、训练产物与 GPU"),
                            ("sample", "用真实验证帧检查 CPU 预处理"),
                            ("smoke", "用真实验证帧做一次 GPU 推理")]:
        group.add_argument("--" + name, dest="mode", action="store_const", const=name, help=help_text)
    group.add_argument("--record-blue-hover", metavar="JSON", help="只读记录蓝块上方的示教位姿")
    group.add_argument("--preview-blue-approach", metavar="JSON", help="只读校验朝示教点的第一段定高横移")
    parser.add_argument("--reach", action="store_true", help="按实际位移分配航点时长，单轮最多 4°")
    parser.add_argument("--preview-first", action="store_true", help="同一次模型加载先预览，现场确认后重新取图执行")
    parser.add_argument("--horizon", choices=(5, 10), type=int, default=WINDOW, help="预测检查与取目标使用同一窗口，五步为试验选项")
    parser.add_argument("--rounds", default=80, type=int, help="真机最多执行的短航点轮数，默认 80")
    parser.add_argument("--joint-speed", type=float, default=MAX_SPEED_DPS, metavar="DEG/S",
                        help="每关节最大速度（0.5–2 °/s），默认 2，首轮可用 1")
    parser.add_argument("--host", default=os.environ.get("JARVIS_SSH_HOST", DEFAULT_HOST))
    parser.add_argument("--port", default=os.environ.get("JARVIS_SSH_PORT"), type=int)
    parser.add_argument("--ip", default="192.168.1.10", help="现场机械臂 IP")
    parser.add_argument("--username", default="admin", help="Kortex 用户名")
    parser.add_argument("--top", default="Astra Pro HD Camera", help="Windows 顶视相机设备名")
    parser.add_argument("--wrist", help="腕部 RTSP，默认使用机械臂 IP 的 /color")
    args = parser.parse_args()
    if args.preview_first and not args.execute:
        parser.error("--preview-first 需配合 --execute")
    if args.record_blue_hover or args.preview_blue_approach:
        from .approach_preview import run as run_approach_preview
        return run_approach_preview(args.ip, args.username, record=args.record_blue_hover, goal=args.preview_blue_approach)
    if not MIN_SPEED_DPS <= args.joint_speed <= MAX_SPEED_DPS:
        parser.error(f"--joint-speed 范围为 {MIN_SPEED_DPS}–{MAX_SPEED_DPS} °/s")
    invalid_port = args.port is not None and not 1 <= args.port <= 65535
    if not 1 <= args.rounds <= 500 or invalid_port or not args.host or args.host.startswith("-"):
        parser.error("请检查 --rounds / --port / --host")
    if args.mode:
        result = subprocess.run(ssh_command(args, args.mode), stdout=subprocess.PIPE)
        if result.stdout:
            print(json.dumps(json.loads(result.stdout), ensure_ascii=False, indent=2))
        return result.returncode
    if args.local_check:
        from . import windows_credentials
        from .cameras import cameras, observe

        pw = (os.environ.get("JARVIS_KORTEX_PASSWORD") or windows_credentials.load(args.ip, args.username)
              or getpass.getpass("现场 Kortex 密码："))
        print("正在读取 Kortex 反馈…", flush=True)
        with connect(args.ip, args.username, pw) as robot:
            initial = robot.state()
            state, _ = robot.settled_state(initial, initial[-1])
            print(f"Kortex 已连接，7 轴已停稳，夹爪读数 {state[-1]:.1%}。正在检查双相机…", flush=True)
            with cameras(args.top, args.wrist or f"rtsp://{args.ip}/color") as feeds:
                observe(robot, feeds, "只读检查")
        print("现场只读检查通过：关节、夹爪和双相机同步取样成功。")
        return 0
    task = (args.task if args.task is not None else input("机械臂指令：")).strip()
    if not 0 < len(task) <= 512:
        parser.error("指令应为 1 至 512 个字符")
    from .cameras import cameras
    with policy_session(args) as predict:
        pw = os.environ.get("JARVIS_KORTEX_PASSWORD") or getpass.getpass("现场 Kortex 密码：")
        with cameras(args.top, args.wrist or f"rtsp://{args.ip}/color") as feeds:
            with connect(args.ip, args.username, pw) as robot:
                run(task, robot, feeds, predict, args.execute, args.rounds, args.joint_speed,
                    reach=args.reach, preview_first=args.preview_first, horizon=args.horizon)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("已中断试跑")
    except Exception as error:
        sys.exit(f"试跑结束: {error}")
