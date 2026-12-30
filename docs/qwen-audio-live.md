# SIM7600 电话语音方案与对比测试

在工作台顶部的「电话语音方案」中选择。每个任务保存自己的选择，切换只影响之后创建的任务及实时电话。页面刷新后默认选 A。两种方案共用现有的 8767 硬件服务，一次只运行一路通话。

| 方案 | 通话中的语音处理 | 数据与依赖 |
| --- | --- | --- |
| A 原方案 `legacy` | 本地 SenseVoice 识别、工作台当前文本模型决策、本地 Matcha/Vocos 合成 | 沿用本地音频文件、转写与原有文本模型设置。无需配置千问 |
| B 千问 `qwen_live` | 北京地域 Qwen Audio Live 双向流式语音，支持对方插话 | 任务目标及实时通话音频发送至百炼。工作台保存转写和事件，不另存通话 WAV |

B 的实时电话直接使用千问。通过「开始执行」创建的普通任务仍由原有文本模型规划，获授权执行拨号或接听时才连接千问。通话期间千问只负责交流、询问与核对，不会执行云端委派的设备操作或交易。接听沿用原有 `phone.answer` 审批流程，未增加常驻自动接听。浏览器录音和原询问控制台保持原有行为。

## 在已有 Docker 工作台上启用 B

1. 保留 [原来的工作台及硬件配置](autonomous-agent.md)，包括现有 Kimi 和硬件密钥文件。确保 Windows 原生 8767 服务可用，不要同时用 CLI 占用串口。
2. 准备 [百炼北京地域的工作空间和 API Key](https://help.aliyun.com/zh/model-studio/qwen-audio-live)，确认账号能调用 Live 服务。将 Key 单独写到 `local-data/agent/qwen-live-key.txt`，UTF-8 单行，仅给运行服务的账号读取权限。该路径和 `.env` 已排除在 Git 与镜像构建上下文之外。
3. 在仓库根目录现有的 `.env` 中加入以下两项。填业务空间 ID，保留原有的其他变量。

```dotenv
DASHSCOPE_WORKSPACE=替换为北京业务空间ID
QWEN_LIVE_VOICE=zhixia
```

也可使用 `DASHSCOPE_API_KEY`，非空环境变量优先于密钥文件。请勿将密钥填到任务目标、聊天或截图中。修改环境变量后要重新创建工作台容器。

```powershell
docker compose -f compose.agent.yml up -d --build console
```

打开 [工作台](http://127.0.0.1:8765)，选择 B，点击「测试千问连接」。该操作建立会话、检查配置确认并关闭，不会访问串口、拨号或发送电话音频。**连接测试也可能计费**。拨打真实电话时，模型连接先于拨号建立，等待接听也会占用连接时间。以 [百炼账单和定价](https://help.aliyun.com/zh/model-studio/model-pricing) 为准。

只使用 A 时可跳过千问配置。B 显示「不可用」时按提示检查工作空间、密钥和依赖，更新密钥文件后点击「刷新配置」。显示「可选」仅表示本地配置可读，实际权限和网络由连接测试检查。

### Windows 原生工作台

先按 [原生运行步骤](autonomous-agent.md) 更新 `requirements-local.lock`、安装项目、重新构建前端并启动硬件服务。原生工作台不自动加载 `.env`。在项目根目录同一 PowerShell 会话中设置环境变量，然后启动工作台。若 8766 已运行，先停止旧工作台。

```powershell
$env:DASHSCOPE_WORKSPACE = "替换为北京业务空间ID"
$env:QWEN_LIVE_API_KEY_FILE = (Resolve-Path .\local-data\agent\qwen-live-key.txt).Path
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/start-workbench.ps1
```

原生工作台访问 [8766](http://127.0.0.1:8766)。请只启动一种工作台，避免争用设备。

## 对比同一个电话任务

1. 使用已同意测试、转写和云端处理的号码。选 A，展开「SIM7600 实时电话」，填写号码和目标，例如「确认周五下午的预约时间，复述最终时间，不代为预约」。点击拨打会产生真实电话。
2. 对方先说「周五下午三点」，在助手复述时插话「改成四点」，检查旧播报是否停止、助手能否复述四点。再测试短暂停顿、手动打断和对方挂断。必要时用「挂断电话」立即结束。
3. 等电话释放，选 B，用同一个号码、目标和话术重复测试。B 通话中也可以说「停止测试」「挂断电话」或「结束通话」。语音结束依赖转写成功。界面默认通话上限 120 秒。
4. 展开「通话对比」。每列显示该方案最近查看的记录，重新打开历史电话任务即可替换该列。刷新页面后可依次打开两条任务恢复对比。任务中的 `phone_ended` 事件持久保存测量值。

| 指标 | 解释 |
| --- | --- |
| 首包 `first_audio_ms` | 从硬件服务开启 PCM 到接受首段下行音频。反映开场等待，不含等待接听和预连接时间，无法代表每轮回复或听筒端延时 |
| 打断信号 `interruptions` | 都包括手动打断，A 还统计语音能量触发，B 统计服务端打断。结合通话转写检查误打断 |
| 识别轮次 `turns` | A 按识别结果计数。B 按对方字幕增量合并，间隔约 0.8 秒分段，可能与自然轮次不同 |
| 服务用量 `usage_seconds` | B 收到的服务端用量。服务提前断开时可能不完整，不能用来核算最终费用 |

如果千问初始化失败，系统不会执行拨号或接听，也不会切换到 A。通话中断线会尝试释放电话，不会自动重拨。遇到「电话释放未确认」或工具状态 `unknown`，先在 SIM7600 调试页核实通话状态。

## API 与新适配器

- `GET /api/phone/providers` 只做本地检查。连接测试用 `POST /api/phone/providers/qwen_live/test`。
- `POST /api/tasks` 和 `POST /api/phone/start` 均支持可选字段 `"voice_provider": "qwen_live"`。省略时为 `legacy`，未知值返回 422。POST 沿用工作台的 `X-Agent-UI: 1` 请求头和本地访问限制。
- `GET /api/phone` 查看通话状态与指标，`POST /api/phone/interrupt` 清理本次播报，`POST /api/phone/stop` 结束通话。

适配器实现 [DuplexProvider](../src/voice_agent/platform/duplex_types.py)，声明输入输出采样率、累计用量，并实现连接、开场、发送、接收、关闭。每通电话创建独立实例。工厂函数只做本地配置检查，网络连接留到 `connect`。在 [PROVIDERS](../src/voice_agent/platform/voice_providers.py) 注册工厂和展示信息，工作台会从接口读取选项。

[DuplexCall](../src/voice_agent/platform/duplex_call.py) 负责实时上传、事件处理和限速播放。SIM7600 侧是 8 kHz 单声道 PCM16LE，每帧 20 ms。千问侧上行 16 kHz、下行 24 kHz。打断时清空本地播放缓存和硬件队列，保持上行。手动打断后丢弃旧回复，收到新对方字幕或服务端打断时恢复播放。

[千问适配器](../src/voice_agent/platform/qwen_live.py) 连接服务 `qwen-audio-3.1-live`，设置前台模型 `qwen-audio-4.0-realtime-preview`、`duplex` 和客户端委派。协议参考 [客户端事件](https://help.aliyun.com/zh/model-studio/qwen-audio-live-client-events) 与 [服务端事件](https://help.aliyun.com/zh/model-studio/qwen-audio-live-server-events)。

安装本地工作台依赖后的离线回归命令如下。测试使用本地 WebSocket 和模拟硬件，既不需要云端密钥也不需要 SIM 卡。

```powershell
python -m pytest -q tests/test_qwen_live.py tests/test_duplex_pcm.py tests/test_duplex_phone.py
```
