"""轻量语音输入输出（可选）。

不强绑定重型语音库：
- TTS：macOS 使用系统 ``say``，Windows 使用 PowerShell ``System.Speech``；
- ASR：若安装了 ``SpeechRecognition``（或后续接入 Whisper / 阿里 / 讯飞），可开启语音输入。
"""
from __future__ import annotations

import platform
import shutil
import subprocess


class Speaker:
    """非阻塞或短句语音播报。"""

    def __init__(self, enabled: bool = False):
        self.enabled = enabled
        self._system = platform.system()

    def say(self, text: str) -> None:
        if not self.enabled or not text.strip():
            return
        try:
            if self._system == "Darwin" and shutil.which("say"):
                subprocess.run(["say", text], check=False)
            elif self._system == "Windows" and shutil.which("powershell"):
                escaped = text.replace("'", "''")
                cmd = (
                    "Add-Type -AssemblyName System.Speech;"
                    f"(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{escaped}')"
                )
                subprocess.run(["powershell", "-NoProfile", "-Command", cmd], check=False)
        except OSError:
            pass


def listen_once(prompt: str = "请说话...") -> str | None:
    """尝试用麦克风识别一句中文；未安装语音识别库时返回 None。"""
    try:
        import speech_recognition as sr  # type: ignore
    except ImportError:
        return None
    recognizer = sr.Recognizer()
    with sr.Microphone() as source:
        print(prompt, flush=True)
        audio = recognizer.listen(source, timeout=5, phrase_time_limit=10)
    try:
        return recognizer.recognize_google(audio, language="zh-CN")
    except Exception:
        return None
