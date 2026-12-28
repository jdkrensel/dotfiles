"""The installer's closing report on whether the PII guard can run here."""

from pathlib import Path
from subprocess import CompletedProcess

import pytest

from installer import pii_guard
from installer.installer import DotfilesInstaller
from installer.utils import get_dotfiles_dir

VALID = "[private]\n\tvalue = something private\n"


def _config(home: Path, text: str) -> None:
    path = home / ".config" / "git" / "pii-guard.config"
    path.parent.mkdir(parents=True)
    path.write_text(text)


@pytest.fixture
def hook_list(monkeypatch):
    """Answer `git hook list` from here; let the real config check run."""
    answer = {"stdout": "pii-guard\n", "returncode": 0}
    real = pii_guard.run_command

    def fake(command, **kwargs):
        if "hook list" in command:
            return CompletedProcess(command, answer["returncode"], answer["stdout"], "")
        return real(command, **kwargs)

    monkeypatch.setattr(pii_guard, "run_command", fake)
    return answer


def test_ready_machine_has_no_warnings(tmp_path, hook_list):
    _config(tmp_path, VALID)
    assert pii_guard.setup_warnings(tmp_path, get_dotfiles_dir()) == []


def test_missing_config_warns_with_the_steps(tmp_path, hook_list):
    [warning] = pii_guard.setup_warnings(tmp_path, get_dotfiles_dir())
    assert "blocked until you set up" in warning
    assert f'cp "{get_dotfiles_dir()}' in warning
    assert str(tmp_path / ".config" / "git" / "pii-guard.config") in warning


@pytest.mark.parametrize("answer", [{"returncode": 129, "stdout": ""}, {"returncode": 0, "stdout": "other\n"}])
def test_git_that_does_not_run_the_hook_warns(tmp_path, hook_list, answer):
    _config(tmp_path, VALID)
    hook_list.update(answer)
    [warning] = pii_guard.setup_warnings(tmp_path, get_dotfiles_dir())
    assert "NOT active" in warning
    assert "brew install git" in warning


def test_warning_is_the_last_thing_before_the_shell_reloads(monkeypatch, capsys):
    monkeypatch.setattr("installer.installer.pii_guard.setup_warnings", lambda *args: ["set up the guard"])
    monkeypatch.setattr("os.execv", lambda *args: None)
    DotfilesInstaller().complete_installation()
    out = capsys.readouterr().out
    assert out.index("Installation complete") < out.index("Action Required") < out.index("set up the guard")


# --- creating the config ---------------------------------------------------------


def _installer(home: Path, monkeypatch, dry_run: bool = False) -> DotfilesInstaller:
    monkeypatch.setattr("installer.installer.get_home_dir", lambda: home)
    return DotfilesInstaller(dry_run=dry_run)


def test_missing_config_is_created_private_and_still_warns(tmp_path, monkeypatch, hook_list):
    assert _installer(tmp_path, monkeypatch).setup_pii_guard_config() is True

    path = pii_guard.config_path(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600
    [warning] = pii_guard.setup_warnings(tmp_path, get_dotfiles_dir())
    assert "no private values yet" in warning
    assert "open -t" in warning
    assert "cp " not in warning  # the file is already there


@pytest.mark.parametrize("text", [VALID, ""])
def test_existing_config_is_never_overwritten(tmp_path, monkeypatch, text):
    _config(tmp_path, text)
    assert _installer(tmp_path, monkeypatch).setup_pii_guard_config() is True
    assert pii_guard.config_path(tmp_path).read_text() == text


def test_dry_run_does_not_create_the_config(tmp_path, monkeypatch, capsys):
    assert _installer(tmp_path, monkeypatch, dry_run=True).setup_pii_guard_config() is True
    assert list(tmp_path.iterdir()) == []
    assert "Would create" in capsys.readouterr().out


def test_config_that_cannot_be_created_fails_the_step(tmp_path, monkeypatch, capsys):
    (tmp_path / ".config").write_text("a file where the directory should be")
    assert _installer(tmp_path, monkeypatch).setup_pii_guard_config() is False
    assert "Could not create" in capsys.readouterr().out
