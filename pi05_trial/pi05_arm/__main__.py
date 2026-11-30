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

from .robot import MAX_SPEED_DPS, MIN_SPEED_DPS, connect, difference_deg, target_for, waypoint_duration

REMOTE = "/root/autodl-tmp/jarvis"
DEFAULT_HOST = "jarvis-gpu"


def ssh_command(args, mode):
    cmd = f"cd {REMOTE} && exec lerobot/.venv/bin/python -u instruction_arm/cloud.py {mode}"
    port = ["-p", str(args.port)] if args.port is not None else []
    return ["ssh", "-T", "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2", *port, args.host, cmd]


@contextmanager
def policy_session(args):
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
        try:
            line = lines.get(timeout=timeout)
        except Empty:
            raise TimeoutError("等待云端策略响应超时") from None
        if line is None:
            raise ConnectionError("SSH 连接已结束，请查看上方错误")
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
        print("已加载 LoRA:", handshake["checkpoint"], flush=True)
        yield predict
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def run(task, robot, feeds, predict, execute, rounds, speed=MAX_SPEED_DPS):
    from .cameras import observe

    if execute:
        sample, _ = observe(robot, feeds, task)
        predict(sample, 0, 90)  # Warm up on fresh images before timing the next observation.
    moving = False
    try:
        for n in range(1, rounds + 1 if execute else 2):
            sample, observed_at = observe(robot, feeds, task)
            actions = predict(sample, n, 5 if execute else 90)
            target = target_for(actions, sample["state"])
            distance = difference_deg(sample["state"], target)
            duration = waypoint_duration(speed)
            age = time.monotonic() - observed_at
            print(f"第 {n} 轮 | 观测至返回 {age:.2f}s | 最大步长 {distance:.2f}° | "
                  f"速度上限 {speed:g}°/s | 航点预算 {duration:.2f}s | 目标(rad, 夹爪0–1) "
                  + " ".join(f"{v:.3f}" for v in target), flush=True)
            if execute:
                if age > 3:
                    raise TimeoutError("观测已超过 3 秒，本轮停止")
                moving = True
                robot.move(target, sample["state"], observed_at + 3, speed)
        if execute:
            print("已达到轮数上限。请根据积木是否被夹起并离开桌面判定结果。")
    finally:
        if moving:
            robot.stop()


def main():
    parser = argparse.ArgumentParser(description="JARVIS 单指令真机试跑（默认只预览一次）")
    parser.add_argument("task", nargs="?", help="原样送入模型的指令；省略时交互输入")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--execute", action="store_true", help="用实时观测循环预测并驱动机械臂")
    for name, help_text in [("check", "检查 SSH、训练产物与 GPU"),
                            ("sample", "用真实验证帧检查 CPU 预处理"),
                            ("smoke", "用真实验证帧做一次 GPU 推理")]:
        group.add_argument("--" + name, dest="mode", action="store_const", const=name, help=help_text)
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
    task = (args.task if args.task is not None else input("机械臂指令：")).strip()
    if not 0 < len(task) <= 512:
        parser.error("指令应为 1 至 512 个字符")
    from .cameras import cameras
    with policy_session(args) as predict:
        pw = os.environ.get("JARVIS_KORTEX_PASSWORD") or getpass.getpass("现场 Kortex 密码：")
        with cameras(args.top, args.wrist or f"rtsp://{args.ip}/color") as feeds:
            with connect(args.ip, args.username, pw) as robot:
                run(task, robot, feeds, predict, args.execute, args.rounds, args.joint_speed)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("已中断试跑")
    except Exception as error:
        sys.exit(f"试跑结束: {error}")
