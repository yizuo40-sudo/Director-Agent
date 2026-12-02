# Director 3D component sources and license gates

This file records the sources used by `director-3d-production-model-components.json`. Model weights remain separate downloads. The setup interface must show the applicable terms before it downloads or enables a gated component.

| Component | Fixed source | License recorded | Installer handling |
|---|---|---|---|
| Hunyuan3D 2.1 Shape and Paint | [Tencent Hugging Face snapshot](https://huggingface.co/tencent/Hunyuan3D-2.1/tree/0b94677654c57bb9a6b6845cd7b704ccf551d327) | Tencent Hunyuan 3D 2.1 Community License; snapshot also provides `LICENSE` and `Notice.txt` | Acceptance required for all 22 related model and notice records. Preserve the upstream Notice. The license text states territorial exclusions; show the original agreement in full. |
| TripoSG | [VAST-AI model snapshot](https://huggingface.co/VAST-AI/TripoSG/tree/2c1c516d22d58db486a058d98d31bb6177344e06) | MIT, as marked by the model repository | No acceptance checkbox required; retain attribution/license link in installed notices. |
| DINOv2 Giant | [Facebook model snapshot](https://huggingface.co/facebook/dinov2-giant/tree/611a9d42f2335e0f921f1e313ad3c1b7178d206d), [pinned DINOv2 license text](https://github.com/facebookresearch/dinov2/blob/81b2b6419385a321287de91e00282ef7cbd26f94/LICENSE) | Apache-2.0 | Pinned model and license file are included in the component manifest. |
| Real-ESRGAN x4plus | [Official v0.1.0 release asset](https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth), [project license](https://github.com/xinntao/Real-ESRGAN/blob/master/LICENSE) | BSD-3-Clause | Release URL, size, and isolated-download SHA-256 are fixed. |
| U2Net used through rembg | [Official rembg v0.0.0 release asset](https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx), [upstream U-2-Net license](https://github.com/xuebinqin/U-2-Net/blob/master/LICENSE) | Apache-2.0 | Release URL, size, and isolated-download SHA-256 are fixed. |
| BRIA RMBG 1.4 | [BRIA model card](https://huggingface.co/briaai/RMBG-1.4), [BRIA license terms](https://bria.ai/bria-huggingface-model-license-agreement/) | BRIA RMBG 1.4 non-commercial terms | Excluded from default installation. The current TripoSG app loads this dependency; any use needs a license choice before that input/background-removal path can be marked ready. |
| Blender | Existing Blender component manifest | GPL-2.0-or-later | Detect and reuse the existing installation. Do not reinstall when version verification passes. |

## Reproducibility boundary

The model file sources, revisions, expected sizes, SHA-256 values, installation-relative paths, and license links are in the adjacent JSON manifest. The original Hunyuan/TripoSG Python package inventory is evidence only; it is not a portable hash-locked environment. The original source tree also contains computer-specific paths and has no pinned source commit corresponding to the archived modifications. Do not report the 3D production runtime ready until these source/runtime dependencies are reproducibly installable and the ordinary no-model checks pass. GPU generation remains a separate external acceptance step.
