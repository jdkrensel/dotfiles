"""Checks that the pii-guard pre-push hook can actually run on this machine.

The hook script is linked and registered by tracked files, but it also needs a
private config file that is never tracked, and a Git new enough to run hooks that
are defined in config. The installer creates a starter config, but only the user can
fill it in, so it reports whatever is still missing.
"""

import os
import shlex
import sys
from pathlib import Path

from .utils import run_command

HOOK_NAME = "pii-guard"


def config_path(home_dir: Path) -> Path:
    return home_dir / ".config" / "git" / "pii-guard.config"


def create_config(home_dir: Path, dotfiles_dir: Path) -> None:
    """Copy the template into place, readable only by the user.

    Raises FileExistsError rather than replacing anything: an existing file holds
    values that are kept nowhere else.
    """
    template = (dotfiles_dir / "assets" / "git" / "pii-guard.config.example").read_text()
    path = config_path(home_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(template)


def setup_warnings(home_dir: Path, dotfiles_dir: Path) -> list[str]:
    """Return one message, with the steps to fix it, for each missing requirement."""
    warnings: list[str] = []
    script = dotfiles_dir / "assets" / "git" / "pii_guard.py"
    config = config_path(home_dir)

    command = shlex.join([sys.executable, str(script), "--check-config", str(config)])
    result = run_command(command, check=False)
    if result.returncode != 0:
        warnings.append(f"Pushes to GitHub are blocked until you set up the PII guard.\n{result.stderr.strip()}")

    # An older Git ignores config-based hooks without a word, so ask Git itself.
    hooks = run_command(f"git -C {shlex.quote(str(dotfiles_dir))} hook list pre-push", check=False)
    if hooks.returncode != 0 or HOOK_NAME not in hooks.stdout.split():
        warnings.append(
            "The PII guard is NOT active: this Git does not run the pre-push hook from ~/.gitconfig.\n"
            "To fix this:\n"
            "  Install the current Git: brew install git\n"
            "  Open a new terminal.\n"
            f"  Make sure that this command prints {HOOK_NAME}: git hook list pre-push"
        )
    return warnings
