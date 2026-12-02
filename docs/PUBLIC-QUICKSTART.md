# Director Studio — Public Candidate Quick Start / 公开候选快速开始

## What this package contains / 本包包含什么

This private release candidate provides three Windows setup entry points: Workbench only, Agent only, and combined. The setup executable is a bootstrapper and must stay beside the `Director-Workbench`, `Director-Agent`, and `component-management` folders. It is not a self-contained AI runtime bundle. Model weights and external production tools are not bundled.

本候选提供 Windows 工作台、Agent、联合安装三个入口。安装程序必须与 `Director-Workbench`、`Director-Agent`、`component-management` 文件夹放在同一候选目录中；它是安装引导程序，不是包含全部 AI 运行环境的单文件安装包。模型权重及外部生产工具不随包分发。

## Install / 安装

1. Extract the matching candidate folder to a writable location.
2. Start the matching setup executable. Select Workbench, Agent, or both.
3. Choose program and model folders. Existing model folders and tool paths can be supplied for reuse.
4. Review any third-party license shown by an optional module. Declining skips that module and does not accept terms on the user's behalf.
5. Run the optional-module readiness check and inspect the component states in the log.
6. Start the installed app from its generated shortcut or project launcher. A successful app launch does not mean every workflow, model, or GPU profile is ready.

1. 将对应候选文件夹解压到可写位置。
2. 启动对应安装器，选择工作台、Agent 或联合安装。
3. 选择程序目录和模型目录；可以填写已有模型目录和工具路径供复用。
4. 阅读可选模块展示的第三方许可。拒绝许可会跳过该模块，不会代用户接受条款。
5. 运行可选模块就绪检查，并查看日志中的组件状态。
6. 使用生成的快捷方式或项目启动入口启动应用。应用能够启动不代表所有工作流、模型或显卡配置均已就绪。

## Optional external tools / 外部工具

Use [OPTIONAL-MODULES.md](OPTIONAL-MODULES.md) for official links, pinned versions, licenses, API ports, and external validation steps. VoiceStudio remains an interactive vendor installation. Blender portable and selected model assets have installer paths. The Hunyuan Python/PyTorch runtime and archive-specific 3D source integration are not provisioned by this candidate. OmniVoice weights are not fetched automatically.

官方链接、固定版本、许可证、API 端口和外部验收步骤见 [OPTIONAL-MODULES.md](OPTIONAL-MODULES.md)。VoiceStudio 仍由用户通过可见的官方安装程序安装；Blender 便携版及选定模型素材已有安装入口。本候选不会部署 Hunyuan Python/PyTorch 运行环境及归档专用 3D 源码集成，也不会自动下载 OmniVoice 权重。

## Support state / 支持状态

The candidate source and setup entry points have static/self-test checks only in this handoff. Clean-Windows installation, API task handoff, real CPU voice output, Hunyuan/Tripo runtime, and RTX 3090 / RTX 5070 Ti production output remain external acceptance items. Do not report those as passed until evidence from the corresponding computer is recorded.

本次交接仅记录候选源码及安装入口的静态/自检结果。干净 Windows 安装、API 任务联动、真实 CPU 配音、Hunyuan/Tripo 运行环境及 RTX 3090 / RTX 5070 Ti 实际出片仍需外部验收；取得对应电脑证据前不得标记为通过。
