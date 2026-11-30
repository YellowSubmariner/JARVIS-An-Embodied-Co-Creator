"""One warm policy per SSH session. Protocol records go to stdout, logs to stderr."""
import base64
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path("/root/autodl-tmp/jarvis")
DATA = ROOT / "datasets/lerobot_20261119_8tasks_225905"
CKPT = ROOT / "runs/pi05_lora_10000/checkpoints/010000/pretrained_model"
CAMERAS = ("observation.images.top", "observation.images.wrist")
REFS = [0, 340, 180, 214, 0, 310, 90]
os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HOME=str(ROOT / "cache/huggingface"))
sys.path.insert(0, str(ROOT / "jarvis_pi05_lora"))


def check_files():
    from verify_dataset import BASE_REVISION, load_contract

    manifest, _ = load_contract(DATA)
    adapter = json.loads((CKPT / "adapter_config.json").read_text())
    base = Path(adapter["base_model_name_or_path"])
    if adapter["peft_type"] != "LORA" or (base / ".jarvis_revision").read_text().strip() != BASE_REVISION:
        raise ValueError("LoRA/base revision mismatch")
    for path in [base / "model.safetensors", CKPT / "adapter_model.safetensors",
                 CKPT / "tokenizer/tokenizer.json", CKPT / "policy_preprocessor.json",
                 CKPT / "policy_postprocessor.json"]:
        if not path.stat().st_size:
            raise ValueError(f"Empty model file: {path}")
    contract = manifest["feature_contract"]
    if contract["joint_reference_degrees"] != REFS or contract["wrist_receive_delay_ms"] != 601:
        raise ValueError("Live observation contract mismatch")
    return contract


def observation(request):
    import numpy as np
    import torch
    from PIL import Image

    task = request["task"]
    state = request["state"]
    if not isinstance(task, str) or not 0 < len(task.strip()) <= 512:
        raise ValueError("Expected a nonempty instruction of at most 512 characters")
    if not isinstance(state, list) or len(state) != 8 or not all(type(x) in (float, int) for x in state):
        raise ValueError("Expected eight state values")
    state = torch.tensor(state, dtype=torch.float32)
    if not state.isfinite().all() or not 0 <= state[-1].item() <= 1:
        raise ValueError("Invalid measured state")
    obs = {"task": task, "observation.state": state}
    for key in CAMERAS:
        jpeg = base64.b64decode(request[key], validate=True)
        with Image.open(io.BytesIO(jpeg)) as img:
            if img.format != "JPEG" or img.size != (640, 480):
                raise ValueError(f"Expected 640x480 JPEG for {key}")
            obs[key] = torch.from_numpy(np.array(img.convert("RGB"))).permute(2, 0, 1).float().div(255)
    return obs


def processors(device):
    from lerobot.policies.factory import make_pre_post_processors
    from lerobot.policies.pi05.configuration_pi05 import PI05Config
    import torch

    cfg = PI05Config.from_pretrained(CKPT)
    if (not cfg.use_peft or cfg.chunk_size != 50 or cfg.use_relative_actions
            or cfg.use_visual_memory or cfg.use_proprioceptive_memory
            or tuple(k for k in cfg.image_features if ".empty_camera_" not in k) != CAMERAS):
        raise ValueError("Unexpected checkpoint configuration")
    cfg.device, cfg.dtype = device, torch.bfloat16
    pre, post = make_pre_post_processors(
        policy_cfg=cfg, pretrained_path=CKPT,
        preprocessor_overrides={"device_processor": {"device": device}},
    )
    return cfg, pre, post


class Predictor:
    def __init__(self):
        import torch

        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("AutoDL needs a visible BF16 CUDA GPU")
        from lerobot.datasets.lerobot_dataset import LeRobotDatasetMetadata
        from lerobot.policies.factory import make_policy
        cfg, self.pre, self.post = processors("cuda")
        meta = LeRobotDatasetMetadata("local/jarvis_train", root=DATA / "train")
        self.policy = make_policy(cfg=cfg, ds_meta=meta, pretrained_path=CKPT).eval()
        if not getattr(self.policy, "active_adapters", None) or not getattr(self.policy, "peft_config", None):
            raise RuntimeError("Trained LoRA adapter was not activated")

    def predict(self, obs):
        import torch

        self.policy.reset()
        with torch.inference_mode():
            batch = self.pre(obs)
            raw = self.post(self.policy.predict_action_chunk(batch))
            if tuple(raw.shape) != (1, 50, 8) or not raw.isfinite().all():
                raise ValueError("Invalid model output")
            return raw[0].detach().float().cpu().tolist()


def blue_sample():
    """Replay a real blue-pick validation frame through the live wire schema."""
    import pyarrow.parquet as pq
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
    from PIL import Image

    split = DATA / "val"
    ds = LeRobotDataset("local/jarvis_val", root=split, video_backend="pyav")
    task = "拿起蓝色方块"
    task_index = int(ds.meta.tasks.loc[task, "task_index"])
    shard = sorted(split.glob("data/*/*.parquet"))[0]
    indices = pq.read_table(shard, columns=["task_index", "index"]).to_pydict()
    idx = next(i for t, i in zip(indices["task_index"], indices["index"]) if t == task_index)
    item = ds[idx]
    if item["task"] != task:
        raise ValueError("Validation task mismatch")
    request = {"state": item["observation.state"].tolist(), "task": task, "id": 1}
    for key in CAMERAS:
        rgb = item[key].permute(1, 2, 0).mul(255).round().byte().numpy()
        buf = io.BytesIO()
        Image.fromarray(rgb).save(buf, format="JPEG", quality=90)
        request[key] = base64.b64encode(buf.getvalue()).decode("ascii")
    return request, idx


def main():
    # LeRobot and its dependencies print startup diagnostics on stdout.
    wire = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(sys.stderr.fileno(), 1)

    def send(**msg):
        wire.write(json.dumps(msg, ensure_ascii=True, allow_nan=False) + "\n")

    try:
        import torch
        contract = check_files()
        mode = sys.argv[1] if len(sys.argv) > 1 else "serve"
        if mode == "check":
            send(checkpoint=str(CKPT), cuda=torch.cuda.is_available(),
                 bf16=torch.cuda.is_available() and torch.cuda.is_bf16_supported(), contract=contract)
            return
        if mode in {"sample", "smoke"}:
            predictor = Predictor() if mode == "smoke" else None
            request, index = blue_sample()
            obs = observation(request)
            if mode == "sample":
                _, pre, _ = processors("cpu")
                batch = pre(obs)
                if not all(key in batch for key in CAMERAS):
                    raise ValueError("Preprocessor lost a camera")
                send(validation_frame=index, task=obs["task"], tensors={k: list(v.shape) for k,v in batch.items()
                                                                       if isinstance(v, torch.Tensor)})
            else:
                actions = predictor.predict(obs)
                send(validation_frame=index, task=obs["task"], shape=[len(actions), len(actions[0])],
                     first_action=actions[0], checkpoint=str(CKPT))
            return
        if mode != "serve":
            raise ValueError("Unknown mode")
        predictor = Predictor()
        send(ready=True, checkpoint=str(CKPT), version=1)
        while line := sys.stdin.buffer.readline(5_000_001):
            if len(line) > 5_000_000 or not line.endswith(b"\n"):
                raise ValueError("Oversized or incomplete observation")
            req = json.loads(line)
            send(id=req["id"], actions=predictor.predict(observation(req)))
    except Exception as exc:
        send(error=str(exc))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
