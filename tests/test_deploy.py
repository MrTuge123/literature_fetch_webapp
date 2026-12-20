"""Exercise the deploy script offline with stand-ins for every external step."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def deploy(tmp_path):
    for directory in ("scripts", "web", "infra/.venv/bin"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "infra/.venv/bin/activate").touch()
    script = tmp_path / "scripts/deploy.sh"
    shutil.copy(Path(__file__).resolve().parents[1] / "scripts/deploy.sh", script)
    for command, body in {
        "git": 'echo main',
        "aws": 'if [ -n "$ERROR" ]; then echo "$ERROR" >&2; exit 255; fi\necho private-identity',
        "python": ":", "npm": ":", "cdk": ":",
    }.items():
        stub = tmp_path / command
        stub.write_text(f'#!/bin/sh\necho "{command} $*" >> "$LOG"\n{body}\n')
        stub.chmod(0o755)

    def run(*args, error=""):
        log = tmp_path / "calls"
        env = {"PATH": f"{tmp_path}{os.pathsep}/usr/bin:/bin", "LOG": str(log), "ERROR": error}
        result = subprocess.run(["bash", str(script), *args], env=env, capture_output=True, text=True)
        calls = [c for c in log.read_text().splitlines() if not c.startswith("git ")]
        assert calls[0] == "aws sts get-caller-identity --profile litfetch --region us-east-2"
        return result, calls[1:]

    return run


@pytest.mark.parametrize("error", ["Your session has expired.", "ExpiredToken", "Could not connect to endpoint"])
def test_aws_failure_stops_before_tests(deploy, error):
    result, calls = deploy(error=error)
    assert result.returncode != 0 and calls == []
    assert error in result.stderr
    assert ("aws login --profile litfetch --region us-east-2" in result.stderr) == ("expired" in error.lower())


@pytest.mark.parametrize("args", [(), ("LitFetchApi",)])
def test_aws_success_continues_deployment(deploy, args):
    result, calls = deploy(*args)
    assert result.returncode == 0 and "private-identity" not in result.stdout + result.stderr
    assert calls == ["python -m pytest -q", "npm test --silent", "npm run build",
                     f"cdk deploy {args[0] if args else '--all'} --profile litfetch",
                     "python -m scripts.index_invites --profile litfetch"]


def test_web_only_skips_directory(deploy):
    result, calls = deploy("LitFetchWeb")
    assert result.returncode == 0 and calls[-1] == "cdk deploy LitFetchWeb --profile litfetch"
