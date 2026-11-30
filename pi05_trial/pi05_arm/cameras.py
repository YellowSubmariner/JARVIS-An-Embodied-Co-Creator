"""Read the named Astra and wrist RTSP continuously, synchronizing while the arm holds."""
import base64
import os
import threading
import time
from contextlib import ExitStack, contextmanager

WRIST_LAG = 0.601  # From the export's calibrated wrist receive delay (seconds).


class Feed:
    def __init__(self, capture):
        self.capture = capture
        self.condition = threading.Condition()
        self.latest = None
        self.error = None
        self.closed = threading.Event()
        if not capture.isOpened():
            capture.release()
            raise RuntimeError("相机打开失败，请关闭占用设备的 Robot Console 并检查连接")
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            while not self.closed.is_set():
                ok, frame = self.capture.read()
                stamp = time.monotonic()
                if not ok or frame is None:
                    raise RuntimeError("相机断流")
                if frame.shape != (480, 640, 3):
                    raise ValueError(f"请把相机配置为训练分辨率 640×480 RGB，收到 {frame.shape}")
                with self.condition:
                    self.latest = stamp, frame
                    self.condition.notify_all()
        except Exception as exc:
            with self.condition:
                self.error = exc
                self.condition.notify_all()
        finally:
            self.capture.release()

    def after(self, stamp):
        with self.condition:
            ok = self.condition.wait_for(
                lambda: self.error or (self.latest and self.latest[0] >= stamp), timeout=4
            )
            if self.error:
                raise self.error
            if not ok:
                raise TimeoutError("等待新相机帧超时")
            return self.latest

    def close(self):
        self.closed.set()
        self.thread.join(timeout=2.5)


@contextmanager
def cameras(name, url):
    import cv2
    from cv2_enumerate_cameras import enumerate_cameras

    matches = [d for d in enumerate_cameras(cv2.CAP_DSHOW) if d.name == name]
    if len(matches) != 1:
        raise RuntimeError(f"顶视相机 {name!r} 匹配到 {len(matches)} 台，请用 --top 传入唯一设备名")
    dev = matches[0]
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    with ExitStack() as stack:
        cap = cv2.VideoCapture(dev.index, dev.backend)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        cap.set(cv2.CAP_PROP_FPS, 30)
        top = Feed(cap)
        stack.callback(top.close)
        wrist = Feed(cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 2000
        ]))
        stack.callback(wrist.close)
        yield top, wrist


def observe(robot, feeds, task):
    import cv2
    from .robot import difference_deg

    # After every waypoint, keep the arm stationary until a wrist image exposed
    # AFTER settling arrives. Take a fresh top image/state during the same hold.
    deadline = time.monotonic() + 5
    while True:
        start = robot.state()
        held = time.monotonic()
        wrist_t, wrist = feeds[1].after(held + WRIST_LAG + 0.1)
        top_t, top = feeds[0].after(wrist_t)
        state = robot.state()
        if difference_deg(start, state) <= 0.5 and abs(start[-1] - state[-1]) <= 0.03:
            break
        if time.monotonic() >= deadline:
            raise ValueError("等待双相机期间姿态或夹爪仍在变化")
    if time.monotonic() - wrist_t > 0.2 or top_t - wrist_t > 0.2:
        raise ValueError("相机接收延迟过大")
    request = {"task": task, "state": state}
    for name, frame in (("top", top), ("wrist", wrist)):
        ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise RuntimeError("图像编码失败")
        request["observation.images." + name] = base64.b64encode(data).decode("ascii")
    return request, min(top_t, wrist_t - WRIST_LAG)
