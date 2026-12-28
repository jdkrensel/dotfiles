"""End-to-end tests for the pii-guard pre-push hook.

Each push goes through real Git, the tracked gitconfig and a github.com remote URL.
A stand-in ssh runs the server side against a local bare repo, so nothing reaches
the network. HOME is a temp directory, so no real config is read.

The "leaked" values are invented, and are assembled here so that this file does not
trip the guard when it is pushed."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "assets" / "git" / "pii_guard.py"
TEMPLATE = ROOT / "assets" / "git" / "pii-guard.config.example"

NOREPLY = "123+someone@users.noreply.github.com"
ALLOWED = "allowed@" + "work.fake"
STRANGER = "stranger@" + "mail.fake"
DENIED = "secret.person@" + "mail.fake"
PHONE = "415-" + "867-2222"
KEY = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
CONFIG = f"""[identity]
	allow = {ALLOWED}
[content]
	allow = maintainer@{"lib.fake"}
	allow = ({"212"}) 736-5001
[private]
	value = {DENIED}
	value = +1 {PHONE}
	value = 9 Nowhere  Lane
"""

FAKE_SSH = """#!/bin/sh
# Answers `ssh -G alias`, and otherwise runs the Git server command locally.
if [ "$1" = -G ]; then
  case "$2" in gh-alias) echo "hostname github.com";; *) echo "hostname $2";; esac
  exit 0
fi
for last; do :; done
case "$last" in
  git-receive-pack*) exec git-receive-pack "$FAKE_REMOTE";;
  git-upload-pack*) exec git-upload-pack "$FAKE_REMOTE";;
esac
exit 1
"""


class Sandbox:
    def __init__(self, tmp_path: Path):
        self.home = tmp_path / "home"
        self.repo = tmp_path / "repo"
        self.remote = tmp_path / "remote.git"
        self.config = self.home / ".config" / "git" / "pii-guard.config"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(CONFIG)
        (self.config.parent / "pii-guard").symlink_to(SCRIPT)
        (self.home / ".gitconfig").symlink_to(ROOT / "assets" / "gitconfig")
        (self.home / ".gitconfig.local").write_text(f"[user]\n\temail = {NOREPLY}\n")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "ssh").write_text(FAKE_SSH)
        (bin_dir / "ssh").chmod(0o755)
        exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
        self.env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"], exec_path]),
            "GIT_CONFIG_NOSYSTEM": "1",
            "FAKE_REMOTE": str(self.remote),
        }
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], env=self.env, check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], env=self.env, check=True)
        self.git("remote", "add", "origin", "git@github.com:someone/repo.git")

    def git(self, *args: str, check: bool = True, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env | env, check=check, capture_output=True, text=True
        )

    def write(self, name: str, content: str | bytes) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def commit(self, files: dict[str, str | bytes] | None = None, message: str = "change", **env: str) -> str:
        for name, content in (files or {}).items():
            self.write(name, content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message, **env)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def push(self, *args: str) -> subprocess.CompletedProcess:
        return self.git("push", *(args or ("origin", "HEAD")), check=False)

    def remote_refs(self) -> str:
        return subprocess.check_output(["git", "-C", str(self.remote), "for-each-ref"], env=self.env, text=True)

    def guard(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(SCRIPT), *args], cwd=self.repo, env=self.env, input=stdin, capture_output=True, text=True
        )


@pytest.fixture
def box(tmp_path):
    sandbox = Sandbox(tmp_path)
    if "pii-guard" not in sandbox.git("hook", "list", "pre-push", check=False).stdout:
        pytest.skip("this Git does not support config-based hooks")
    return sandbox


def assert_blocked(result, *expected: str) -> None:
    assert result.returncode != 0
    assert "pii-guard: BLOCKED" in result.stderr, result.stderr
    for text in expected:
        assert text in result.stderr, result.stderr
    for secret in (DENIED, STRANGER, PHONE, "Nowhere"):
        assert secret not in result.stdout + result.stderr


def assert_pushed(result) -> None:
    assert result.returncode == 0, result.stderr
    assert "BLOCKED" not in result.stderr


# --- identities ----------------------------------------------------------------


def test_noreply_and_allowlisted_identities_pass(box):
    box.commit({"a": "hello\n"})
    box.commit(GIT_AUTHOR_EMAIL=ALLOWED.upper(), GIT_COMMITTER_EMAIL="noreply@github.com")
    assert_pushed(box.push())
    assert "refs/heads/main" in box.remote_refs()


def test_bad_author_in_an_older_commit_blocks(box):
    bad = box.commit(GIT_AUTHOR_EMAIL=STRANGER)
    box.commit()
    assert_blocked(box.push(), bad[:10], "author email")
    assert box.remote_refs() == ""


def test_bad_committer_blocks(box):
    box.commit(GIT_COMMITTER_EMAIL=STRANGER)
    result = box.push()
    assert_blocked(result, "committer email")
    assert "author email" not in result.stderr


def test_example_domain_is_not_an_allowed_identity(box):
    """Reserved domains are ignored in content only: an identity must be on the list."""
    box.commit(GIT_AUTHOR_EMAIL="someone@example.com")
    assert_blocked(box.push(), "author email")


# --- messages, content and names -------------------------------------------------


def test_email_in_a_commit_message_blocks(box):
    box.commit(message=f"subject\n\nask {STRANGER}")
    assert_blocked(box.push(), "message:3", "email address")


def test_email_added_then_removed_blocks(box):
    bad = box.commit({"notes.txt": f"one\ntwo\nmail {STRANGER}\n"})
    box.commit({"notes.txt": "one\ntwo\n"})
    assert_blocked(box.push(), bad[:10], "notes.txt:3", "email address")


@pytest.mark.parametrize(
    ("content", "rule"),
    [
        (DENIED.upper(), "private value"),
        (DENIED.replace("@", "%40"), "private value"),
        ("9 nowhere lane", "private value"),
        (PHONE.replace("-", ""), "private value"),
        ("(212) " + "736-5000", "phone number"),
        ("+44 20 " + "7946 0958", "phone number"),
        (KEY, "private key"),
        ("++ " + STRANGER, "email address"),  # its diff line looks like a file header
    ],
)
def test_content_rules_block(box, content, rule):
    box.commit({"f.txt": content + "\n"})
    assert_blocked(box.push(), "f.txt:1", rule)


def test_harmless_content_passes(box):
    lines = [
        "someone@example.com a@sub.example.org x@host.test noreply@" + "vendor.fake",
        "git@github.com:someone/repo.git git@" + "bitbucket.org:team/repo.git",
        "icon@2x.png pkg@1.2.3 @pytest.fixture maintainer@" + "lib.fake",
        "212-" + "736-5001 +1 212 " + "736 5001",
        "+1 202 555 0123 2026-12-28 1765079325 10.200.200.2000 4155551234",
    ]
    box.commit({"f.txt": "\n".join(lines)})
    assert_pushed(box.push())


def test_lockfile_skips_generic_rules_but_not_the_denylist(box):
    box.commit({"sub/uv.lock": f"author {STRANGER}\n"})
    assert_pushed(box.push())
    box.commit({"sub/uv.lock": f"author {DENIED}\n"})
    assert_blocked(box.push(), "sub/uv.lock:1", "private value")


def test_binary_and_undiffable_files_are_checked(box):
    box.commit({
        ".gitattributes": "*.dat -diff\n",
        "x.dat": f"mail {STRANGER}\n",
        "photo.jpg": b"\xff\x00\x01" + DENIED.encode() + b"\x00",
        "utf16.txt": DENIED.encode("utf-16-le"),
    })
    assert_blocked(box.push(), "x.dat:1", "photo.jpg:1", "utf16.txt:1")


def test_file_name_is_checked_and_masked(box):
    box.commit({f"mail/{STRANGER}": ""})
    assert_blocked(box.push(), "file name mail/***")


def test_encoded_email_in_a_file_name_is_masked(box):
    encoded = STRANGER.replace("@", "%40")
    box.commit({f"d/{encoded}": ""})
    result = box.push()
    assert_blocked(result, "file name d/***", "email address")
    assert encoded not in result.stderr


def test_deleting_a_published_value_is_allowed(box):
    box.commit({f"{STRANGER}.txt": STRANGER, "a": STRANGER})
    box.git("push", "-q", "--no-verify", "origin", "HEAD")
    (box.repo / f"{STRANGER}.txt").unlink()
    box.commit({"a": "clean"})
    assert_pushed(box.push())


@pytest.mark.parametrize(
    "written",
    [
        "4821 N Nowhere St. Apt 3B, Faketown, ZZ 00000",
        "4821 N NOWHERE ST APT 3B FAKETOWN ZZ 00000",
        "4821 North Nowhere Street",
        "4821 Nowhere",
        "unit 3B at 4821 nowhere str.",
        "4821  N.  Nowhere,",
        "q=4821+N+Nowhere+St",
        "q=4821%20Nowhere%20St",
        "4821-n-nowhere-st",
        "4821_Nowhere_St",
        "4821Nowhere",
        "4821 N Nowhere St.\nApt 3B\nFaketown, ZZ 00000",
    ],
)
def test_address_is_caught_however_it_is_written(box, written):
    box.config.write_text("[private]\n\tvalue = 4821 N Nowhere St. Apt 3B, Faketown, ZZ 00000\n")
    box.commit({"f.txt": written})
    assert_blocked(box.push(), "f.txt:1", "private value")


def test_parts_that_do_not_identify_the_address_pass(box):
    box.config.write_text("[private]\n\tvalue = 4821 N Nowhere St. Apt 3B, Faketown, ZZ 00000\n")
    box.commit({"f.txt": "Faketown, ZZ 00000\n14821 Nowhere St\n4821 Nowhereville\n4821\n4822 Nowhere St\n"})
    assert_pushed(box.push())


@pytest.mark.parametrize(
    ("value", "written"),
    [
        ("77 Fifth Avenue", "77 5th Ave"),
        ("77 5th Ave", "77 fifth avenue"),
        ("77 Court Street", "77 Court St"),
        ("77 North Avenue", "77 North Ave"),
        ("77 Avenue Q, Faketown", "77 avenue q"),
        ("77 Old Nowhere Rd", "77 Old Nowhere Road"),
        ("77 North St Nowhere Pl, Faketown", "77 St. Nowhere Place"),
        ("77 N Saint Nowhere Pl, Faketown", "77 North St Nowhere"),
    ],
)
def test_unusual_street_names(box, value, written):
    box.config.write_text(f"[private]\n\tvalue = {value}\n")
    box.commit({"f.txt": written})
    assert_blocked(box.push(), "private value")


# --- which commits get checked -----------------------------------------------------


def test_new_branch_checks_only_what_the_remote_lacks(box):
    box.commit(GIT_AUTHOR_EMAIL=STRANGER)
    box.git("push", "-q", "--no-verify", "origin", "HEAD")
    box.git("switch", "-qc", "feature")
    box.commit({"a": "fine"})
    assert_pushed(box.push())
    box.git("switch", "-qc", "leaky")
    box.commit({"b": STRANGER})
    assert_blocked(box.push(), "b:1")


def test_stale_tracking_refs_are_not_trusted(box):
    """After a remote is repointed, its old tracking refs say nothing about the new repo."""
    box.commit(GIT_AUTHOR_EMAIL=STRANGER)
    box.git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert_blocked(box.push(), "author email")


def test_branch_deletion_passes(box):
    box.commit()
    box.push("origin", "HEAD:refs/heads/old")
    assert_pushed(box.push("origin", ":old"))
    assert "old" not in box.remote_refs()


def test_force_push_checks_the_replacement_commits(box):
    base = box.commit()
    box.commit({"a": "1"})
    assert_pushed(box.push())
    box.git("reset", "-q", "--hard", base)
    box.commit({"a": STRANGER})
    assert_blocked(box.push("--force", "origin", "HEAD"), "a:1")
    box.git("reset", "-q", "--hard", base)
    box.commit({"a": "2"})
    assert_pushed(box.push("--force", "origin", "HEAD"))


def test_annotated_tag_tagger_and_message_are_checked(box):
    box.commit()
    assert_pushed(box.push())
    box.git("tag", "-a", "v1", "-m", f"thanks {STRANGER}", GIT_COMMITTER_EMAIL=STRANGER)
    assert_blocked(box.push("origin", "v1"), "tagger email", "message:1")
    box.git("tag", "-a", "v2", "-m", "clean")
    assert_pushed(box.push("origin", "v2"))


def test_merge_reports_only_what_the_merge_introduced(box):
    box.commit({"a": "one\n"})
    box.git("switch", "-qc", "side")
    box.commit({"b": "side\n"})
    box.git("switch", "-q", "main")
    box.commit({"a": "one\nmain\n"})
    assert_pushed(box.push("origin", "main", "side"))
    box.git("merge", "-q", "--no-commit", "side")
    box.write("a", f"one\nmain\n{STRANGER}\n")
    merge = box.commit(message="merge")
    result = box.push()
    assert_blocked(result, merge[:10], "a:3")
    assert "Found 1 " in result.stderr


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("x.bin", b"\x00one\n", b"\x00one\n" + DENIED.encode() + b"\n"),
        ("new.bin", None, b"\x00\n" + DENIED.encode()),
        ("utf16.txt", None, "\n".encode("utf-16-le") + DENIED.encode("utf-16-le")),
        ("new name.dat", None, f"one\n{STRANGER}\n".encode()),
    ],
)
def test_merge_that_changes_an_undiffable_file_is_checked(box, name, before, after):
    """Git prints no lines for these in a merge diff, even with --text."""
    box.commit({".gitattributes": "*.dat -diff\n"} | ({name: before} if before else {}))
    box.git("switch", "-qc", "side")
    box.commit({"b": "side"})
    box.git("switch", "-q", "main")
    box.commit({"c": "main"})
    assert_pushed(box.push("origin", "main", "side"))
    box.git("merge", "-q", "--no-commit", "side")
    box.write(name, after)
    merge = box.commit(message="merge")
    assert_blocked(box.push(), merge[:10], f"{name}:2")


def test_merge_of_an_undiffable_file_reports_only_new_lines(box):
    """Lines a parent already has are not the merge's, and a deleted file has none."""
    box.commit({"x.bin": f"\0\n{DENIED}\n", "gone.bin": f"\0{DENIED}"})
    box.git("switch", "-qc", "side")
    box.commit({"b": "side"})
    box.git("switch", "-q", "main")
    box.commit({"c": "main"})
    box.git("push", "-q", "--no-verify", "origin", "main", "side")
    box.git("merge", "-q", "--no-commit", "side")
    box.write("x.bin", f"\0\n{DENIED}\nclean\n")
    (box.repo / "gone.bin").unlink()
    box.commit(message="merge")
    assert_pushed(box.push())


def test_source_ref_with_a_space_is_understood(box):
    box.commit(message="foo bar")
    assert_pushed(box.push("origin", "HEAD^{/foo bar}:refs/heads/x"))


def test_merged_side_branch_history_is_checked(box):
    box.commit({"a": "one\n"})
    assert_pushed(box.push())
    box.git("switch", "-qc", "side")
    bad = box.commit({"b": STRANGER})
    box.commit({"b": "clean"})
    box.git("switch", "-q", "main")
    box.git("merge", "-q", "--no-ff", "-m", "merge", "side")
    assert_blocked(box.push(), bad[:10], "b:1")


def test_trusted_remote_excludes_its_commits(box):
    box.commit(GIT_AUTHOR_EMAIL=STRANGER)
    box.git("update-ref", "refs/remotes/upstream/main", "HEAD")
    box.commit({"a": "mine"})
    assert_blocked(box.push())
    box.git("config", "pii-guard.trustedRemote", "upstream")
    assert_pushed(box.push())


# --- which remotes get checked ---------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "gh-alias:someone/repo.git",
        "ssh://git@ssh.github.com:443/someone/repo.git",
        "github.com:someone/repo.git",
    ],
)
def test_other_ways_to_reach_github_are_checked(box, url):
    box.git("remote", "set-url", "origin", url)
    box.commit({"a": STRANGER})
    assert_blocked(box.push(), "a:1")


def test_other_hosts_are_not_checked_even_without_a_config(box):
    box.config.unlink()
    box.commit({"a": STRANGER}, GIT_AUTHOR_EMAIL=STRANGER)
    box.git("remote", "set-url", "origin", "git@bitbucket.org:team/repo.git")
    assert_pushed(box.push())


# --- config ------------------------------------------------------------------------


def test_missing_config_blocks_and_explains(box):
    box.config.unlink()
    box.commit()
    assert_blocked(box.push(), "does not exist", "cp ", str(box.config))


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("[private\n", "not valid Git config"),
        ("", "no private values yet"),
        (f"[identity]\n\tallow = {ALLOWED}\n", "no private values yet"),
        ("[private]\n\tvalues = something\n", "unknown key"),
        ("[private]\n\tvalue = ab\n", "shorter than"),
        ("[identity]\n\tallow = not-an-email\n", "not a valid email"),
        ("[identity]\n\tallow = 2025550123\n", "not a valid email"),
        (TEMPLATE.read_text(), "no private values yet"),
        (TEMPLATE.read_text().replace("# value", "value"), "fake value"),
        (TEMPLATE.read_text().replace("# allow", "allow"), "fake value"),
    ],
)
def test_invalid_config_blocks_and_explains(box, content, reason):
    box.config.write_text(content)
    box.commit()
    assert_blocked(box.push(), reason, "To fix this")


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs the system Python")
def test_script_runs_on_the_system_python(box):
    """A GUI app's short PATH can resolve python3 to Apple's old one."""
    result = subprocess.run(
        ["/usr/bin/python3", "-B", str(SCRIPT), "--check-config"], env=box.env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


# --- repos with their own hooks ----------------------------------------------------

REPO_HOOK = """#!/bin/sh
echo "$1 $2" > hook-ran
cat >> hook-ran
exit ${REPO_HOOK_EXIT:-0}
"""


@pytest.mark.parametrize("hooks_path", [None, ".githooks"])
def test_repo_hook_still_runs_with_its_input_and_exit_code(box, hooks_path):
    hook = box.repo / (hooks_path or ".git/hooks") / "pre-push"
    if hooks_path:
        box.git("config", "core.hooksPath", hooks_path)
    tip = box.commit()
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(REPO_HOOK)
    hook.chmod(0o755)

    assert box.git("push", "origin", "HEAD", check=False, REPO_HOOK_EXIT="3").returncode != 0
    assert box.remote_refs() == ""
    assert_pushed(box.push())
    name_and_url, update = (box.repo / "hook-ran").read_text().splitlines()
    assert name_and_url == "origin git@github.com:someone/repo.git"
    assert update.split()[1:3] == [tip, "refs/heads/main"]

    box.commit({"leak": STRANGER})
    assert_blocked(box.push(), "leak:1")


# --- the /commit check -------------------------------------------------------------


def test_check_commit_passes_a_clean_message(box):
    result = box.guard("--check-commit", stdin="feat: add a thing\n")
    assert (result.returncode, result.stdout) == (0, "PASS\n")


def test_check_commit_blocks_a_bad_message_and_identity(box):
    (box.home / ".gitconfig.local").write_text(f"[user]\n\temail = {STRANGER}\n")
    result = box.guard("--check-commit", stdin=f"fix: call {PHONE}\n")
    assert_blocked(result, "message:1", "author email", "committer email")


def test_check_commit_ignores_repos_that_only_use_other_hosts(box):
    box.config.unlink()
    box.git("remote", "set-url", "origin", "git@bitbucket.org:team/repo.git")
    result = box.guard("--check-commit", stdin="x")
    assert result.returncode == 0
    assert "no GitHub remote" in result.stdout
