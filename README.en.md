# Director Agent

**Your personal AI director.** Discuss an idea in natural language, then organize script and storyboard planning, cast and scene assets, shot generation, review, revisions, and delivery.

[中文说明](README.md) · **Your Personal Local AI Film Studio — No Node Wiring. From Idea to Film.**

> **v4.0.0-beta.1 · Pre-release** — For external installation and creative testing. A clean Windows install, RTX 3090, RTX 5070 Ti, and end-to-end film delivery have not yet passed acceptance. Readiness depends on the models, workflows, and media tools installed on each machine.

![Director Agent conversation interface](docs/screenshots/chat-composer.png)

*Interface capture from the original production user guide, including its instructional callouts. This is not a V4 test screenshot.*

**Illustrated manuals:** [Chinese PDF](docs/manuals/Director-Agent-User-Guide-zh-CN-public.pdf) · [English PDF (machine-translated beta draft)](docs/manuals/Director-Agent-User-Guide-en-public.pdf).

## An AI director for the production process

Director Agent organizes creative work into stages: discuss direction, prepare scripts and storyboards, organize cast and scene assets, schedule shot generation, review and revise selected work, and assemble delivery. You can confirm decisions at each step or use the autonomous workflow. Automation depends on configured models, workflows, and media tools.

The project includes task state and recovery, asset reuse, targeted shot revision, and a local API/MCP integration path to Director Workbench. An installer starting successfully does not mean external components are installed or the production chain has passed acceptance.

## Two ways to create

- **Director Agent** plans and tracks production through conversation.
- **[Director Workbench](https://github.com/yizuo40-sudo/Director-Workbench)** provides a visual workspace for assets, characters, shots, and image/video workflows.

Agent can be installed alone and connected to an existing Workbench, or obtained through the combined Studio package. Large model weights are not included.

## Interface previews

| Conversation and review | Task progress | Targeted shot revision |
|---|---|---|
| ![Agent conversation](docs/screenshots/chat-composer.png) | ![Agent task controls](docs/screenshots/task-progress-actions.png) | ![Shot revision controls](docs/screenshots/shot-revision-controls.png) |

These captures come from the original illustrated production guide and show its historical interface and annotations. They are not V4 acceptance evidence. Complete public Chinese and English illustrated manuals are in [`docs/manuals/`](docs/manuals/). Private examples have been generalized or masked.

## Beta downloads

| Package | Program archive | For |
|---|---:|---|
| Director Agent | 22.66 MB | Creators who want conversational production planning and have, or plan to install, Workbench |
| Director Studio combined package | 23.87 MB | Creators who want both Agent and Workbench installer entry points |

**[Download Director Agent · 22.66 MB](https://github.com/yizuo40-sudo/Director-Agent/releases/download/v4.0.0-beta.1/Director-Agent-V4-External-Test.zip)** · **[Download Director Studio combined package · 23.87 MB](https://github.com/yizuo40-sudo/Director-Workbench/releases/download/v4.0.0-beta.1/Director-Studio-V4-External-Test.zip)** · [Workbench · 1.29 MB](https://github.com/yizuo40-sudo/Director-Workbench/releases/download/v4.0.0-beta.1/Director-Workbench-V4-External-Test.zip)

These are program archives only; they do not include model weights. The main models and Ollama components for a combined installation are estimated at about **126.4 GB (117.7 GiB)** to download, with runtime dependencies and optional modules in addition. Actual space depends on selections. Check available disk space, network access, and each model and software license before installation.

## Install and get started

1. Download the Agent ZIP from Releases and extract the entire archive to a writable folder. Do not move the EXE out of the folder.
2. Start the installer, then choose the application and model folders.
3. Let the installer detect existing tools and models. Select missing components as needed and review and accept applicable licenses.
4. Review the environment check before starting Agent.
5. Connect Agent to the local Workbench API. If Workbench is not installed, use the combined installer or install Workbench first.

Model weights are not bundled. Check the installer and [component notes](docs/OPTIONAL-MODULES.md) for the status of ComfyUI, Ollama, the director language model, image/video models, FFmpeg, voice, subtitle, and 3D components. A component not marked **Verified** is not ready for production use.

## Hardware and test status

- Windows x64 is the current installer target. Memory, VRAM, and disk needs vary with the selected model, resolution, and workflow.
- RTX 3090 24 GB and RTX 5070 Ti 16 GB are experimental compatibility targets; external production acceptance is pending. Include GPU, VRAM, and system memory in reports.
- CPU or isolated checks are not equivalent to real GPU generation or end-to-end film acceptance.
- Voice, 3D, rendering, and color tools are optional extensions; untested capabilities remain marked unverified.

## Feedback and safety

Please share installation, hardware compatibility, and creative workflow feedback through [Bug report](https://github.com/yizuo40-sudo/Director-Agent/issues/new?template=bug_report.yml) or [Hardware test report](https://github.com/yizuo40-sudo/Director-Agent/issues/new?template=hardware_test.yml). Share only work you have permission to publish. Do not upload private media, API keys, access tokens, or unredacted logs containing personal paths.

## License and third-party software

Original project code and documentation are licensed under Apache-2.0; see [`LICENSE`](LICENSE). Third-party components retain their upstream licenses, and model weights and workflows may have additional restrictions. Keep verified third-party notices and licenses; do not bundle unverified models or external assets. Model weights are not included in GitHub core downloads. See [`NOTICE`](NOTICE) for third-party attribution and licensing notes. Untested extensions remain clearly marked in this beta.

Third-party acknowledgements and licensing notes: [`NOTICE`](NOTICE).
