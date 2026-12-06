"""Independent Windows operator interface. All robot and cloud I/O stays off Tk's thread."""
import base64
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import threading
import time
from types import SimpleNamespace
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from .__main__ import policy_session, run
from .cameras import cameras
from .robot import check_cancel, connect
from . import windows_credentials

HOME_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "JarvisArmTrial"
CONFIG = HOME_DIR / "connection.json"
FIELDS = {"server": "云端 SSH 地址或登录命令", "identity": "SSH 私钥文件（可选）",
          "ip": "机械臂 IP", "username": "机械臂用户名", "top": "顶视相机名称", "wrist": "腕部 RTSP（可选）"}


def defaults():
    host = os.environ.get("JARVIS_SSH_HOST", "jarvis-gpu")
    port = os.environ.get("JARVIS_SSH_PORT")
    return dict(server=f"ssh -p {port} {host}" if port else host,
                identity=os.environ.get("JARVIS_SSH_KEY", ""), ip="192.168.1.10", username="admin",
                top="Astra Pro HD Camera", wrist="")


def connection(config):
    address = config["server"].strip()
    # Accept AutoDL's pasted command or a previously configured SSH host alias.
    match = re.fullmatch(r"ssh\s+-p\s+([0-9]+)\s+([^\s]+)|([^\s]+)", address)
    if not match:
        raise ValueError("请粘贴 AutoDL 的 ssh -p 端口 用户@主机 命令，或填写 SSH 别名。")
    port = int(match[1]) if match[1] else None
    host = match[2] or match[3]
    if host.startswith("-") or (port is not None and not 1 <= port <= 65535):
        raise ValueError("SSH 主机或端口无效。")
    identity = os.path.expandvars(os.path.expanduser(config["identity"].strip()))
    if identity and not Path(identity).is_file():
        raise ValueError("找不到选择的 SSH 私钥文件。")
    if not all(config[k].strip() for k in ("ip", "username", "top")):
        raise ValueError("请填写机械臂 IP、用户名和顶视相机名称。")
    return SimpleNamespace(host=host, port=port, identity=identity, desktop=True)


def thumbnails(sample):
    import cv2
    import numpy as np
    photos = []
    for key in ("top", "wrist"):
        data = base64.b64decode(sample[f"observation.images.{key}"])
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        ok, data = cv2.imencode(".png", cv2.resize(frame, (240, 180)))
        if not ok:
            raise ValueError("相机预览生成失败")
        photos.append(data.tobytes())
    return photos


def trial(config, task, password, cancel, approved, post, *, horizon=10, field_descent=False):
    def log(line, **_):
        post("log", line)

    def confirm(completed=0, review=None):
        approved.clear()
        if review is not None:
            post("review_photos", (completed, thumbnails(review)))
            post("plan", "")
        post("confirm", completed)
        deadline = time.monotonic() + 120
        next_feedback = time.monotonic() + 2
        while True:
            check_cancel(cancel)
            if time.monotonic() >= deadline:
                raise TimeoutError("等待现场确认超过 2 分钟，试跑会话已结束")
            if approved.wait(0.1):
                check_cancel(cancel)
                return True
            now = time.monotonic()
            if now >= next_feedback:
                robot.state()  # Keep Kortex connected while checking that the arm remains ready.
                next_feedback = now + 2

    with policy_session(connection(config), cancel=cancel, log=log) as predict:
        check_cancel(cancel)
        post("status", "正在打开两路相机并读取机械臂状态…")
        with cameras(config["top"], config["wrist"] or f"rtsp://{config['ip']}/color") as feeds:
            check_cancel(cancel)
            with connect(config["ip"], config["username"], password) as robot:
                run(task, robot, feeds, predict, execute=True, rounds=80, speed=1, reach=True, preview_first=True,
                    confirm=confirm, confirm_next=confirm, cancel=cancel, log=log, horizon=horizon,
                    approach_only=task == "拿起蓝色方块", field_descent=field_descent,
                    show_observation=lambda round_number, obs: post("photos", (round_number, thumbnails(obs))),
                    show_plan=lambda deg, initial, goal: post(
                        "plan", f"预览航点 · 最大关节位移 {deg:.1f}°，夹爪 {initial:.1%} → {goal:.1%}"))


class App:
    def __init__(self, root):
        self.root = root
        root.title("JARVIS · 机械臂试跑（同一会话逐步确认）")
        self.config = defaults()
        config_error = None
        try:
            saved = json.loads(CONFIG.read_text(encoding="utf-8"))
            self.config.update({k: v for k, v in saved.items() if k in FIELDS and isinstance(v, str)})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            config_error = "连接设置读取失败，请点“连接设置”重新保存。"
        self.queue = Queue()
        self.busy = self.waiting = self.closing = False
        self.cancel, self.approved = threading.Event(), threading.Event()
        self.lines, self.photos = [], []
        self.logwin = None
        wrap = ttk.Frame(root, padding=18)
        wrap.pack(fill="both", expand=True)
        self.status = tk.StringVar(value=config_error or "就绪 · 输入指令后先预览")
        self.command = tk.StringVar(value="拿起蓝色方块")
        ttk.Label(wrap, text="机械臂指令", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        self.entry = ttk.Entry(wrap, textvariable=self.command, font=("Microsoft YaHei UI", 13))
        self.entry.pack(fill="x", pady=(6, 10))
        views = ttk.Frame(wrap)
        views.pack(fill="x")
        self.views = []
        for i, title in enumerate(("顶视 · 预览快照", "腕部 · 预览快照")):
            views.columnconfigure(i, weight=1)
            panel = ttk.LabelFrame(views, text=title, padding=3)
            panel.grid(row=0, column=i, padx=3, sticky="nsew")
            picture = ttk.Label(panel, text="等待预览画面", anchor="center", width=30)
            picture.pack(fill="both", expand=True, ipady=5)
            self.views.append(picture)
        ttk.Label(wrap, textvariable=self.status, wraplength=520).pack(anchor="w", pady=(10, 2))
        self.plan = ttk.Label(wrap)
        self.plan.pack(anchor="w")
        self.elapsed = ttk.Label(wrap)
        self.elapsed.pack(anchor="w")
        bar = ttk.Frame(wrap)
        bar.pack(fill="x", pady=(12, 0))
        self.go = ttk.Button(bar, text="预览指令", command=self.start)
        self.go.pack(side="left")
        self.stop = ttk.Button(bar, text="停止试跑", command=self.abort, state="disabled")
        self.stop.pack(side="left", padx=6)
        ttk.Label(bar, text="每次确认执行一轮").pack(side="left", padx=(0, 8))
        self.short = tk.BooleanVar(value=False)
        self.shortbox = ttk.Checkbutton(bar, text="试验五步窗口", variable=self.short)
        self.shortbox.pack(side="left")
        self.descent = tk.BooleanVar(value=False)
        self.descentbox = ttk.Checkbutton(wrap, text="蓝块现场下降检查（单轮最多 12 mm，下限 170 mm）",
                                           variable=self.descent)
        self.descentbox.pack(anchor="w")
        self.settings = ttk.Button(bar, text="连接设置", command=self.edit)
        self.settings.pack(side="right")
        ttk.Button(bar, text="日志", command=self.logs).pack(side="right", padx=4)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(80, self.poll)
        self.entry.focus_set()

    def edit(self):
        saved = False
        dlg = tk.Toplevel(self.root)
        dlg.title("连接设置")
        dlg.transient(self.root)
        fields = {}
        for i, (key, label) in enumerate(FIELDS.items()):
            ttk.Label(dlg, text=label).grid(row=i, column=0, sticky="w", padx=8, pady=5)
            fields[key] = tk.StringVar(value=self.config[key])
            entry = ttk.Entry(dlg, width=40, textvariable=fields[key])
            entry.grid(row=i, column=1, padx=6)
        def browse():
            selected = filedialog.askopenfilename(parent=dlg, title="选择现场 SSH 私钥")
            if selected:
                fields["identity"].set(selected)
        ttk.Button(dlg, text="选择…", command=browse).grid(row=1, column=2)
        def save():
            nonlocal saved
            candidate = {k: v.get().strip() for k, v in fields.items()}
            try:
                connection(candidate)
                HOME_DIR.mkdir(parents=True, exist_ok=True)
                tmp = CONFIG.with_suffix(".tmp")
                tmp.write_text(json.dumps(candidate, ensure_ascii=False), encoding="utf-8")
                tmp.replace(CONFIG)
            except (OSError, ValueError) as exc:
                messagebox.showerror("连接设置", str(exc), parent=dlg)
                return
            saved = True
            self.config = candidate
            dlg.destroy()
            self.status.set("连接设置已保存")
        ttk.Button(dlg, text="保存", command=save).grid(row=len(FIELDS), column=1, sticky="e", pady=10)
        dlg.grab_set()
        self.root.wait_window(dlg)
        return saved

    def logs(self):
        if self.logwin and self.logwin.winfo_exists():
            self.logwin.lift()
            return
        win = self.logwin = tk.Toplevel(self.root)
        win.title("本次试跑日志")
        self.text = tk.Text(win, width=90, height=22, wrap="word")
        self.text.pack(fill="both", expand=True)
        self.text.insert("end", "\n".join(self.lines) + "\n")
        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(self.lines))
        ttk.Button(win, text="复制日志", command=copy).pack(anchor="e")

    def start(self):
        if self.waiting:
            self.waiting = False
            self.go.configure(state="disabled", text="执行中")
            self.status.set("执行中 · 正在重新观察现场")
            self.approved.set()
            return
        if self.busy:
            return
        if not CONFIG.is_file() and not self.edit():
            return
        task = self.command.get().strip()
        if not 0 < len(task) <= 512:
            messagebox.showinfo("机械臂指令", "请输入 1–512 个字符。", parent=self.root)
            return
        if self.descent.get() and task != "拿起蓝色方块":
            messagebox.showinfo("现场下降检查", "该选项适用于指令“拿起蓝色方块”。", parent=self.root)
            return
        try:
            connection(self.config)
        except ValueError as exc:
            messagebox.showerror("连接设置", str(exc), parent=self.root)
            self.edit()
            return
        try:
            password = os.environ.get("JARVIS_KORTEX_PASSWORD") or windows_credentials.load(
                self.config["ip"], self.config["username"])
        except (OSError, UnicodeError):
            password = None
        if not password:
            password = simpledialog.askstring("机械臂登录", "输入 Kortex 密码（仅本次使用）", show="*", parent=self.root)
            if not password:
                return
        self.cancel.clear()
        self.approved.clear()
        self.busy = True
        self.started = time.monotonic()
        self.lines = [f"指令：{task}"]
        self.plan.configure(text="")
        self.photos.clear()
        for camera, view in zip(("顶视", "腕部"), self.views):
            view.master.configure(text=f"{camera} · 预览快照")
            view.configure(image="", text="等待本次预览")
        if self.logwin and self.logwin.winfo_exists():
            self.text.delete("1.0", "end")
            self.text.insert("end", self.lines[0] + "\n")
        self.go.configure(state="disabled", text="正在预览")
        self.stop.configure(state="normal")
        for w in (self.entry, self.shortbox, self.descentbox, self.settings):
            w.configure(state="disabled")
        self.status.set("正在连接云端并加载模型…")
        horizon = 5 if self.short.get() else 10
        def post(kind, value):
            self.queue.put((kind, value))
        field_descent = self.descent.get()
        def worker():
            try:
                trial(dict(self.config), task, password, self.cancel, self.approved, post, horizon=horizon, field_descent=field_descent)
                result = "本次试跑已结束 · 请核对实物"
            except InterruptedError:
                result = "试跑已停止"
            except Exception as exc:
                result = f"试跑中止 · {exc}"
            post("done", result)
        threading.Thread(target=worker, daemon=False).start()

    def abort(self):
        if self.busy:
            self.cancel.set()
            self.approved.set()
            self.waiting = False
            self.go.configure(state="disabled")
            self.stop.configure(state="disabled")
            self.status.set("正在结束试跑并释放设备…")

    def close(self):
        self.closing = True
        if self.busy:
            self.abort()
        else:
            self.root.destroy()

    def poll(self):
        while True:
            try:
                kind, value = self.queue.get_nowait()
            except Empty:
                break
            if kind in ("photos", "review_photos"):
                round_number, photos = value
                if kind == "review_photos":
                    caption = f"第 {round_number} 轮结束后"
                else:
                    caption = "预览快照" if round_number == 0 else f"第 {round_number} 轮观测"
                self.photos = [tk.PhotoImage(data=base64.b64encode(b), format="png") for b in photos]
                for camera, view, photo in zip(("顶视", "腕部"), self.views, self.photos):
                    view.master.configure(text=f"{camera} · {caption}")
                    view.configure(image=photo, text="", width=0)
            elif kind == "plan":
                self.plan.configure(text=value)
            elif kind == "confirm" and not self.cancel.is_set():
                self.waiting = True
                if value == 0:
                    self.go.configure(state="normal", text="执行指令")
                    self.status.set("预览完成 · 确认桌面、目标方块及手臂周围情况后可执行")
                else:
                    self.go.configure(state="normal", text="执行下一步")
                    self.status.set(f"第 {value} 轮已停稳 · 确认方向和周围间隙后可继续")
            elif kind in ("log", "status", "done"):
                self.lines.append(value)
                if self.logwin and self.logwin.winfo_exists():
                    self.text.insert("end", value + "\n")
                    self.text.see("end")
                if not self.cancel.is_set() or kind == "done":
                    if kind != "log" or value.startswith(("正在", "第 ", "SSH ", "已达到")):
                        self.status.set(value if kind != "log" else value.split("步原始")[0].rsplit(" | 第", 1)[0])
                if kind == "done":
                    self.busy = self.waiting = False
                    if self.closing:
                        self.root.destroy()
                        return
                    self.go.configure(state="normal", text="预览指令")
                    self.stop.configure(state="disabled")
                    for w in (self.entry, self.shortbox, self.descentbox, self.settings):
                        w.configure(state="normal")
        if self.busy:
            self.elapsed.configure(text=f"本次已用 {int(time.monotonic()-self.started)} 秒")
        self.root.after(80, self.poll)


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
