# Optional production modules / 可选生产模块

This page lists upstream deployment sources for optional voice and 3D tools. These modules are installed separately from the Director core. No third-party installer or model is redistributed in this repository. / 本页列出可选配音和 3D 工具的上游部署来源。它们与导演核心分开安装；本仓库不再分发第三方安装包或模型权重。

## Official deployment links / 官方部署链接

| Module | Fixed source / version | License | Deployment / readiness |
|---|---|---|---|
| VoiceStudio desktop | [v0.5.6 release](https://github.com/debpalash/VoiceStudio/releases/tag/v0.5.6) · [Windows x64 installer](https://github.com/debpalash/VoiceStudio/releases/download/v0.5.6/VoiceStudio-Electron-0.5.6-win-x64.exe) · [official SHA256SUMS](https://github.com/debpalash/VoiceStudio/releases/download/v0.5.6/SHA256SUMS.txt) · [agent install guide](https://github.com/debpalash/VoiceStudio/blob/v0.5.6/docs/install/agent.md) | App: AGPL-3.0-only. The Windows asset is unsigned; keep Windows trust prompts visible. | Official Electron installer and runtime manager. Do not silently replace an existing install. |
| OmniVoice weights (VoiceStudio model) | [model page](https://huggingface.co/k2-fsa/OmniVoice) | Code: Apache-2.0; pretrained weights: CC-BY-NC. | Download only after the user accepts the non-commercial model terms in VoiceStudio. The pretrained model license is separate from the application license. |
| Hunyuan3D Shape and Paint | [source at commit `82920d643c0dc2f7bfd7255f45f62d386edfe60c`](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1/tree/82920d643c0dc2f7bfd7255f45f62d386edfe60c) · [official weights](https://huggingface.co/tencent/Hunyuan3D-2.1) · [official license](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1/blob/82920d643c0dc2f7bfd7255f45f62d386edfe60c/LICENSE) | Tencent Hunyuan Community License; usage restrictions apply. | Separate Python 3.10 and PyTorch 2.5.1+cu124 environment. Explicit license acceptance required. Do not replace the archive-modified integration source with upstream code without reviewing the recorded diff. |
| TripoSG | [official source](https://github.com/VAST-AI-Research/TripoSG) · [model files](https://huggingface.co/VAST-AI/TripoSG) · [revision used by archived manifest](https://huggingface.co/VAST-AI/TripoSG/tree/2c1c516d22d58db486a058d98d31bb6177344e06) | Model page: MIT. Verify all source dependencies separately. | Optional image-to-3D module; external GPU acceptance required. |
| Background removal | [rembg source](https://github.com/danielgatis/rembg) · [U2Net v0.0.0 model](https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx) | rembg: MIT; U2Net model manifest marks Apache-2.0. | Use this as the default candidate instead of bundling BRIA RMBG 1.4, whose non-commercial terms need a separate gate. |
| Blender portable | [official Blender 5.2.3 Windows x64 archive](https://download.blender.org/release/Blender5.2/blender-5.2.3-windows-x64.zip) · [license](https://www.blender.org/about/license/) | GPL-2.0-or-later. | Portable ZIP; detect `blender.exe` and run its version check before reuse. |

## Production paths and API handoff / 生产路径与 API 交接

The archived integration uses these loopback defaults: VoiceStudio `http://127.0.0.1:3900`, Hunyuan Shape UI `http://127.0.0.1:7860`, Paint API `http://127.0.0.1:7862`, TripoSG UI `http://127.0.0.1:7863`, and ComfyUI `http://127.0.0.1:8188`. The official Hunyuan API server script has a separate default port 8081. These are defaults only; an installer must detect port conflicts and persist the chosen endpoints. It must set model/cache paths from the user's selected model root and remove archive-era absolute paths before launch.

For VoiceStudio readiness, inspect `GET /health`, `GET /openapi.json`, `GET /models`, and `GET /models/install/status`. An empty install-job list is not sufficient: the selected model must report `installed: true`. Do not automatically start model generation during installation.

For 3D, readiness means the selected source/runtime/model paths exist, package versions match their fixed profile, compiled extensions import, and API health responds. It does not mean generated quality has been accepted. Shape and Paint should release GPU ownership between jobs. The upstream README reports roughly 10 GB for Shape, 21 GB for Paint, and 29 GB for combined Shape+Paint; 3090 and 5070 Ti output quality/VRAM settings require external production tests.

## Current candidate behavior / 当前候选行为

The three setup entry points include optional-module controls and a read-only readiness check. The manager can detect/reuse VoiceStudio 0.5.6, download the pinned VoiceStudio installer and leave it visible for the user, download and verify the Blender portable archive, and reuse/download the manifest-listed Hunyuan3D and TripoSG assets after the Hunyuan license gate. It does not silently upgrade a registered VoiceStudio install and never suppresses Windows trust prompts.

The installer does **not** yet provision the separate Hunyuan Python/PyTorch runtime or install the archive-specific Hunyuan/Tripo source trees. The Tripo source is a link for the external tester. VoiceStudio API and model readiness are only reported by the checker; installation does not start the service or fetch OmniVoice weights. These capabilities remain `EXTERNAL_TEST_REQUIRED` / `NOT_READY` until independently completed and verified.

The checker reports application registration, API endpoints, model file presence/optional SHA-256 checks, Blender executable presence, and Hunyuan runtime/source presence. It does not start services, load models, or make media. App launch, API health, model readiness, and GPU-tested state remain separate.

## External test checklist / 外部电脑测试

- Install or reuse VoiceStudio; confirm its version and effective data/model directories.
- Accept or decline the OmniVoice CC-BY-NC terms; verify `/models` and installation status, then produce a short CPU sample only if accepted.
- On a separate Python 3.10 / CUDA 12.4 environment, test Hunyuan Shape, Paint and TripoSG independently. Validate 3090 and 5070 Ti profiles separately.
- Verify Blender rendering with a synthetic scene, verify U2Net background removal, and test the API handoff from the Director UI.
- Confirm pause/resume, single-GPU ownership, failure recovery, upgrade and user-data preservation.

## Release state / 发布状态

Current status: `EXTERNAL_TEST_REQUIRED`. Three GUI candidates expose optional module controls and a readiness check. Blender archive install and asset download paths are wired; VoiceStudio uses a visible official installer; Hunyuan/Tripo Python runtime and source deployment remain incomplete. No optional module is marked production-ready until external API/model and hardware testing passes.
