"""Process configuration. Secrets remain in environment or protected files."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ORIGINAL_MODEL = "qwen3.8:27b"
ABLITERATED_Q4_MODEL = "director-qwen38-27b-abliterated:unset"
LEGACY_MODEL_IDS = {
    "director-qwen38-27b-original:32k": ORIGINAL_MODEL,
    "director-qwen38-27b-original:64k": ORIGINAL_MODEL,
    "director-qwen38-27b-abliterated:q4-32k": ABLITERATED_Q4_MODEL,
    "director-qwen38-27b-abliterated:q4": ABLITERATED_Q4_MODEL,
}


def model_options(default_name: str) -> list[dict[str, str]]:
    options = [{"id": default_name, "label": "Qwen3.8 · 原版"}]
    if default_name != ABLITERATED_Q4_MODEL:
        options.append({"id": ABLITERATED_Q4_MODEL, "label": "Qwen3.8 · 越狱 Q4"})
    return options


@dataclass(frozen=True)
class Settings:
    home: Path
    model_base_url: str
    model_name: str
    model_api_key: str
    workbench_url: str
    workbench_token_file: Path | None
    bridge_upload_dir: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        project_root = Path(__file__).resolve().parents[1]
        load_dotenv(project_root / ".env", override=False)
        home_value = os.getenv("DIRECTOR_V2_HOME", "").strip()
        root = Path(home_value).expanduser().resolve() if home_value else project_root / "data"
        token = os.getenv("DIRECTOR_V2_WORKBENCH_TOKEN_FILE", "").strip()
        bridge_upload = os.getenv("DIRECTOR_V2_BRIDGE_UPLOAD_DIR", "").strip()
        return cls(
            home=root,
            model_base_url=os.getenv("DIRECTOR_V2_MODEL_BASE_URL", "http://127.0.0.1:11435/v1"),
            model_name=os.getenv("DIRECTOR_V2_MODEL_NAME", ORIGINAL_MODEL),
            model_api_key=os.getenv("DIRECTOR_V2_MODEL_API_KEY", "local-only"),
            workbench_url=os.getenv("DIRECTOR_V2_WORKBENCH_URL", "http://127.0.0.1:18790/mcp"),
            workbench_token_file=Path(token).expanduser().resolve() if token else None,
            bridge_upload_dir=Path(bridge_upload).expanduser().resolve() if bridge_upload else None,
        )
