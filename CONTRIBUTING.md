# Contributing / 参与贡献

Thanks for helping test Director Studio. Please open an issue before large changes so the scope and expected behavior are clear.

## Before opening a pull request / 提交前

- Keep changes focused and preserve existing public interfaces and locked dependency versions.
- Do not add model weights, private production media, credentials, personal paths, databases, runtime state, or copied third-party code without its license and source notice.
- Do not claim GPU generation or production acceptance from mocked, CPU-only, or source-only checks.
- For bug reports, use the repository templates and redact logs.
- For security vulnerabilities, follow [SECURITY.md](SECURITY.md); do not disclose them in public Issues.

## Local core checks / 本地核心检查

Use the Python version in `.python-version`; the installer provisions its own runtime for end users.

Director Agent (Python 3.14):

```powershell
uv sync --locked --extra test
uv run --locked pytest -q tests/test_workflow_state_machine.py tests/test_h3_prompt_preflight.py tests/test_resource_coordinator_isolated_service.py
```

Director Workbench (Python 3.12.14):

```powershell
python -m pip install pytest==9.1.1
python -m pytest -q tests
```

These are lightweight CPU-only core checks, not model, GPU, external-service, or end-to-end production tests. GitHub Actions runs the same bounded checks on Windows without loading models or requiring a GPU.

## Versioning / 版本

Public product versions use Git tags such as `v4.0.0-beta.1`; internal Python package versions are separate. Update [CHANGELOG.md](CHANGELOG.md) for every release and preserve fixed Python and Hermes versions unless a separately reviewed change requires otherwise.
