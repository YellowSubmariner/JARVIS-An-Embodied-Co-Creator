"""Replay held-out blue-block windows on the training server without touching a robot."""
import argparse
import base64
import io
import math
import os
from pathlib import Path
import subprocess
import sys
import time

TASK = "拿起蓝色方块"
ROOT = "/root/autodl-tmp/jarvis"
HORIZON = 10


def joint_delta(origin, target):
    return [round(math.degrees(t - q), 3) for q, t in zip(origin[:7], target[:7])]


def windows(rows):
    """Each action row is the next measured pose. Index 9 matches the controller."""
    if len(rows) < HORIZON:
        return []
    rows = sorted(rows, key=lambda row: row["frame_index"])
    if any(b["frame_index"] != a["frame_index"] + 1 for a, b in zip(rows, rows[1:])):
        raise ValueError("蓝块示范有缺帧，请检查数据划分")
    candidates = []
    for i in range(len(rows) - HORIZON + 1):
        state, goal = rows[i]["observation.state"], rows[i + HORIZON - 1]["action"]
        joint = max(map(abs, joint_delta(state, goal)))
        candidates.append((i, joint, goal[-1] - state[-1]))
    selected = [("起始帧", 0), ("未来10步关节变化最大", max(candidates, key=lambda x: x[1])[0]),
                ("未来10步夹爪闭合量最大", max(candidates, key=lambda x: x[2])[0])]
    return [(name, rows[i], rows[i + HORIZON - 1]["action"]) for name, i in selected]


def live_input(cloud, item):
    from PIL import Image
    request = {"task": item["task"], "state": item["observation.state"].tolist()}
    for key in cloud.CAMERAS:
        rgb = item[key].permute(1, 2, 0).mul(255).round().byte().numpy()
        buf = io.BytesIO()
        Image.fromarray(rgb).save(buf, format="JPEG", quality=90)
        request[key] = base64.b64encode(buf.getvalue()).decode("ascii")
    return cloud.observation(request)


def replay(labels_only):
    import json
    import pyarrow.parquet as pq
    sys.path.insert(0, ROOT + "/instruction_arm")
    import cloud

    cloud.check_files()
    split = cloud.DATA / "val"
    dirs = sorted(split.glob("data/*/*.parquet"))
    tasks = pq.read_table(split / "meta/tasks.parquet").to_pydict()
    names = tasks.get("task", tasks.get("__index_level_0__", []))
    if names.count(TASK) != 1:
        raise ValueError("验证集任务表缺少唯一的蓝块抓取任务")
    task_id = tasks["task_index"][names.index(TASK)]
    by_episode = {}
    for shard in dirs:
        records = pq.read_table(shard, filters=[("task_index", "=", task_id)],
                                columns=["index", "episode_index", "frame_index", "observation.state", "action"])
        for row in records.to_pylist():
            by_episode.setdefault(row["episode_index"], []).append(row)
    if not by_episode:
        raise ValueError("验证集中找不到蓝块抓取示范")

    def emit(**fields):
        print(json.dumps(fields, ensure_ascii=False, allow_nan=False), flush=True)

    predict = None
    if not labels_only:
        import torch
        if torch.cuda.is_available() and torch.cuda.is_bf16_supported():
            from lerobot.datasets.lerobot_dataset import LeRobotDataset
            ds = LeRobotDataset("local/jarvis_val", root=split, video_backend="pyav")
            started = time.monotonic()
            predict = cloud.Predictor()
            emit(gpu=torch.cuda.get_device_name(), model_load_s=round(time.monotonic() - started, 3))
        else:
            emit(status="GPU 不可用，仅回放示范标签")
    for episode, rows in sorted(by_episode.items()):
        initial = min(rows, key=lambda r: r["frame_index"])["observation.state"]
        emit(episode=episode, demo_s=len(rows)/20, demo_max_excursion_deg=max(
            max(map(abs, joint_delta(initial, r["observation.state"]))) for r in rows))
        for phase, row, truth in windows(rows):
            origin = row["observation.state"]
            out = dict(episode=episode, phase=phase, index=row["index"], expert_deg=joint_delta(origin, truth),
                       expert_grip_change_pp=round(100 * (truth[-1] - origin[-1]), 3))
            if predict is not None:
                item = ds[row["index"]]
                if item["task"] != TASK or int(item["episode_index"]) != episode:
                    raise ValueError("视频样本与示范索引不一致")
                obs = live_input(cloud, item)
                torch.manual_seed(42)
                started = time.monotonic()
                chunk = predict.predict(obs)
                goal = chunk[HORIZON - 1]
                out.update(forward_s=round(time.monotonic()-started, 3), model_deg=joint_delta(origin, goal),
                           model_grip_change_pp=round(100 * (goal[-1] - origin[-1]), 3))
            emit(**out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--labels-only", action="store_true", help="仅回放示范，不加载模型")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--host", default=os.environ.get("JARVIS_SSH_HOST", "jarvis-gpu"))
    parser.add_argument("--port", type=int, default=os.environ.get("JARVIS_SSH_PORT"))
    args = parser.parse_args()
    if args.worker:
        replay(args.labels_only)
        return 0
    if not args.host or args.host.startswith("-") or (args.port is not None and not 1 <= args.port <= 65535):
        parser.error("无效的 SSH 地址或端口")
    port = ["-p", str(args.port)] if args.port is not None else []
    command = f"cd {ROOT} && PYTHONIOENCODING=utf-8 exec lerobot/.venv/bin/python -u - --worker"
    if args.labels_only:
        command += " --labels-only"
    proc = subprocess.run(["ssh", "-T", "-o", "ConnectTimeout=10", *port, args.host, command],
                          input=Path(__file__).read_bytes())
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
