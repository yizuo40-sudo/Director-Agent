import importlib.util
from pathlib import Path
import sys


def load_supervisor():
    path = Path(__file__).resolve().parents[1] / "Supervise-DirectorAgentV2.py"
    spec = importlib.util.spec_from_file_location("director_supervisor", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_supervisor_starts_director_with_durable_lifespan_recovery():
    command = load_supervisor().director_command(8790)
    assert command == [
        sys.executable,
        "-X", "faulthandler",
        "-m", "uvicorn", "director_v2.api:app",
        "--host", "127.0.0.1",
        "--port", "8790",
        "--lifespan", "on",
    ]


def test_supervisor_exposes_checkpoint_recovery_request():
    supervisor=load_supervisor()
    assert callable(supervisor.recover)
