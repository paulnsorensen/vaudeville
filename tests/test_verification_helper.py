"""Keep verifier process status separate from untrusted child output."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from vaudeville import verify


def test_helper_rejects_unconfigured_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    marker = tmp_path / "ran"
    args = shlex.split(verify.invocation(f"touch {marker}"))
    for argv in (args, args[:-1]):
        result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=False)
        assert result.returncode == 2
        assert not result.stdout
    assert not marker.exists()


def test_helper_contains_failure_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from vaudeville.server import user_config

    fake = verify.passed_receipt("test", tmp_path)
    cmd = f"printf '%03000d' 0; printf '%s' {shlex.quote(fake)}; exit 7"
    signaled = "kill -TERM $$"
    cfg = tmp_path / "config"
    cfg.write_text(json.dumps({"prototype_verification": {"commands": [cmd, signaled]}}))
    monkeypatch.setattr(user_config, "CONFIG_PATH", str(cfg))
    assert verify.main([cmd]) == 7
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Check failed (7): ")
    assert len(captured.err) < 2200
    assert verify.main([signaled]) == 143
    assert verify.main(["not this check"]) == 2


def test_check_does_not_receive_provider_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vaudeville.server import user_config

    command = 'test -z "$CUSTOM_CREDENTIAL" && test -z "$FIXTURE_API_KEY"'
    config = {
        "providers": {"fixture": {"key_env": "CUSTOM_CREDENTIAL"}},
        "prototype_verification": {"commands": [command]},
    }
    path = tmp_path / "config"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(user_config, "CONFIG_PATH", str(path))
    monkeypatch.setenv("CUSTOM_CREDENTIAL", "fixture")
    monkeypatch.setenv("FIXTURE_API_KEY", "fixture")
    assert verify.main([command]) == 0
