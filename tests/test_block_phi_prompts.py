"""Tests for the block-phi-prompts UserPromptSubmit hook (work machine, locked Max profile).

The hook rejects a prompt (exit 2) when its text looks like PHI or pasted query
output, and lets it through (exit 0) otherwise. A first line starting with
"np:" bypasses every check, so the user can confirm a false positive.

Pasted images are deliberately NOT gated: the [Image #N] chip passes through.
"""

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "assets/machines/work/claude/hooks/block-phi-prompts.sh"

TABLE = "\n".join("a | b | c | d | e" for _ in range(10))


def run_guard(prompt: str) -> int:
    """Invoke the hook with a prompt; return its exit status."""
    result = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps({"prompt": prompt}),
        capture_output=True,
        text=True,
    )
    return result.returncode


def test_plain_prompt_passes() -> None:
    assert run_guard("why did the hook fail?") == 0


def test_pasted_image_passes() -> None:
    assert run_guard("what is wrong here? [Image #1]") == 0


@pytest.mark.parametrize(
    "prompt",
    [
        "patient 123-45-6789",
        "MRN: 1234567",
        "+----+\n| id |\n+----+",
        "3 rows in set (0.01 sec)",
        TABLE,
    ],
    ids=["ssn", "mrn", "mysql-border", "rows-in-set", "bulk-table"],
)
def test_phi_shaped_prompt_is_rejected(prompt: str) -> None:
    assert run_guard(prompt) == 2


@pytest.mark.parametrize(
    "first_line",
    ["np: cohort counts", "  np: cohort counts", "np:", "np:cohort counts"],
    ids=["plain", "indented", "alone", "no-space"],
)
@pytest.mark.parametrize(
    "payload",
    [TABLE, "patient 123-45-6789", "MRN: 1234567"],
    ids=["bulk-table", "ssn", "mrn"],
)
def test_np_prefix_bypasses_checks(first_line: str, payload: str) -> None:
    assert run_guard(f"{first_line}\n{payload}") == 0


def test_np_prefix_counts_only_on_first_line() -> None:
    assert run_guard(f"summary\nnp: x\n{TABLE}") == 2


@pytest.mark.parametrize(
    "first_line",
    [
        "np thanks, now look at this",
        "np",
        "NP: Jane Smith saw the patient",
        "np\tname\tmrn\tdob\tssn",
        "np | a | b | c | d",
        "np.array reshape fails",
        "npm install fails",
        "np-complete question",
        "no-phi: cohort counts",
    ],
    ids=[
        "bare-word",
        "bare-alone",
        "upper-case",
        "tab-header",
        "pipe-header",
        "numpy",
        "npm",
        "hyphenated",
        "old-prefix",
    ],
)
def test_only_the_exact_np_colon_token_bypasses(first_line: str) -> None:
    assert run_guard(f"{first_line}\n{TABLE}\nMRN: 1234567") == 2
