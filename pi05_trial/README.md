# 用一句中文指令试跑 Kinova Gen3

这个文件夹可以单独复制到实验室的 Windows 电脑。以「拿起蓝色方块」为例，Windows 采集顶视图、腕部图、七个关节角和夹爪开度，把它们连同原句通过 SSH 发给云端 π0.5。微调后的模型给出目标，Windows 端将目标缩小为一个低速短航点，通过 Kortex SDK 执行。手臂停稳后重新取图，再决定下一步。GPT、DeepSeek 和项目的 Harness 均不参与这条控制链。

## Windows 日常操作

下载[Windows 桌面试用包](https://github.com/YellowSubmariner/JARVIS-An-Embodied-Co-Creator/releases/download/pi05-desktop-v0.2.0-rc1/jarvis-arm-desktop-windows.zip)，解压到单独的新文件夹，双击 **开始试抓.cmd**。这条入口直接启动试跑窗口。现场录制程序可以一直关着；试跑窗口会自行打开相机和 Kortex 连接。

1. **首次设置一次。** 如果窗口要求选择解释器，请选现场 Kortex 环境的 `python.exe`。缺少相机组件时点“是”安装。第一次预览会打开“连接设置”，粘贴 AutoDL 的 SSH 登录命令，或沿用 Windows OpenSSH 的服务器别名；使用专用 SSH 私钥时点“选择”指定已有的文件。点“保存”。桌面模式使用 SSH 密钥或 ssh-agent 登录。
2. **输入指令并点“预览指令”。** 例如“拿起蓝色方块”。窗口会显示加载进度、用时、两张取景快照和计划位移。机械臂凭据会按 IP 与用户名从当前 Windows 用户的凭据管理器读取；没有对应记录时，窗口会要求输入本次密码。
3. **确认后点“执行指令”。** 使用同一个云端模型进程重新取图后执行。默认速度上限 1°/s、单轮最多 4°、最多 80 轮。“只走一轮”可以在预览前勾选。点“停止试跑”或关闭窗口会请求取消并释放设备；紧急情况使用现场实体急停。画面是执行前快照，抓取结果看现场实物。
4. 如需排错，点“日志 → 复制日志”。再次试跑时，直接双击同一个入口；连接设置保存在当前用户的 `%LOCALAPPDATA%\JarvisArmTrial`。设置文件仅保存连接选项、解释器和密钥路径。

这个独立包基于本地候选分支。已发布的 v0.1.0 ZIP 是之前的命令行版本；保留 Windows 上已修改的现场目录，两个文件夹可以并列使用。

## 五步窗口试验（本地候选）

现场 12 月 6 日的记录显示，前四轮已到位，第五轮在预测检查阶段退出。现场 Windows 诊断版另有状态 9 等待、丢弃陈旧夹爪目标和逐轴报错；保留该版本，以现场代码为合并基线。下面是本地候选的变更，前面链接的桌面 RC1 安装包尚不包含此项。

- 命令行用 `--horizon 5`，本地候选桌面端勾选“试验五步窗口”。默认仍是 10。模型每次生成 50 步，整块先验形状和有限值；选择五步时逐项检查第 1–5 步、取第 5 步为目标，预览、判断与日志使用同一窗口。原本的关节、夹爪约束仍生效。
- 在现场原有 SSH 配置生效的终端运行 `python blue_replay.py --compare-windows`。该工具独立运行，不连接设备。每个同时有 10 步示范的起始帧只做一次固定种子的模型推理，保存前十步原始预测与示范。单独核对标签可加 `--labels-only`。
- 报告默认写入当前目录的新 `blue-windows-时间.jsonl`。分别报告同起点的模型/示范关节拒收率、夹爪拒收率及两者并集，同时列出示范各自完整窗口分母。只有出现末尾 summary 才算跑完；无 GPU 的报告仅包含示范统计。
- 接近方向取示范首次合爪之前、两个窗口均有至少一个关节移动 1° 的相同帧，用七维关节位移点积是否大于零和 J2 平均绝对误差作近似。它不能测量末端与方块的相对位置。合爪时机按夹爪位置高出示范初始值 10 个百分点且连续两帧超过阈值计算，五步与十步分别对齐到帧号 t+5、t+10。报告偏早/偏晚的毫秒数；未检出或起始即闭合时不给出时差。这些都是原始预测的离线指标。
- 五步试验的通过条件应同时看越界率下降、接近方向合理、合爪时机保持。8–10 秒的真实闭环还要复查现场已有的取图、推理、航点运动和就绪等待计时。关节尚未停稳时保持设备检查，恢复过慢时重新观察后再决定夹爪动作。

## 现场失败后的诊断

团队在 Windows 现场版上报告蓝块抓取失败、等待数分钟、三轮只移动很小幅度。本地候选修改基于公开标签 `pi05-trial-v0.1.0`。现场版另有未取得的凭据读取、到位等待、SSH 退出提示和日志修改；合并应以现场源码为准。桌面试用包包含本节的诊断工具与参数。

**已有现场版可以独立运行离线诊断。** 只需取本目录的 `blue_replay.py`，在现场原有 SSH 配置生效的 PowerShell 中运行。这个脚本把自身通过 SSH 标准输入传给云端 Python，读取已部署的云端入口、验证集与权重，整个过程无需打开相机或登录机械臂。可传 `--host SSH别名`，必要时加 `--port 端口数字`。

```powershell
python .\blue_replay.py --labels-only
python .\blue_replay.py
```

第一条只读标签；第二条在支持 BF16 的 GPU 上加载一次 LoRA，用同一批验证图像比较模型预测。每条蓝块示范选起始帧、未来 10 步关节变化最大的帧和夹爪闭合量最大的帧。先看整条示范的最大关节偏移 `demo_max_excursion_deg`，再逐关节对照 `expert_deg` 和 `model_deg` 的方向、幅度，以及夹爪变化量（全行程的百分点）。`model_load_s` 是云端 Predictor 构造时间，`forward_s` 包含模型前后处理与推理。报告来自固定种子的少量验证帧，只能定位差异；真实桌面上的表现需要独立记录。

**在合并后的候选版上比较现场行为。** 下列命令在一个进程内加载模型、预览并等待输入。输入“执行”才会重新取图执行。预览动作立即弃用。诊断时保存终端输出即可，无需保存凭据或图像。

```powershell
.\jarvis-arm.cmd --execute --preview-first --reach --joint-speed 1 --rounds 3 "拿起蓝色方块"
```

- 启动计时从建立 SSH 到模型就绪。每轮分别输出取图/停稳、推理往返、执行与到位反馈。一次进程内各轮共享模型；分别运行 `--smoke`、预览、执行会分别加载。
- `--reach` 是待实测的执行参数。它保持关节速度上限、前 10 步 8° 原始拒收阈值、3 秒时效和 Kortex 航点校验，将单轮最大关节位移设为 4°，按实际位移分配 `max(1 秒, 2 × 最大位移 / 速度上限)`。例如在 1°/s 时，预测 0.2° 就计划 0.2°、1 秒；预测 6° 则计划 4°、8 秒。位移被缩小时，夹爪变化先按同一比例缩小，再按原有夹爪单轮限幅处理。省略 `--reach` 就使用下面的旧版单步参数。
- 日志分开打印模型第 10 步原始位移、受限目标、随后实际走出的位移和夹爪是否请求下发。第 50 步只打印作对照。原始位移大而实际小，检查限幅、到位反馈；原始第 10 步本身很小，结合第 50 步及验证示范判断是短期停顿、输入偏差还是模型预测偏小。
- 三轮用于测量，不设为整次抓取的成功标准。现场仍以蓝块被夹住并离开桌面作为成功依据。

## 1. 准备两台机器

| 位置 | 需要什么 | 负责什么 |
| --- | --- | --- |
| 实验室 Windows | 能登录 Gen3 的 Kortex Python 环境、OpenSSH 客户端、Astra 顶视相机、腕部 RTSP、可连云端的网络 | 读取双相机与反馈、检查动作、控制 Gen3 和 Robotiq 2F-85 |
| 团队云服务器 | 训练时的 LeRobot 环境、基础模型、10,000 步 LoRA、分词器、数据元信息、支持 BF16 的 CUDA GPU | 加载策略，一次预测未来 50 步；每个 SSH 会话加载一次 |

现场沿用采集示范时的相机位置和起始姿态。两路画面都应是 640×480 彩色图；用 Robot Console 核对画面后关闭取流，让试跑程序可以独占相机。首次运动时让现场操作员守在实体急停旁。程序没有桌面几何模型，航点通过校验后仍需观察周围物体。

## 2. 在 Windows 安装和配置

1. 旧版命令行用户可下载并解压[v0.1.0 Windows 试跑包](https://github.com/YellowSubmariner/JARVIS-An-Embodied-Co-Creator/releases/download/pi05-trial-v0.1.0/jarvis-arm-windows.zip)，或者克隆仓库。进入 `pi05_trial` 文件夹，在能看到 `jarvis-arm.cmd` 的目录打开 PowerShell。
2. 运行下面的安装命令。启动器依次查找 `JARVIS_KORTEX_PYTHON`、`%USERPROFILE%\Documents\KinovaKortex\work\kortex-env\Scripts\python.exe`、PATH 中的 `python`，检查 SDK 能否导入，然后安装相机依赖。团队现场使用的 Kortex SDK 版本是 2.8.0.post5。

   ```powershell
   .\jarvis-arm.cmd --setup
   ```

   如果提示找不到 SDK，指定你们**之前成功读取过机械臂状态**的那个解释器，再执行安装。例如把下面的路径换成现场实际路径。

   ```powershell
   $env:JARVIS_KORTEX_PYTHON = 'D:\KinovaKortex\work\kortex-env\Scripts\python.exe'
   .\jarvis-arm.cmd --setup
   ```

3. 在同一个 PowerShell 窗口填入 AutoDL 控制台显示的 SSH 登录信息。以下两行是占位示例；第一项填 `用户名@主机名`，第二项只填端口数字。

   ```powershell
   $env:JARVIS_SSH_HOST = '用户名@主机名'
   $env:JARVIS_SSH_PORT = '实际端口数字'
   ssh -p $env:JARVIS_SSH_PORT $env:JARVIS_SSH_HOST
   ```

   登录成功后输入 `exit` 返回 Windows。新开 PowerShell 时需要重新设置这两个环境变量。团队若已在 Windows 的 `%USERPROFILE%\.ssh\config` 配好包含 HostName、User、Port 的 `Host jarvis-gpu` 别名，可以直接使用该别名，跳过环境变量设置。SSH 提示输入的是云服务器的密码；程序稍后提示的“现场 Kortex 密码”是机械臂账户的密码。

## 3. 从无动作检查到抓取

在同一个窗口按顺序运行。每一行是一次独立启动，看到预期结果后再进行下一行。

| 步骤 | PowerShell 命令 | 预期结果 |
| --- | --- | --- |
| 1. 检查云端 | `.\jarvis-arm.cmd --check` | 返回 checkpoint、训练契约、`cuda` 和 `bf16`。后两项都为 true 才能运行模型 |
| 2. 检查实际数据 | `.\jarvis-arm.cmd --sample` | 打印验证帧号和输入张量形状。可在无 GPU 模式运行 |
| 3. 验证完整推理 | `.\jarvis-arm.cmd --smoke` | 用真实蓝块验证帧运行模型，返回 `shape: [50, 8]` 与第一个预测动作。前三步均无需连接机械臂 |
| 4. 预览现场指令 | `.\jarvis-arm.cmd --joint-speed 1 "拿起蓝色方块"` | 读取真实机械臂与相机，打印限幅后的目标、计划步长、速度上限和航点时长。该模式没有运动调用 |
| 5. 执行单轮 | `.\jarvis-arm.cmd --execute --joint-speed 1 --rounds 1 "拿起蓝色方块"` | 一次预热后重新观察，最多执行一个短航点及一次夹爪调整，然后结束。模型给出保持姿态时可以没有明显运动 |
| 6. 连续试抓 | `.\jarvis-arm.cmd --execute --joint-speed 1 "拿起蓝色方块"` | 每轮根据最新观测重新推理，默认最多 80 轮。看到蓝块被夹住并离开桌面后按 Ctrl+C 结束并记录结果 |

也可仅输入 `.\jarvis-arm.cmd --execute --joint-speed 1`，再在提示处输入指令。程序原样传入中文；训练集中「拿起蓝色方块」有 7 条示范，适合先复现。要测试指令泛化，可以在相同布局下另试「把手臂移到蓝色方块那里并抓取」。程序没有自动识别抓取成功的模块，轮数用尽时需要现场判断。

## 4. 慢速动作怎样生成

模型输出 50 行，每行是 7 个绝对关节目标（弧度）和 1 个归一化夹爪位置。训练数据为 20 Hz。现场采用“动一小段、停稳、再观察”的方式，避免把 50 行一次性发给机械臂。

1. 检查整个数组形状及数值，再检查前 10 行。前 10 行中任一关节与观测值相差超过 8°，或夹爪超出允许的轻微数值误差，整轮退出。8° 是原始预测的拒收阈值。
2. 取第 10 行作为方向参考。假如七个关节里最大位移为 6°，就将七个关节的位移都乘以 1.5/6。例如 +6°、−4° 会变为 +1.5°、−1°。到发送前再读一次反馈，保证航点相对最新实测关节的位移也受限。
3. 把目标角从弧度换成 Kortex 使用的度数，在每个关节的 `maximum_velocities` 字段写入速度上限，同时设置 `duration`。速度单位是 °/s，时长单位是秒。[Kinova AngularWaypoint 字段说明](https://github.com/Kinovarobotics/Kinova-kortex2_Gen3_G3L/blob/master/api_python/doc/markdown/messages/Base/AngularWaypoint.md)
4. 调用 `ValidateWaypointList`。只有反馈通过后才调用 `ExecuteWaypointTrajectory`，等待结束通知并核对实测角度。夹爪随后用实测开合预测值近似位置目标，每轮最多改变全行程的 4%。夹爪位置限幅不等于夹持力控制。
5. 停稳后等待一帧新的腕部画面，计入训练导出记录的 601 ms 接收延迟，再取顶视图和状态。执行模式在发送航点前拒收超过 3 秒的观测。这个时限约束**动作开始前**的信息新鲜度，航点本身可以运行 6 秒或 12 秒。

| `--joint-speed` | 每关节请求速度上限 | 每个已发送关节航点的时长 | 每轮最大关节位移 |
| --- | --- | --- | --- |
| `2`（默认） | 2°/s | 3 秒 | 1.5° |
| `1`（首次上机示例） | 1°/s | 6 秒 | 1.5° |
| `0.5` | 0.5°/s | 12 秒 | 1.5° |

支持 0.5 至 2 之间的小数，航点时长等于 6 除以设定速度。实际关节速度可能更低，每轮还包括取图、推理和状态读取。若最大关节差不超过 0.15°，程序跳过关节航点，但仍可根据反馈调整夹爪。

## 5. Kinova 拒绝执行时怎么查

| 看到的结果 | 含义和处理 |
| --- | --- |
| `Kortex 拒绝航点` | 看同一条日志中的位移、速度、时长和控制器原始错误。若错误指出速度或加速度不合适，用 `--joint-speed 0.5 --rounds 1` 重新预览后再做单轮测试。若提示位置限制、错误起点或模式，按错误检查关节姿态、设备状态和控制模式。失败的航点不会自动重发 |
| `Kortex 中止了航点` 或等待超时 | 控制器已经收到运动请求。程序结束本轮并请求停止。先检查机械臂面板、障碍物和急停状态，保存当时的控制器错误 |
| `预测超出本轮试运行范围` | 模型原始目标在前 10 步已超出契约。核对起始姿态、相机身份、观察角度和关节单位。此时降低 SDK 速度不能修正原始预测 |
| `预测已过期` 或观测超过 3 秒 | 检查推理延迟、网络和相机帧龄。程序丢弃迟到结果，下一次试跑重新取图 |
| `AutoDL needs a visible BF16 CUDA GPU` | 用 `--check` 查看设备状态，再在 AutoDL 控制台确认启动模式；`--sample` 可独立检查输入预处理 |
| 找不到 Astra、腕部断流或分辨率不对 | 关闭其他取流程序，确认两路为 640×480；用 `--top "设备名称"` 或 `--wrist "rtsp://机械臂IP/color"` 指定现场设备 |
| 机械臂连接失败或未处于可执行状态 | 默认 IP 为 `192.168.1.10`、用户名为 `admin`。可用 `--ip` 和 `--username` 修改。用已验证的 Kortex 环境检查网线、登录与设备状态 |

Ctrl+C 会退出试跑；进入运动阶段后，程序在退出时请求 Kortex Stop。失联时控制器可能先完成已经接收的短航点。紧急情况使用现场实体急停。记录一次失败时，请保留指令、轮次、速度设置、完整错误和当时桌面布局，这些信息可以区分模型预测、网络时效与控制器拒绝。

## 6. 维护与交接

| 文件 | 在哪里使用 | 负责什么 |
| --- | --- | --- |
| `jarvis-arm.cmd` | Windows | 选择 Kortex Python，处理 `--setup`，启动 `python -m pi05_arm` |
| `pi05_arm/__main__.py` | Windows | 解析指令与参数，建立 SSH 会话，区分预览和执行，拒绝过期或错序的回复 |
| `pi05_arm/cameras.py` | Windows | 采集 Astra 和腕部图像，按时间戳选择停稳后的帧 |
| `pi05_arm/robot.py` | Windows | 状态单位转换，向量限幅，设置速度与时长，校验并下发关节及夹爪命令 |
| `pi05_arm/cloud.py` | 云服务器 | 校验数据与 checkpoint、加载 LoRA、处理观测、返回动作块 |
| `pi05_arm/tests/test_trial.py` | 开发机 | 使用模拟控制器测试限速、时效、拒收和夹爪行为；安装 Kortex SDK 后也检查真实 protobuf 消息 |

SSH 上的每行请求是一个 JSON 对象，包含 `id`、`task`、`state`（8 个数）、`observation.images.top` 与 `observation.images.wrist`（Base64 JPEG）。响应包含相同的 `id` 和 `actions`。模型日志走 stderr；stdout 只传协议消息。关节角在进入模型前按训练参考角展开，夹爪实测百分比除以 100 转为 0–1。

团队现有云端根目录是 `/root/autodl-tmp/jarvis`。启动器执行 `lerobot/.venv/bin/python -u instruction_arm/cloud.py`，读取 `jarvis_pi05_lora/verify_dataset.py`、`datasets/lerobot_20261119_8tasks_225905` 和 `runs/pi05_lora_10000/checkpoints/010000/pretrained_model`。基础权重位置由 adapter 配置给出。只调整现场速度时更新 Windows 文件夹即可。若更新云端 Python 入口，可从本文件夹执行以下命令（使用上文配置好的 SSH 环境变量），随后运行 `--check` 和 `--smoke`。

```powershell
scp -P $env:JARVIS_SSH_PORT .\pi05_arm\cloud.py "${env:JARVIS_SSH_HOST}:/root/autodl-tmp/jarvis/instruction_arm/cloud.py"
```

测试在本文件夹内执行。若已设置 `JARVIS_KORTEX_PYTHON`，可运行以下命令；未设置时将第一项替换成对应解释器路径。用例中的控制器是模拟对象，不会登录设备。

```powershell
& $env:JARVIS_KORTEX_PYTHON -m unittest discover -s pi05_arm/tests -v
```
