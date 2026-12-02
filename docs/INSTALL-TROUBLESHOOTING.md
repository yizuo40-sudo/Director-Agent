# Installation Troubleshooting / 安装排错指南

## Before retrying / 重试前

- Keep the full ZIP extracted in one writable folder; do not move the installer EXE alone.
- Check free space on both the application and model drives. Model downloads can be large.
- Review the installer log and component readiness report. A process starting does not mean every component is ready.
- Close only the Director app instance that belongs to this installation. Do not terminate shared ComfyUI, Ollama, Hermes, or other production services to clear a port.

- 将 ZIP 完整解压到可写目录；不要单独移动安装 EXE。
- 检查程序盘和模型盘的剩余空间；模型下载可能很大。
- 查看安装日志及组件就绪报告。进程启动不代表所有组件均已就绪。
- 只关闭属于本次安装的导演程序；不要为释放端口而终止共享 ComfyUI、Ollama、Hermes 或其他正式服务。

## Common issues / 常见问题

| Symptom | What to check |
|---|---|
| Installer cannot write files | Choose a user-writable application/model folder; avoid protected Windows directories. |
| Download pauses or fails | Resume from the installer; check network, proxy, free disk space, and the component's official source. Do not replace a hash mismatch with an unverified file. |
| Existing model is not reused | Confirm the selected model root, exact expected filename, size, and SHA-256 shown by the component manifest. |
| Port/API is unavailable | Check the component readiness report and port conflict; do not stop unrelated services. Configure the detected endpoint using the app's supported settings. |
| Voice or 3D extension is not ready | Follow [OPTIONAL-MODULES.md](OPTIONAL-MODULES.md). VoiceStudio installation/model consent is interactive; Hunyuan runtime/source integration needs manual setup and external validation. |
| Windows warns about an installer | Verify the official source and published checksum, then make your own trust decision. This project does not bypass Windows security prompts. |
| `App starts` but generation fails | Treat readiness as partial. Record the exact component status, workflow, and error; a launch check is not an inference or production acceptance. |

## Report a problem / 反馈问题

Use the repository's [bug report](../.github/ISSUE_TEMPLATE/bug_report.yml) or [hardware test report](../.github/ISSUE_TEMPLATE/hardware_test.yml). Include Windows version, GPU/VRAM, RAM, install mode, component status, and a short error excerpt. Remove usernames, private project paths, tokens, credentials, and private media before posting. Security vulnerabilities must use the private process in [SECURITY.md](../SECURITY.md), not a public issue.
