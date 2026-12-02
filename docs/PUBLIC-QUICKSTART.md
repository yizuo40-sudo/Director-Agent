# Director Studio — v4.0.0-beta.1 Public Beta Quick Start / 公开测试版快速开始

## What this package contains / 本包包含什么

This **public beta** provides three Windows setup options: Workbench only, Agent only, or the combined Studio. Extract the complete ZIP and keep the setup executable beside the `Director-Workbench`, `Director-Agent`, and `component-management` folders. The setup is a bootstrapper, not a self-contained AI runtime bundle. Model weights and some third-party tools are downloaded or reused separately.

本**公开测试版**提供工作台、Agent、联合安装三种 Windows 安装选项。请完整解压 ZIP，并让安装程序与 `Director-Workbench`、`Director-Agent`、`component-management` 文件夹保持同级。安装程序是引导程序，不是包含全部 AI 运行环境的单文件包；模型权重和部分第三方工具需要另行下载或复用。

## Install / 安装

1. Download the selected ZIP from the v4.0.0-beta.1 Release and extract every file to a writable folder.
2. Start the matching setup executable. Do not move the EXE by itself.
3. Choose application and model folders. Supply existing model/tool directories when you want the installer to detect and reuse them.
4. Review each third-party license shown by an optional module. Declining a license skips that module.
5. Run the readiness check and review component states. An app launch alone does not prove that models, APIs, workflows, or GPU generation are ready.
6. Start from the generated shortcut or documented launcher.

1. 从 v4.0.0-beta.1 Release 下载对应 ZIP，并完整解压到可写目录。
2. 启动对应安装程序，不要单独移动 EXE。
3. 选择程序和模型目录；如需复用已有模型或工具，请提供其目录供安装器检测。
4. 阅读可选模块展示的第三方许可；拒绝许可会跳过该模块。
5. 执行就绪检查并查看组件状态。应用能够启动，不等于模型、API、工作流或 GPU 生成已就绪。
6. 使用生成的快捷方式或文档中的启动入口启动程序。

## Optional tools / 可选工具

See [OPTIONAL-MODULES.md](OPTIONAL-MODULES.md) for fixed sources, versions, licenses, API endpoints, and validation limits. VoiceStudio uses its visible official installer; OmniVoice weights require user acceptance in VoiceStudio and are not fetched by this setup. Blender portable detection/download is supported. Hunyuan3D and TripoSG asset detection/download may be available from the manifest, but their separate runtime/source integration is not fully provisioned. See the component table in the README before relying on these extensions.

固定来源、版本、许可证、API 地址和验证限制见 [OPTIONAL-MODULES.md](OPTIONAL-MODULES.md)。VoiceStudio 使用可见的官方安装程序；OmniVoice 权重需用户在 VoiceStudio 中接受许可后安装，本安装器不会自动下载。Blender 便携版支持检测和下载。Hunyuan3D 与 TripoSG 的清单资产可检测/下载，但独立运行环境和源码集成尚未完整部署。使用这些扩展前请查看 README 的组件兼容表。

## Known beta limits / Beta 已知限制

- Clean Windows, RTX 3090, RTX 5070 Ti, and end-to-end production output have not passed external acceptance.
- VoiceStudio API/model readiness, Hunyuan/Tripo generation, and rendering quality are not claimed as V4 production-verified.
- English PDF manuals are machine-translated beta drafts.
- Do not include private media, credentials, tokens, or unredacted personal paths in feedback.

- 干净 Windows、RTX 3090、RTX 5070 Ti 及端到端实际出片尚未通过外部验收。
- VoiceStudio API/模型就绪、Hunyuan/Tripo 生成及渲染质量不宣称为 V4 已验证生产能力。
- 英文 PDF 手册为机器翻译 Beta 草稿。
- 反馈中不要附带私人素材、凭据、令牌或未脱敏个人路径。
