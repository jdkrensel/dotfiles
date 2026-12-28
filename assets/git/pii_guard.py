#!/usr/bin/env python3
"""pii_guard.py — global Git pre-push hook that blocks personal data from GitHub.

Does: scans everything a push would add to a GitHub remote (commit and tag
      identities, messages, added lines, file names, ref names) for emails, phone
      numbers, private keys and the values in this machine's private denylist.
Why:  the pushed repos can be public, and a pushed value cannot be taken back.
Runs: from the [hook "pii-guard"] section in the tracked gitconfig, for every repo.
      Needs a Git that supports config-based hooks; an older Git ignores the
      section. core.hooksPath is not used because a repo's own setting overrides it.
Exit: 0 lets the push continue. 1 blocks it. Any unexpected error also blocks.

Other modes, used by /commit and the installer:
  --check-commit         check a commit message on stdin and the configured identity
  --check-config [PATH]  validate the private config file

It never prints a matched value. It runs under whatever python3 is on PATH, so it
uses only the standard library and syntax that Python 3.9 accepts.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_PATH = Path.home() / ".config" / "git" / "pii-guard.config"
TEMPLATE_PATH = Path(__file__).resolve().parent / "pii-guard.config.example"
CONFIG_KEYS = {"identity.allow", "content.allow", "private.value"}
MIN_PRIVATE_LENGTH = 4  # anything shorter would match unrelated text everywhere
MAX_SHOWN = 50

# The template's examples are commented out, so Git cannot list them.
TEMPLATE_VALUE = re.compile(r"^\s*# (?:allow|value) = (.+)$", re.M)

# Lockfiles legitimately carry maintainers' emails and long digit runs, so the
# generic email and phone rules skip them. The denylist and key rules do not.
LOCKFILES = {
    "bun.lock", "Cargo.lock", "composer.lock", "flake.lock", "Gemfile.lock", "go.sum",
    "package-lock.json", "Pipfile.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "yarn.lock",
}  # fmt: skip

# The lookbehind stops a match from restarting inside a long run of characters,
# which keeps the search linear on minified lines.
EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![A-Za-z0-9-])")
RESERVED_DOMAIN = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|example|invalid|test|localhost)$", re.I)
NOREPLY_LOCAL = re.compile(r"^(?:no-?reply|do-?not-?reply)$", re.I)
GITHUB_NOREPLY = re.compile(r"^(?:[^@\s]+@users\.noreply\.github\.com|noreply@github\.com)$", re.I)
IMAGE_SUFFIXES = {"png", "jpg", "jpeg", "gif", "svg", "webp", "avif", "ico"}  # icon@2x.png

PHONE_US = re.compile(r"(?<![\w.+/-])(?:\+?1[ .-]?)?(?:\([2-9]\d{2}\) ?|[2-9]\d{2}[ .-])[2-9]\d{2}[ .-]\d{4}(?![\w-])")
PHONE_INTL = re.compile(r"(?<![\w.+/-])\+[1-9](?:[ ().-]{0,2}\d){9,14}(?![\w-])")
FICTIONAL_PHONE = re.compile(r"55501\d\d$")

# Street types mark where a street name ends. Abbreviations count too.
STREET_TYPES = set(
    "alley aly avenue ave av boulevard blvd circle cir court ct drive dr highway hwy lane ln loop parkway pkwy "
    "place pl plaza plz road rd square sq street str st terrace ter terr trail trl turnpike tpke way".split()
)
DIRECTIONS = set("n s e w ne nw se sw north south east west northeast northwest southeast southwest".split())
ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth".split()
ANY_DIRECTION = "(?:" + "|".join(sorted(DIRECTIONS, key=len, reverse=True)) + ")"
GAP = r"(?:%20|[\W_])*"  # what can sit between the words of an address, URLs and slugs included

PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")

IDENTITY = re.compile(r"^(.*?) ?<([^>]*)>")
OBJECT_ID = re.compile(rb"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
HUNK = re.compile(rb"^(@@+) (.*?) @@+")


class GuardError(Exception):
    """A reason to block that is not a finding. The text is safe to print."""


class ConfigError(GuardError):
    """The private config file is missing or unusable."""


@dataclass(frozen=True)
class Finding:
    source: str  # "commit 1a2b3c4d5e", "tag v1", ...
    place: str  # "path:line", "message:3", "author email"
    rule: str
    shown: str  # masked


@dataclass
class Rules:
    """What to look for, built from the private config file."""

    identity_allow: set[str] = field(default_factory=set)
    content_allow: set[str] = field(default_factory=set)
    private: list[re.Pattern[str]] = field(default_factory=list)

    def spans(self, text: str, allow: set[str], generic: bool = True) -> list[tuple[int, int, str]]:
        """Return (start, end, rule) for each match in one line of text."""
        found = [(*m.span(), "private value") for pattern in self.private for m in pattern.finditer(text)]
        found += [(*m.span(), "private key") for m in PRIVATE_KEY.finditer(text)]
        if generic:
            found += [(*m.span(), "email address") for m in EMAIL.finditer(text) if not _harmless_email(m, allow)]
            for pattern in (PHONE_US, PHONE_INTL):
                found += [
                    (*m.span(), "phone number")
                    for m in pattern.finditer(text)
                    if not FICTIONAL_PHONE.search(phone_digits(m.group())) and phone_digits(m.group()) not in allow
                ]
        return found

    def scan(self, text: str, allow: set[str], generic: bool = True) -> list[tuple[str, str]]:
        """Return (rule, masked value) pairs, one per rule and value."""
        variants = [text]
        if "%40" in text:
            variants.append(text.replace("%40", "@"))
        if "\0" in text:
            variants.append(text.replace("\0", ""))  # UTF-16 text
        hits: dict[tuple[int, int], tuple[str, str]] = {}
        for variant in variants:
            for start, end, rule in self.spans(variant, allow, generic):
                # The denylist comes first in spans(), so it names a value both rules match.
                hits.setdefault((start, end), (rule, "[private key]" if rule == "private key" else mask(rule)))
        return list(dict.fromkeys(hits.values()))

    def redact(self, text: str) -> str:
        """Return text (a path or ref name) that is safe to print."""
        text = text.replace("%40", "@")  # as in scan(), or an encoded email would show
        shown, position = "", 0
        for start, end, _ in sorted(self.spans(text, self.content_allow)):
            if end > position:  # matches can overlap
                shown += text[position : max(start, position)] + "***"
                position = end
        return "".join(c if c.isprintable() else "?" for c in shown + text[position:])


def phone_digits(text: str) -> str:
    """The digits of a phone number, without the US country code."""
    digits = re.sub(r"\D", "", text)
    return digits[1:] if len(digits) == 11 and digits[0] == "1" else digits


def is_phone(value: str) -> bool:
    return bool(re.fullmatch(r"[\d\s().+-]+", value)) and len(phone_digits(value)) >= 7


def mask(rule: str) -> str:
    """Stand-in for a matched value. It gives away no character of the value."""
    return {"email address": "***@***", "phone number": "***-***-****"}.get(rule, "***")


def _harmless_email(match: re.Match[str], allow: set[str]) -> bool:
    local, domain = match.group(1), match.group(2)
    return (
        local == "git"  # SSH remotes such as git@github.com
        or bool(NOREPLY_LOCAL.match(local))
        or bool(GITHUB_NOREPLY.match(match.group()))
        or bool(RESERVED_DOMAIN.search(domain))
        or domain.rsplit(".", 1)[1].lower() in IMAGE_SUFFIXES
        or match.group().lower() in allow
    )


# --- private config ------------------------------------------------------------


def _read_config(path: Path) -> list[tuple[str, str]]:
    result = subprocess.run(
        ["git", "config", "--file", str(path), "--null", "--list"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        # Git's own message is not repeated: it can quote the file.
        raise ConfigError(f"{path} is not valid Git config syntax.")
    pairs = (entry.partition("\n") for entry in result.stdout.split("\0") if entry)
    return [(key, value.strip()) for key, _, value in pairs]


def _private_pattern(value: str) -> re.Pattern[str]:
    if is_phone(value):
        return re.compile(r"(?<!\d)(?:1[\s().-]*)?" + r"[\s().-]*".join(phone_digits(value)) + r"(?!\d)")
    return _address_pattern(value) or re.compile(r"\s+".join(re.escape(word) for word in value.split()), re.I)


def _address_pattern(value: str) -> re.Pattern[str] | None:
    """Match a street address by house number and street name, or None if it is not one.

    Those two parts identify the home, and they survive every way of writing the rest:
    the street type, unit, city, state and ZIP can each be abbreviated, moved or left out.
    """
    street = re.findall(r"[^\W_]+(?:['’][^\W_]+)*", value.split(",")[0].lower())
    if len(street) < 2 or not re.fullmatch(r"\d+[a-z]?", street[0]):
        return None
    number, words = street[0], street[1:]
    # Drop a leading direction, but not from "North Avenue", where it is the name. In
    # "North St Marks Place" a later street type shows that "St" is part of the name.
    if len(words) > 1 and words[0] in DIRECTIONS:
        if words[1] not in STREET_TYPES or any(word in STREET_TYPES for word in words[2:]):
            words = words[1:]
    # The first word is always part of the name, as in "Court Street".
    end = next((i for i, word in enumerate(words) if i > 0 and word in STREET_TYPES), None)
    if end is None and "," not in value:
        return None  # a number and some words, with nothing that says it is an address
    name = GAP.join(_street_word(word) for word in words[:end])
    return re.compile(rf"(?<![^\W_]){number}{GAP}(?:{ANY_DIRECTION}(?:%20|[\W_])+)?{name}(?![^\W_])", re.I)


def _street_word(word: str) -> str:
    """Accept both spellings of an ordinal (5th and Fifth) and of Saint."""
    if word in ("st", "saint"):
        return "(?:st|saint)"
    for index, spelled in enumerate(ORDINALS, 1):
        short = f"{index}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(index, 'th') }"
        if word in (spelled, short):
            return f"(?:{spelled}|{short})"
    return re.escape(word)


def load_rules(path: Path) -> Rules:
    """Read and validate the private config. Errors never quote its values."""
    if not path.is_file():
        raise ConfigError(f"{path} does not exist.")
    fake = set(TEMPLATE_VALUE.findall(TEMPLATE_PATH.read_text()))
    rules = Rules()
    for key, value in _read_config(path):
        if key not in CONFIG_KEYS:
            raise ConfigError(f"{path} has an unknown key. The valid keys are {', '.join(sorted(CONFIG_KEYS))}.")
        if value in fake:
            raise ConfigError(f"{path} still has a fake value from the template under {key}.")
        if key == "private.value":
            if len(value) < MIN_PRIVATE_LENGTH:
                raise ConfigError(f"{path} has a {key} shorter than {MIN_PRIVATE_LENGTH} characters.")
            rules.private.append(_private_pattern(value))
        elif key == "content.allow" and is_phone(value):
            rules.content_allow.add(phone_digits(value))
        elif not EMAIL.fullmatch(value):
            kinds = "email address or phone number" if key == "content.allow" else "email address"
            raise ConfigError(f"{path} has a {key} that is not a valid {kinds}.")
        else:
            (rules.identity_allow if key == "identity.allow" else rules.content_allow).add(value.lower())
    if not rules.private:
        raise ConfigError(f"{path} has no private values yet. Add at least one value line under [private].")
    return rules


def config_help(path: Path) -> str:
    """The steps that fix a missing or invalid config."""
    create = "" if path.exists() else f"""
  Create the file from the template:
    mkdir -p "{path.parent}"
    cp "{TEMPLATE_PATH}" "{path}"
    chmod 600 "{path}"
"""
    return f"""To fix this:
{create}
  Open the file in a text editor:
    open -t "{path}"

  Remove the # in front of a line that you need, then replace its fake value.
  Put each email, phone number and address that must stay private under [private].

  Check the file:
    "{Path(__file__).resolve()}" --check-config "{path}"

Do not put the real values in a tracked file."""


# --- git access ----------------------------------------------------------------


def git(*args: str, data: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["git", *args], input=data, capture_output=True, check=False)
    if check and result.returncode != 0:
        raise GuardError(f"'git {args[0]}' failed with exit code {result.returncode}.")
    return result


def exists(oid: str) -> bool:
    return git("cat-file", "-e", oid, check=False).returncode == 0


def read_object(oid: str) -> tuple[str, bytes]:
    kind = git("cat-file", "-t", oid).stdout.decode().strip()
    return kind, git("cat-file", kind, oid).stdout


def read_commits(commits: list[str]) -> Iterator[tuple[str, bytes]]:
    """Yield raw commits through one cat-file process, however many there are."""
    output = git("cat-file", "--batch", data="\n".join(commits).encode() + b"\n").stdout
    position = 0
    for oid in commits:
        end = output.index(b"\n", position)
        _, kind, size = output[position:end].split()
        if kind != b"commit":
            raise GuardError("Git returned an object that is not a commit.")
        position = end + 1 + int(size) + 1
        yield oid, output[end + 1 : position - 1]


def is_github(url: str) -> bool:
    """Whether a push URL reaches github.com, looking through SSH host aliases."""
    if "://" in url:
        parts = urlsplit(url)
        host, ssh = parts.hostname or "", "ssh" in parts.scheme
    else:
        scp = re.match(r"^(?:[^@/]+@)?(\[[^\]]+\]|[^:/]+):", url)
        if not scp:
            return False  # a local path
        host, ssh = scp.group(1), True
    if _github_host(host):
        return True
    if not ssh or host.startswith("-"):
        return False
    try:
        output = subprocess.run(["ssh", "-G", host], capture_output=True, text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        raise GuardError("Could not run 'ssh -G' to find out if this remote is GitHub.") from None
    resolved = re.search(r"^hostname (\S+)$", output, re.M)
    return bool(resolved) and _github_host(resolved.group(1))


def _github_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host == "github.com" or host.endswith(".github.com")


def commits_to_check(tips: list[str], old_tips: Iterable[str], url: str) -> list[str]:
    """Every commit reachable from tips that the remote does not have.

    The remote itself says what it has. Remote-tracking refs are not trusted: they
    go stale when a remote is repointed at a different repo. A remote commit that is
    not here locally excludes nothing, so more gets checked rather than less.
    """
    known = set(old_tips)
    listing = git("ls-remote", url, check=False)
    if listing.returncode == 0:
        known |= {line.split("\t")[0] for line in listing.stdout.decode(errors="replace").splitlines()}
    trusted = git("config", "--get-all", "pii-guard.trustedRemote", check=False).stdout.decode().split()
    for remote in trusted:
        refs = git("for-each-ref", "--format=%(objectname)", f"refs/remotes/{remote}/").stdout.decode()
        known |= set(refs.split())
    exclude = [f"^{oid}" for oid in sorted(known) if set(oid) != {"0"} and exists(oid)]
    # A remote ref can point at something other than a commit; rev-list ignores those.
    return git("rev-list", "--stdin", data="\n".join([*tips, *exclude]).encode() + b"\n").stdout.decode().split()


# --- scanning ------------------------------------------------------------------


class Scanner:
    def __init__(self, rules: Rules):
        self.rules = rules
        self.findings: dict[Finding, None] = {}

    def add(self, source: str, place: str, hits: Iterable[tuple[str, str]]) -> None:
        for rule, shown in hits:
            self.findings.setdefault(Finding(source, place, rule, shown))

    def identity(self, source: str, role: str, value: str) -> None:
        """Check one 'Name <email> time zone' value."""
        match = IDENTITY.match(value)
        name, email = match.groups() if match else (value, "")
        if email.lower() not in self.rules.identity_allow and not GITHUB_NOREPLY.match(email):
            self.add(source, f"{role} email", [("email not on the allowlist", mask("email address"))])
        self.add(source, f"{role} name", self.rules.scan(name, set()))

    def message(self, source: str, text: str) -> None:
        allow = self.rules.identity_allow | self.rules.content_allow
        for number, line in enumerate(text.split("\n"), 1):
            self.add(source, f"message:{number}", self.rules.scan(line, allow))

    def headers(self, source: str, raw: bytes) -> None:
        """Check a raw commit or tag: its identities, embedded tags and message."""
        header, _, message = raw.decode("utf-8", "replace").partition("\n\n")
        in_mergetag = False
        for line in header.split("\n"):
            if line.startswith(" "):
                if not in_mergetag:
                    continue  # a signature
                if line.startswith(" tagger "):
                    self.identity(source, "merged tag tagger", line[len(" tagger ") :])
                else:
                    self.add(source, "merged tag message", self.rules.scan(line, self.rules.content_allow))
                continue
            key, _, value = line.partition(" ")
            in_mergetag = key == "mergetag"
            if key in ("author", "committer", "tagger"):
                self.identity(source, key, value)
        self.message(source, message)

    def name(self, source: str, kind: str, name: str) -> None:
        self.add(source, f"{kind} {self.rules.redact(name)}", self.rules.scan(name, self.rules.content_allow))

    def file(self, source: str, path: str, lines: list[tuple[int, bytes]]) -> None:
        # Random bytes can look like an email, so binary files get only the exact rules.
        binary = any(b"\0" in line for _, line in lines)
        generic = not binary and path.rsplit("/", 1)[-1] not in LOCKFILES
        shown = self.rules.redact(path)
        for number, line in lines:
            hits = self.rules.scan(line.decode("utf-8", "replace"), self.rules.content_allow, generic)
            self.add(source, f"{shown}:{number}", hits)

    def commits(self, commits: list[str]) -> None:
        if not commits:
            return
        for oid, raw in read_commits(commits):
            self.headers(label(oid), raw)
        ids = "\n".join(commits).encode() + b"\n"
        # -c limits a merge to what differs from every parent. The parents are checked
        # on their own if they are new. --text looks inside files that are binary or that
        # .gitattributes marks as -diff, except in merges: see merged_lines.
        diff = ("diff-tree", "--stdin", "-r", "-c", "--root", "--no-renames", "--no-ext-diff", "--no-textconv")
        for oid, path in changed_names(git(*diff, "--name-status", "-z", data=ids).stdout):
            self.name(label(oid), "file name", path)
        patch = ("-p", "-U0", "--text", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")
        command = ["git", *diff, *patch]
        # The ids go through a file: a long list on a pipe could deadlock with the output.
        with tempfile.TemporaryFile() as listing:
            listing.write(ids)
            listing.seek(0)
            with subprocess.Popen(command, stdin=listing, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as run:
                for oid, path, lines in added_lines(run.stdout):
                    self.file(label(oid), path, merged_lines(oid, path) if lines is None else lines)
        if run.returncode != 0:
            raise GuardError(f"'git diff-tree' failed with exit code {run.returncode}.")


def label(oid: str) -> str:
    return f"commit {oid[:10]}"


def changed_names(output: bytes) -> Iterator[tuple[str, str]]:
    """Yield (commit, path) for every file a commit leaves in place."""
    tokens = iter(output.split(b"\0"))
    oid = ""
    for token in tokens:
        if not token:
            continue
        if OBJECT_ID.match(token):
            oid = token.decode()
            continue
        path = next(tokens)
        if token.strip(b"D"):
            yield oid, path.decode("utf-8", "replace")


def merged_lines(oid: str, path: str) -> list[tuple[int, bytes]]:
    """The lines of a merge's file that no parent has, for a file Git will not diff."""
    parents = git("rev-parse", f"{oid}^@").stdout.decode().split()
    known: set[bytes] = set()
    for parent in parents:
        blob = git("cat-file", "blob", f"{parent}:{path}", check=False)  # fails if it has no such file
        known.update(blob.stdout.split(b"\n"))
    lines = git("cat-file", "blob", f"{oid}:{path}").stdout.split(b"\n")
    return [(number, line) for number, line in enumerate(lines, 1) if line not in known]


def added_lines(stream: Iterable[bytes]) -> Iterator[tuple[str, str, list[tuple[int, bytes]] | None]]:
    """Yield (commit, path, [(line number, line)]) from diff-tree patch output.

    The lines are None for a merge's binary or -diff file, because Git prints none.

    Hunk line counts decide what is content, so a line that merely looks like a diff
    header is never mistaken for one.
    """
    oid, path = "", ""
    lines: list[tuple[int, bytes]] = []
    old: list[int] = []  # lines left in each parent
    new = number = 0
    deleted = merged = False
    for line in stream:
        line = line.rstrip(b"\n")
        if new > 0 or any(old):
            if line.startswith(b"\\"):
                continue
            marks, text = line[: len(old)], line[len(old) :]
            if b"-" in marks:
                old = [left - (mark == ord("-")) for left, mark in zip(old, marks)]
                continue
            old = [left - (mark == ord(" ")) for left, mark in zip(old, marks)]
            if not marks.strip(b"+"):
                lines.append((number, text))
            new -= 1
            number += 1
            continue
        hunk = HUNK.match(line)
        if hunk:
            ranges = hunk.group(2).split()
            counts = [int(part.split(b",")[1]) if b"," in part else 1 for part in ranges]
            old, new = counts[:-1], counts[-1]
            number = int(ranges[-1].split(b",")[0])
        elif line.startswith(b"+++ "):
            path = unquote(line[4:].rstrip(b"\t"))[2:]
        elif line.startswith(b"deleted file mode "):
            deleted = True
        elif line.startswith(b"Binary files "):
            if not merged:
                raise GuardError(f"Git did not show the content of a file in {label(oid)}.")
            if not deleted:
                yield oid, path, None
        elif line.startswith(b"diff ") or OBJECT_ID.match(line):
            if lines:
                yield oid, path, lines
            lines, deleted = [], False
            merged = line.startswith((b"diff --combined ", b"diff --cc "))
            if merged:
                path = unquote(line.split(b" ", 2)[2])
            if not line.startswith(b"diff "):
                oid = line.decode()
    if lines:
        yield oid, path, lines


def unquote(path: bytes) -> str:
    """Undo the C-style quoting Git puts around unusual path names."""
    if path.startswith(b'"'):
        names = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}
        path = re.sub(
            rb"\\([0-7]{3}|.)",
            lambda m: bytes([int(m.group(1), 8)]) if len(m.group(1)) == 3 else names.get(m.group(1), m.group(1)),
            path[1:-1],
        )
    return path.decode("utf-8", "replace")


# --- entry points --------------------------------------------------------------


def report(findings: Iterable[Finding]) -> None:
    findings = list(findings)
    print(f"pii-guard: BLOCKED. Found {len(findings)} possible leak(s) of personal data.\n", file=sys.stderr)
    for finding in findings[:MAX_SHOWN]:
        print(f"  {finding.source}  {finding.place}  {finding.rule}: {finding.shown}", file=sys.stderr)
    if len(findings) > MAX_SHOWN:
        print(f"  ... and {len(findings) - MAX_SHOWN} more", file=sys.stderr)


def check_push(url: str, updates: str) -> int:
    if not is_github(url):
        return 0
    rules = load_rules(CONFIG_PATH)
    scanner = Scanner(rules)
    tips: list[str] = []
    old_tips: list[str] = []
    for line in updates.splitlines():
        _, local_oid, remote_ref, remote_oid = line.rsplit(" ", 3)  # the source can contain spaces
        if set(local_oid) == {"0"}:
            continue  # a deletion publishes nothing
        old_tips.append(remote_oid)
        ref = f"ref {rules.redact(remote_ref)}"
        scanner.name(ref, "name", remote_ref)
        kind, raw = read_object(local_oid)
        while kind == "tag":
            scanner.headers(ref, raw)
            local_oid = raw.split(b"\n", 1)[0].split()[1].decode()
            kind, raw = read_object(local_oid)
        if kind == "commit":
            tips.append(local_oid)
        else:
            raise GuardError(f"{ref} points to a {kind}, which this guard cannot check.")
    if tips:
        scanner.commits(commits_to_check(tips, old_tips, url))
    if not scanner.findings:
        return 0
    report(scanner.findings)
    print(
        "\nNothing was pushed. Remove each value from the commit that adds it: a later commit"
        "\nthat deletes it does not help, because the old commit is still pushed."
        f"\nIf a value is safe to publish, add it to an allowlist in {CONFIG_PATH}."
        "\nIf the commits came from another public repo, trust that remote in this repo:"
        "\n  git config --add pii-guard.trustedRemote <remote>",
        file=sys.stderr,
    )
    return 1


def check_commit(message: str) -> int:
    """Check a proposed message and the identity Git would record with it."""
    remotes = git("remote", check=False).stdout.decode().split()
    urls = [url for r in remotes for url in git("remote", "get-url", "--push", "--all", r).stdout.decode().split("\n") if url]
    if urls and not any(is_github(url) for url in urls):
        print("PASS (no GitHub remote)")
        return 0
    scanner = Scanner(load_rules(CONFIG_PATH))
    scanner.message("proposed commit", message)
    for role in ("author", "committer"):
        ident = git("var", f"GIT_{role.upper()}_IDENT").stdout.decode("utf-8", "replace")
        scanner.identity("configured identity", role, ident)
    if scanner.findings:
        report(scanner.findings)
        return 1
    print("PASS")
    return 0


def main(argv: list[str]) -> int:
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"  # check what is pushed, not a local stand-in
    config = CONFIG_PATH
    try:
        if argv[:1] == ["--check-config"]:
            config = Path(argv[1]) if len(argv) > 1 else CONFIG_PATH
            load_rules(config)
            print(f"{config} is valid.")
            return 0
        if argv[:1] == ["--check-commit"]:
            return check_commit(sys.stdin.read())
        if len(argv) != 2:
            raise GuardError("Expected the pre-push arguments: <remote> <url>.")
        return check_push(argv[1], sys.stdin.read())
    except ConfigError as error:
        print(f"pii-guard: BLOCKED. {error}\n\n{config_help(config)}", file=sys.stderr)
    except GuardError as error:
        print(f"pii-guard: BLOCKED. {error}", file=sys.stderr)
    except Exception as error:
        # Only the type: the text of an unexpected error could contain a scanned value.
        print(f"pii-guard: BLOCKED. Unexpected {type(error).__name__}, so the check did not finish.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
