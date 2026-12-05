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


def guards(prefix, origin):
    joint = any(abs(math.degrees(x - q)) > 8.0 for action in prefix
                for x, q in zip(action[:7], origin[:7]))
    grip = any(not -0.05 <= action[7] <= 1.05 for action in prefix)
    return joint, grip


def first_close(series, threshold):
    """First of two consecutive endpoints above threshold, on the demonstration timeline."""
    for (frame, x), (following, y) in zip(series, series[1:]):
        if following == frame + 1 and min(x, y) >= threshold:
            return frame
    return None


def compare_episode(rows, predict_one, emit):
    rows = sorted(rows, key=lambda r: r["frame_index"])
    if len(rows) < 10 or any(b["frame_index"] != a["frame_index"] + 1 for a, b in zip(rows, rows[1:])):
        raise ValueError("蓝块示范过短或帧号不连续")
    episode = rows[0]["episode_index"]
    baseline = rows[0]["observation.state"][-1]
    threshold = baseline + 0.10
    demonstrated_close = first_close([(r["frame_index"] + 1, r["action"][-1]) for r in rows], threshold)
    stats = {}
    endpoints = {}
    for h in (5, 10):
        stats[h] = dict(paired=0, label_joint=0, label_grip=0, label_any=0)
        if predict_one:
            stats[h].update(model_joint=0, model_grip=0, model_any=0, direction_n=0,
                            direction_positive=0, direction_zero=0, j2_abs_error_sum_deg=0.0)
        endpoints[h] = {"expert": [], "model": []}
    all_label_counts = {}
    for h in (5, 10):
        n = len(rows) - h + 1
        flags = [guards([r["action"] for r in rows[i:i+h]], rows[i]["observation.state"]) for i in range(n)]
        all_label_counts[h] = {"windows": n, "joint": sum(j for j, _ in flags),
                               "grip": sum(g for _, g in flags), "any": sum(j or g for j, g in flags)}
    for i, row in enumerate(rows[:len(rows)-9]):
        origin = row["observation.state"]
        truth = [r["action"] for r in rows[i:i+10]]
        chunk = predict_one(row) if predict_one else None
        if predict_one and (not isinstance(chunk, list) or len(chunk) != 50 or any(
                len(v) != 8 or any(not math.isfinite(x) for x in v) for v in chunk)):
            raise ValueError(f"模型动作无效，episode={episode}, frame={row['frame_index']}")
        frame = row["frame_index"]
        # Both horizons use the same moving, pre-closure start frames for direction.
        moving_approach = (demonstrated_close is not None and frame + 10 < demonstrated_close and
                           all(max(abs(math.degrees(x - q)) for x, q in zip(truth[h-1][:7], origin[:7])) >= 1
                               for h in (5, 10)))
        for h in (5, 10):
            count = stats[h]
            count["paired"] += 1
            for label, prefix in (("label", truth), ("model", chunk)):
                if prefix is None:
                    continue
                j, g = guards(prefix[:h], origin)
                count[label + "_joint"] += j
                count[label + "_grip"] += g
                count[label + "_any"] += j or g
            endpoint = frame + h
            endpoints[h]["expert"].append((endpoint, truth[h-1][-1]))
            if chunk is not None:
                endpoints[h]["model"].append((endpoint, chunk[h-1][-1]))
                if moving_approach:
                    expert = [a - q for a, q in zip(truth[h-1][:7], origin[:7])]
                    model = [a - q for a, q in zip(chunk[h-1][:7], origin[:7])]
                    count["direction_n"] += 1
                    count["direction_positive"] += sum(x*y for x, y in zip(expert, model)) > 0
                    count["direction_zero"] += all(x == 0 for x in model)
                    count["j2_abs_error_sum_deg"] += abs(math.degrees(expert[1] - model[1]))
        if chunk is not None:
            emit(kind="window", episode=episode, frame=frame, state=origin, expert10=truth, model10=chunk[:10])
    for h, series in endpoints.items():
        expert = first_close(series["expert"], threshold)
        model = first_close(series["model"], threshold)
        left_censored = any(values and values[0][1] >= threshold for values in series.values())
        emit(kind="episode", episode=episode, horizon=h, all_labels=all_label_counts[h],
             paired=stats[h], grip_threshold=threshold, reference_onset=expert, model_onset=model,
             onset_error_ms=(50 * (model-expert) if model is not None and expert is not None
                             and not left_censored else None), left_censored=left_censored)
    return stats


def replay(labels_only, compare=False):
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
        line = json.dumps(fields, ensure_ascii=False, allow_nan=False)
        print(("JARVIS_PAIR " if compare else "") + line, flush=True)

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
    if compare:
        def predict_one(row):
            item = ds[row["index"]]
            if (item["task"] != TASK or int(item["episode_index"]) != row["episode_index"]
                    or int(item["frame_index"]) != row["frame_index"]):
                raise ValueError("示范图像和关节标签未对齐")
            obs = live_input(cloud, item)
            torch.manual_seed(42)
            return predict.predict(obs)
        from collections import Counter
        totals = {h: Counter() for h in (5, 10)}
        emit(kind="config", checkpoint=str(cloud.CKPT), split="val", task=TASK,
             seed=42, model_available=predict is not None, fps=20)
        for episode, rows in sorted(by_episode.items()):
            stats = compare_episode(rows, predict_one if predict else None, emit)
            for h in (5, 10):
                totals[h].update(stats[h])
        metrics = {}
        for h, c in totals.items():
            n = c["paired"]
            metrics[h] = {key + "_pct": round(100*c[key]/n, 3) for key in c
                          if key.startswith(("model_", "label_"))}
            if predict is not None:
                k = c["direction_n"]
                metrics[h]["approach_direction_agreement_pct"] = round(100*c["direction_positive"]/k, 3) if k else None
                metrics[h]["approach_j2_mae_deg"] = round(c["j2_abs_error_sum_deg"]/k, 3) if k else None
        emit(kind="summary", paired_totals=totals, paired_metrics=metrics)
        return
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
    parser.add_argument("--compare-windows", action="store_true", help="同一预测配对比较5/10步窗口，全验证蓝块示范")
    parser.add_argument("--output", type=Path, help="保存对比报告 JSONL，须为新文件")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--host", default=os.environ.get("JARVIS_SSH_HOST", "jarvis-gpu"))
    parser.add_argument("--port", type=int, default=os.environ.get("JARVIS_SSH_PORT"))
    args = parser.parse_args()
    if args.worker:
        replay(args.labels_only, args.compare_windows)
        return 0
    if not args.host or args.host.startswith("-") or (args.port is not None and not 1 <= args.port <= 65535):
        parser.error("无效的 SSH 地址或端口")
    port = ["-p", str(args.port)] if args.port is not None else []
    command = f"cd {ROOT} && PYTHONIOENCODING=utf-8 exec lerobot/.venv/bin/python -u - --worker"
    if args.labels_only:
        command += " --labels-only"
    if args.compare_windows:
        import json
        command += " --compare-windows"
        output = args.output or Path(time.strftime("blue-windows-%Y%m%d-%H%M%S.jsonl"))
        # Sending the worker source streams only code to the server. All artifacts stay local.
        with output.open("x", encoding="utf-8") as report:
            proc = subprocess.Popen(["ssh", "-T", "-o", "ConnectTimeout=10", *port, args.host, command],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            saw_summary = False
            try:
                proc.stdin.write(Path(__file__).read_bytes())
                proc.stdin.close()
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("JARVIS_PAIR "):
                        print(line)
                        continue
                    payload = line.removeprefix("JARVIS_PAIR ")
                    obj = json.loads(payload)
                    report.write(payload + "\n")
                    if obj.get("kind") != "window":
                        print(payload, flush=True)
                    saw_summary |= obj.get("kind") == "summary"
                rc = proc.wait()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            print("完整报告" if not rc and saw_summary else "未完成的报告", output.resolve())
            return rc or int(not saw_summary)
    if args.output:
        parser.error("--output 仅用于 --compare-windows")
    proc = subprocess.run(["ssh", "-T", "-o", "ConnectTimeout=10", *port, args.host, command],
                          input=Path(__file__).read_bytes())
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
