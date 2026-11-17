# JARVIS Harness（交互 + 工具调用 + Memory 维护）

对应项目中的 **Harness 运行时框架**：夹在 LLM（当前使用 `deepseek-flash` / DeepSeek-V4.1-Flash）与机械臂/π0.5 策略之间，负责自然语言交互、工具门控、计划校验、执行核验与结构化记忆维护。

本阶段不依赖真实视觉和已微调好的 π0.5：桌面感知和机械臂先通过 `Perception` / `Arm` 协议接入 Mock，后续直接替换后端即可。

## 目录结构

```text
JARVIS-Harness/
  jarvis_harness/
    world.py      # 固定网格（拼图区/备料区/回收区）、积木编号跟踪、ASCII 渲染
    memory.py     # 持久化的三层记忆（核验场景快照、保护区、事件历史、用户笔记）
    backends.py   # Perception / Arm 协议、MockTable / MockArm、Pi05RemoteArm 占位
    tools.py      # 9 个工具 + 计划校验门控 + 逐步执行与重试/异常核验
    llm.py        # DeepSeekLLM（OpenAI 兼容接口）+ ScriptedLLM（离线测试）
    agent.py      # Harness 主循环（sync_scene → 上下文注入 → 工具调用循环 → 日志）
    voice.py      # 可选语音播报（macOS say / Windows SAPI）与麦克风识别占位
    cli.py        # 交互式命令行（支持模拟人工摆积木与故障注入）
  layouts/
    house_a.json  # 示例布局 A
    house_b.json  # 示例布局 B
  tests/
    test_harness.py
```

## 快速开始

确保已安装 `openai` 并设置 `DEEPSEEK_API_KEY`：

```bash
cd /Users/Jarvis/JARVIS-Harness
python3 -m jarvis_harness --layout house_a
```

常用参数：
- `--layout house_b`：切换初始布局
- `--tts`：开启系统语音播报
- `--model deepseek-flash`：指定模型（默认 `deepseek-flash`）

### 交互调试命令（模拟人工修改与机械臂故障）

在对话窗口中除了直接输入中文，还可以输入：
- `/grid`：查看当前桌面与保护区
- `/memory`：查看注入给 LLM 的 Memory 状态块
- `/move C2 D3`：模拟人手把积木从 `C2` 移到 `D3`（下次对话会自动检测并保护 `D3`）
- `/add blue D3` / `/remove A2`：模拟人手增减积木
- `/inject miss`（或 `wrong`、`drop`）：给下一次机械臂取放注入故障，验证重试与异常中止
- `/reset`：重置桌面和 Memory

## 运行离线测试

```bash
cd /Users/Jarvis/JARVIS-Harness
python3 -m unittest discover -s tests -v
```

## 后续对接微调组（π0.5 + 视觉）

1. **机械臂 + π0.5**：实现 `jarvis_harness/backends.py` 中的 `Pi05RemoteArm`（调用云端或 4090 上的 policy server），保持 `make_instruction(color, from_cell, to_cell)` 与微调组训练时的任务文本句式一致。
2. **视觉感知**：实现 `Perception.observe() -> dict[str, str]`（返回 `{格子: 颜色}`），替换 `MockPerception`。Harness 内部的积木编号跟踪、人工修改检测、保护区和计划校验无需改动。
