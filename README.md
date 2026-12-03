# AI 短剧导演 Agent｜Director Agent

[![CPU Core CI](https://github.com/yizuo40-sudo/Director-Agent/actions/workflows/cpu-core-tests.yml/badge.svg?branch=main)](https://github.com/yizuo40-sudo/Director-Agent/actions/workflows/cpu-core-tests.yml)

**用自然语言规划短剧剧本、分镜、人物与镜头，并安排审核、返修和交付。** 面向 AI 短片、AI 短剧与本地视频制作流程的导演 Agent；具体生成能力取决于你配置的模型和工作流。

**Your Personal Local AI Film Studio — No Node Wiring. From Idea to Film.** · [English](README.en.md)

> **v4.0.0-beta.1 · Pre-release** — 面向外部安装与创作测试。当前候选尚未完成干净 Windows 电脑、RTX 3090、RTX 5070 Ti 和端到端成片验收。模型、第三方组件和生产能力状态会因本机安装而异。

![Director Agent 对话创作界面](docs/screenshots/chat-composer.png)

*原生产版本说明书中的操作界面截图，含原手册步骤标注；不是 V4 实测界面。*

**完整图解手册：** [中文 PDF](docs/manuals/Director-Agent-User-Guide-zh-CN-public.pdf) · [English PDF（机器翻译 Beta 草稿）](docs/manuals/Director-Agent-User-Guide-en-public.pdf)。

## 让 AI 导演协助安排制作

Director Agent 将创意制作过程组织为分阶段的工作：讨论方向、整理剧本和分镜、准备人物与场景资产、安排镜头生成、逐项审核和返修，最后整理交付。你可以在关键环节逐步确认，也可以使用自主制作流程；实际自动化程度取决于已配置的模型、工作流和媒体工具。

它保留任务状态与恢复、资产复用、指定镜头返修，以及与 Director Workbench 的本机 API/MCP 协作入口。安装程序能启动不代表这些外部组件已安装或生产链已验收。

## 两种创作方式

- **Director Agent**：通过对话安排项目流程、生成任务并跟踪审核与恢复。
- **[Director Workbench](https://github.com/yizuo40-sudo/Director-Workbench)**：在可视化工作台中管理素材、人物和镜头，并操作图像/视频工作流。

Agent 可单独安装并连接已有 Workbench；也可选择联合安装包。Agent 本身不包含大型模型权重。

## 操作界面

| 对话与审核 | 任务进度与操作 | 指定镜头返修 |
|---|---|---|
| ![Agent 对话创作](docs/screenshots/chat-composer.png) | ![Agent 任务进度](docs/screenshots/task-progress-actions.png) | ![镜头返修控制](docs/screenshots/shot-revision-controls.png) |

截图来自原生产版本图解手册，展示的是手册中的历史界面与标注，不代表 V4 验收结果。完整公开版中英文图解手册已放在 [`docs/manuals/`](docs/manuals/)，保留原操作步骤，并对私人项目内容作了遮蔽或通用化处理。

## 下载测试版

| 版本 | 安装包 | 适合人群 |
|---|---:|---|
| Director Agent | 22.66 MB | 希望用对话安排制作，并已拥有或计划另装 Workbench 的用户 |
| Director Studio 联合包 | 23.87 MB | 希望同时获取 Agent 与 Workbench 安装入口的用户 |

**[下载 Director Agent · 22.66 MB](https://github.com/yizuo40-sudo/Director-Agent/releases/download/v4.0.0-beta.1/Director-Agent-V4-External-Test.zip)** · **[下载 Director Studio 联合版 · 23.87 MB](https://github.com/yizuo40-sudo/Director-Workbench/releases/download/v4.0.0-beta.1/Director-Studio-V4-External-Test.zip)** · [Workbench · 1.29 MB](https://github.com/yizuo40-sudo/Director-Workbench/releases/download/v4.0.0-beta.1/Director-Workbench-V4-External-Test.zip)

以上仅为程序分发包大小，不包含模型。联合安装主要模型及 Ollama 组件的预估下载量约 **126.4 GB（约 117.7 GiB）**，另有运行环境和按需组件；实际容量随选择而变化。下载前请预留充足磁盘空间、稳定网络，并阅读各模型与第三方软件的许可。

## 安装与使用

1. 从 Release 下载 Agent ZIP，并完整解压到可写目录；不要单独移动 EXE。
2. 启动解压目录中的安装程序，选择程序目录和模型目录。
3. 让安装器检查本机已有环境和模型；按需选择补齐组件，并阅读、接受相应许可。
4. 安装完成后查看环境自检结果，再启动 Agent。
5. 在 Agent 设置中连接本机 Workbench API。没有 Workbench 时，可使用联合安装入口或先安装 Workbench。

模型权重不随 ZIP 提供。ComfyUI、Ollama、导演语言模型、图像/视频模型、FFmpeg、配音、字幕及 3D 组件的自动安装与复用状态请查看 [组件清单与限制](docs/OPTIONAL-MODULES.md) 及安装器自检；未显示“已验证”的组件不要视作就绪。

## 组件兼容概览 / Component compatibility

| 组件 | 安装器行为 | 手动步骤与当前限制 |
|---|---|---|
| 独立 Python 运行环境 | 安装器为项目配置独立运行环境，普通用户无需自行安装 Python。 | Agent 固定 Python 3.14；Workbench 固定 Python 3.12.14。 |
| ComfyUI、核心模型、Ollama | 组件管理器按固定清单检测并复用匹配文件，或安装清单中已接入的组件。 | 大模型权重单独下载；须查看组件就绪状态和许可。尚未完成干净电脑与 GPU 出片验收。 |
| FFmpeg、ASR、字幕 | 安装器可检查已有路径及清单中接入的组件。 | 以安装器显示状态为准；不能据此推断所有媒体导出和识别流程均已验收。 |
| VoiceStudio 0.5.6 | 检测已有版本，或下载固定版本的官方安装程序并可见启动。 | 用户完成厂商安装步骤。Director 安装器不下载 OmniVoice 权重；须在 VoiceStudio 中接受其模型许可。API/模型尚未完成 V4 生产验收。 |
| Blender 5.2.3 便携版 | 可下载固定版本官方压缩包、校验文件，并检测/复用匹配的 Blender。 | 渲染结果尚无外部生产验收。 |
| Hunyuan3D / TripoSG | 在来源和许可门禁允许时，检测/复用或下载清单中的模型资产。 | 不会自动安装独立 Hunyuan Python/PyTorch 环境及归档专用源码集成；外部验证前请视为未就绪。 |
| 抠图、其他 3D 与上色工具 | 就绪检查只报告已存在或清单已接入的组件。 | 缺失或未验证模块需按官方说明手动配置，不应视为已就绪。 |

产品版本为 `v4.0.0-beta.1`；内部 Python 软件包版本仍为 `director-agent-v2 0.1.0` 与 `director-workbench 0.1.0`，两者不代表产品版本。安装器会配置应用所需的独立 Python 环境。版本维护方式见[更新记录](CHANGELOG.md)，扩展详情见[可选模块说明](docs/OPTIONAL-MODULES.md)。

## 硬件与测试状态

- Windows x64 是当前安装目标。具体内存、显存和磁盘需求取决于所选模型、分辨率及工作流。
- RTX 3090 24 GB 与 RTX 5070 Ti 16 GB 是实验适配目标，尚未完成外部实机生产验收；请在反馈中附上显卡、显存和内存信息。
- CPU/隔离环境检查不等同于真实 GPU 生成或成片验收。
- 配音、3D、渲染、上色等属于按需扩展；未实测的能力会标记为未验证。

## 反馈与安全

安装问题见[安装排错指南](docs/INSTALL-TROUBLESHOOTING.md)，版本变化见[更新记录](CHANGELOG.md)，代码贡献见[CONTRIBUTING.md](CONTRIBUTING.md)。安全漏洞请通过[私密安全报告](SECURITY.md)提交，不要公开发布漏洞细节。


欢迎提交安装体验、硬件兼容和创作流程反馈。请先查看 [已知限制](docs/PUBLIC-QUICKSTART.md)，并使用 [Bug 报告](https://github.com/yizuo40-sudo/Director-Agent/issues/new?template=bug_report.yml) 或 [硬件测试反馈](https://github.com/yizuo40-sudo/Director-Agent/issues/new?template=hardware_test.yml)。只分享你有权公开的作品；不要上传私人素材、API 密钥、访问令牌或完整日志中的个人路径。

## 许可与第三方组件

本项目原创代码与文档采用 Apache-2.0，见 [`LICENSE`](LICENSE)。第三方组件各自遵循其上游许可；模型权重与工作流可能另有使用限制。已核实部分仍需按其 NOTICE/许可保留，未核实的模型和外部文件不打包分发。模型权重不会放入 GitHub 核心下载。组件来源和未决项见 [`NOTICE`](NOTICE)；Beta 页面会明确标记尚未实测的扩展。

第三方来源与许可说明：[`NOTICE`](NOTICE)。



