"""
tests/test_secret_dump_guard.py

Regression tests for .claude/hooks/secret_dump_guard.py (issue #188).

PreToolUse prevention of known dump-command forms against private_vault/
paths -- not redaction, and not a guarantee. See the hook's own module
docstring for why. .env is owned by env_guard.py (tests/test_env_guard.py).

Matching is tested in-process through _matches_dump_command(); a few
end-to-end cases run the hook the way the harness does (JSON on stdin,
a deny decision or silence on stdout).

No test touches the real vault or the developer's .env: CLAUDE_PROJECT_DIR
points at a tmp project and PRIVATE_VAULT_PATH is removed from the
environment. The configured-vault tests give the tmp project a tmp .env
pointing at a tmp vault outside it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import PurePath
from types import SimpleNamespace

import pytest

from tests.conftest import HOOK_VAULT_NAME, hook_output, load_hook, relpath, run_hook

guard = load_hook("secret_dump_guard.py")
# The hook_utils the guard imported (load_hook put the hooks directory on
# sys.path), so shared tables compare by identity.
import hook_utils as guard_utils  # noqa: E402

# Hermetic default: no test reads the developer's checkout or .env.
pytestmark = pytest.mark.usefixtures("hermetic_hook_project")


def _run_hook(payload) -> subprocess.CompletedProcess:
    """The real hook process, with the environment the fixtures set up."""
    return run_hook("secret_dump_guard.py", payload)


DENY = [
    "xxd private_vault/memory/x.json",
    "cat private_vault/memory/x.json",
    # The #188 incident form, against a vault path.
    "tail -c 200 private_vault/memory/x.json | xxd",
    "hexdump private_vault/some_file.json",
    "Get-Content private_vault/memory/x.json",
    "type private_vault/memory/x.json",
    "less private_vault/notes.json",
    # shlex POSIX mode used to eat backslashes (C:xprivate_vaulta.json).
    r"cat C:\dev\proj\private_vault\memory\a.json",
    r"C:\Windows\System32\more.com C:\x\private_vault\a.json",
    "/usr/bin/cat /c/dev/proj/private_vault/a.json",
    "CAT.EXE private_vault/a.json",
    "GET-CONTENT private_vault/a.json",
    r"gc C:\dev\proj\private_vault\a.json",
    # Vault named without a trailing slash (the old substring check missed it).
    "cat ../private_vault",
    # Recursive content searches that name the vault.
    "grep -r KEY private_vault/",
    "grep -rn KEY ./private_vault",
    "egrep -R 'a|b' private_vault/memory",
    "rg KEY private_vault",
    "rg -uu KEY /c/dev/proj/private_vault",
    r"findstr /s /i KEY C:\dev\proj\private_vault\*.json",
    r"Select-String -Path C:\dev\proj\private_vault\*\*.json -Pattern KEY",
    # Named in one pipe stage, read in another.
    r"Get-ChildItem -Recurse C:\dev\proj\private_vault | Select-String KEY",
    "gci private_vault -r | sls KEY",
    "find private_vault -name '*.json' | xargs grep KEY",
    "ls private_vault | head",
    "printf KEY | grep -rf - private_vault/",
]

# Over-blocking guard. Each is an absence check; DENY above is the
# positive control (same function, same vault path, dump utility instead).
ALLOW = [
    "cat README.md",
    # 'category'/'heading' must not match the 'cat'/'head' blocklist.
    "echo 'category heading' private_vault/x",
    # Prose inside a quoted commit message is not a command.
    (
        'git commit -m "$(cat <<\'EOF\'\n'
        "fix: mentions private_vault/ in the commit body as prose text\n"
        "EOF\n"
        ')"'
    ),
    # Utility and path in different commands must not cross-contaminate.
    "cat README.md && echo done private_vault/x",
    "rg KEY src; Test-Path private_vault",
    "cat README.md\ntest -d private_vault",
    # A quoted pipe is part of a word, not a pipeline boundary.
    "echo 'cat | x' private_vault/x",
    # Existence checks are not listings.
    "Test-Path private_vault/memory",
    "test -d private_vault && echo present",
    # Searches that do not name the vault.
    "rg KEY src",
    "grep -rn PRIVATE_VAULT_PATH src/core",
    # A name that merely contains the directory name.
    "cat docs/private_vault.md",
    # .env moved to env_guard.py; the old substring match denied the example.
    "cat .env.example",
]


# Listing and counting a vault: entry names are record IDs. Each template
# runs once against a vault path (deny) and once against src/ (allow, the
# absence counterpart), so the rule is about the path, not the utility.
LISTING = [
    "ls {}",
    "ls -la {}/memory/",
    "dir {}",
    "gci {}",
    "Get-ChildItem -Path {} -Name",
    "tree {}",
    "find {} -name '*.json'",
    "wc -l {}/memory/x.json",
    "ls {} | wc -l",
    "ls {} | head",
]


@pytest.mark.parametrize("template", LISTING)
def test_denies_listing_a_vault(template):
    assert guard._matches_dump_command(template.format("private_vault")) is not None


@pytest.mark.parametrize("template", LISTING)
def test_allows_the_same_listing_elsewhere(template):
    """Absence counterpart of test_denies_listing_a_vault."""
    assert guard._matches_dump_command(template.format("src")) is None


# A vault named only inside a flag value. The hermetic project has no vault
# directory and no configured vault, so only the name rule can catch these.
FLAG_VALUE_DENY = [
    "grep --file=private_vault/x.json notes.txt",
    "grep -r --exclude-dir=src KEY --file=private_vault/x",
    "rg KEY --ignore-file=../private_vault/x",
    "Get-Content -Path:private_vault/a.json",
    r"gc -LiteralPath:C:\dev\proj\private_vault\a.json",
    "Select-String -Pattern KEY -Path:/c/dev/proj/PRIVATE_VAULT/memory/a.json",
    "ls --directory=private_vault",
]


@pytest.mark.parametrize("command", FLAG_VALUE_DENY)
def test_denies_vault_named_in_a_flag_value_without_a_vault_directory(hermetic_hook_project, command):
    assert not (hermetic_hook_project / "private_vault").exists()
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", FLAG_VALUE_DENY)
def test_allows_the_same_flag_value_elsewhere(hermetic_hook_project, command):
    """Absence counterpart: the same flag forms naming src/ are allowed, so
    the deny above is about the vault name, not the flag syntax."""
    elsewhere = command.replace("private_vault", "src").replace("PRIVATE_VAULT", "src").replace("priv*", "src")
    assert guard._matches_dump_command(elsewhere, str(hermetic_hook_project)) is None


def test_hook_process_denies_flag_value_without_a_vault_directory(hermetic_hook_project):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "grep --file=private_vault/x.json notes.txt"},
        "cwd": str(hermetic_hook_project),
    }
    output = hook_output(_run_hook(payload))
    assert output["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", DENY)
def test_denies_known_dump_forms(command):
    assert guard._matches_dump_command(command) is not None


@pytest.mark.parametrize("command", ALLOW)
def test_allows_safe_patterns(command):
    assert guard._matches_dump_command(command) is None


def test_hook_process_denies_with_reason():
    payload = json.dumps({"tool_name": "PowerShell", "tool_input": {"command": "gc private_vault/a.json"}})
    result = _run_hook(payload)
    assert result.returncode == 0
    output = hook_output(result)
    assert output["permissionDecision"] == "deny"
    assert "gc" in output["permissionDecisionReason"]
    assert "#188" in output["permissionDecisionReason"]


@pytest.mark.parametrize(
    "raw",
    ["", json.dumps({"tool_name": "Bash", "tool_input": {}})],
    ids=["empty-stdin", "missing-command"],
)
def test_malformed_input_does_not_crash(raw):
    result = _run_hook(raw)
    assert result.returncode == 0
    assert result.stdout.strip() == ""


# ---------------------------------------------------------------------------
# Vaults by location: the in-repo private_vault/ and PRIVATE_VAULT_PATH
# ---------------------------------------------------------------------------

IN_REPO_DENY = [
    "cd private_vault && cat memory/rec.json",
    "Set-Location private_vault/memory; gc rec.json",
    "grep -r KEY .",           # grep ignores .gitignore
    "grep -rn KEY",            # no path: the cwd
    "rg -uu KEY .",            # .gitignore switched off
    "rg -u build .",
    "rg --no-ignore KEY",
    "Get-ChildItem -Recurse | Select-String KEY",
    "find . -name '*.json' | xargs grep KEY",
    # Recursive listings from the project root enumerate vault entries.
    "find . -name '*.json'",
    "ls -R",
    "Get-ChildItem -Recurse",
    "tree",
    "dir /s /b",
    "cd private_vault && ls",
]

IN_REPO_ALLOW = [
    "rg KEY .",                # rg honours .gitignore: the vault is skipped
    "rg KEY",
    "rg build .",              # a `u` in a positional is not -u
    "grep -r KEY src",
    "Get-ChildItem src -Recurse | Select-String KEY",
    "cd src && cat a.py",
    "ls",                      # top level: only the vault directory's own name
    "find src -name '*.py'",
    "gci src -Recurse",
    "cd src && ls",
]


@pytest.mark.parametrize("command", IN_REPO_DENY)
def test_in_repo_vault_by_location(in_repo_vault_project, command):
    assert guard._matches_dump_command(command, str(in_repo_vault_project)) is not None


@pytest.mark.parametrize("command", IN_REPO_DENY)
def test_in_repo_vault_by_location_is_off_without_the_directory(hermetic_hook_project, command):
    """Absence counterpart of the test above: same commands, no vault."""
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


@pytest.mark.parametrize("command", IN_REPO_ALLOW)
def test_in_repo_vault_allows(in_repo_vault_project, command):
    assert guard._matches_dump_command(command, str(in_repo_vault_project)) is None


@pytest.fixture
def configured(configured_vault):
    """configured_vault, plus the command-template fields built from it."""
    c = configured_vault
    return SimpleNamespace(
        project=c.project,
        outside=c.outside,
        vault=c.vault,
        fmt=dict(
            vault=str(c.vault),
            vault_posix=c.vault.as_posix(),
            rel=relpath(c.vault, c.project),
            rel_bs=relpath(c.vault, c.project, "\\"),
            outside=str(c.outside),
            rel_outside=relpath(c.outside, c.project),
            rel_outside_bs=relpath(c.outside, c.project, "\\"),
        ),
    )


# (command template, cwd: "project" or "outside")
CONFIG_DENY = [
    ("cat {vault}/memory/rec.json", "project"),
    ("cat {vault_posix}/zz_probe/none.json", "project"),
    ("Get-Content {rel}/memory/rec.json", "project"),
    (r"type {rel_bs}\memory\rec.json", "project"),
    ("cat {rel_outside}/Ember*/memory/rec.json", "project"),
    ("sls KEY -Path:{rel}/memory/rec.json", "project"),
    ("Select-String -Path {vault}/*/*.json -Pattern KEY", "project"),
    ("cd {rel} && cat memory/rec.json", "project"),
    ("Set-Location {vault}; gc memory/rec.json", "project"),
    ("grep -r KEY {rel_outside}", "project"),
    ("rg KEY {outside}", "project"),
    (r"findstr /s KEY {rel_outside_bs}\*.json", "project"),
    (r"Get-ChildItem -Recurse {rel_outside_bs} | Select-String KEY", "project"),
    ("find {rel_outside} -name '*.json' | xargs grep KEY", "project"),
    ("grep -r KEY", "outside"),
    ("rg KEY", "outside"),
    # Listings and counts.
    ("ls {rel}", "project"),
    (r"dir {vault}", "project"),
    (r"gci {rel_bs}\memory", "project"),
    ("tree {rel}", "project"),
    ("wc -l {rel}/memory/rec.json", "project"),
    ("find {rel_outside}", "project"),
    ("ls -R {rel_outside}", "project"),
    (r"Get-ChildItem -Recurse {rel_outside_bs}", "project"),
    (r"dir /s {rel_outside_bs}", "project"),
    ("tree {rel_outside}", "project"),
    ("find .", "outside"),
    ("cd {rel} && ls", "project"),
    ("Set-Location {vault}; Get-ChildItem", "project"),
]

CONFIG_ALLOW = [
    ("cat src/a.py", "project"),
    ("grep -r KEY src", "project"),
    ("rg KEY", "project"),
    ("ls {rel_outside}", "project"),                # top level: only the vault's own name
    ("gci {rel_outside}", "project"),
    ("Test-Path {rel}", "project"),
    ("wc -l {rel_outside}/notes.txt", "project"),
    ("cat {rel_outside}/notes.txt", "project"),
    ("grep KEY {rel_outside}/*.txt", "project"),    # not recursive
    ("Get-ChildItem {rel_outside} | Select-String KEY", "project"),
    ("cd {rel_outside} && cat notes.txt", "project"),
]


def _config_case(case, c) -> tuple[str, str]:
    template, cwd = case
    return template.format(**c.fmt), str(c.project if cwd == "project" else c.outside)


@pytest.mark.parametrize("case", CONFIG_DENY, ids=lambda case: case[0])
def test_configured_vault_denies(configured, case):
    assert guard._matches_dump_command(*_config_case(case, configured)) is not None


@pytest.mark.parametrize("case", CONFIG_ALLOW, ids=lambda case: case[0])
def test_configured_vault_allows(configured, case):
    assert guard._matches_dump_command(*_config_case(case, configured)) is None


@pytest.mark.parametrize("off", ["no-env-file", "vault-missing"])
def test_configured_rules_are_off_without_a_configured_vault(configured, off):
    """Absence counterpart of test_configured_vault_denies: every deny
    command, against the same tree with the configuration taken away."""
    cases = [_config_case(case, configured) for case in CONFIG_DENY]
    if off == "no-env-file":
        (configured.project / ".env").unlink()
    else:
        shutil.rmtree(configured.vault)
    assert [c for c, cwd in cases if guard._matches_dump_command(c, cwd) is not None] == []


def test_configured_vault_hook_process_uses_payload_cwd(configured):
    payload = {"tool_name": "Bash", "tool_input": {"command": "grep -r KEY"}, "cwd": str(configured.outside)}
    result = _run_hook(payload)
    output = hook_output(result)
    assert output["permissionDecision"] == "deny"
    reason = output["permissionDecisionReason"].lower()
    assert HOOK_VAULT_NAME.lower() not in reason
    # Same command from the project root: no reach, no output.
    payload["cwd"] = str(configured.project)
    assert _run_hook(payload).stdout.strip() == ""


# ---------------------------------------------------------------------------
# Substitution, wrappers, nested shells and keywords. The hermetic project has
# no vault directory, so only the name rule can catch these. Each DENY form
# also runs with src/ in place of the vault (absence counterpart), so the deny
# is about the vault name, not the syntax.
# ---------------------------------------------------------------------------

WRAPPED_DENY = [
    "echo $(cat private_vault/a.json)",
    "x=$(cat private_vault/a.json)",
    "if true; then cat private_vault/a.json; fi",
    "FOO=1 cat private_vault/a.json",
    "sudo cat private_vault/a.json",
    "env cat private_vault/a.json",
    'bash -c "cat private_vault/a.json"',
    "PowerShell echo (gc private_vault/a.json)",
    "echo `cat private_vault/a.json`",
    'sh -c "cat private_vault/a.json"',
    'pwsh -Command "gc private_vault/a.json"',
    'powershell -Command "gc private_vault/a.json"',
    "time cat private_vault/a.json",
    "nice cat private_vault/a.json",
    "nohup cat private_vault/a.json",
    # flags of the wrappers, stacked wrappers, more keywords
    "sudo -u root cat private_vault/a.json",
    "env -i FOO=1 cat private_vault/a.json",
    "nice -n 5 cat private_vault/a.json",
    "FOO=1 BAR=2 sudo env time cat private_vault/a.json",
    "while read l; do cat private_vault/a.json; done",
    "{ cat private_vault/a.json; }",
    "! cat private_vault/a.json",
    "x=1; sudo cat private_vault/a.json",
    "cat private_vault/a.json | sudo tee out.txt",
    # nested shells
    'bash -lc "cat private_vault/a.json"',
    'zsh -c "cat private_vault/a.json"',
    'pwsh -NoProfile -ExecutionPolicy Bypass -Command "gc private_vault/a.json"',
    'pwsh -NoProfile -c "gc private_vault/a.json"',
    'cmd /c "type private_vault/a.json"',
    'cmd.exe /k type private_vault/a.json',
    'eval "cat private_vault/a.json"',
    'bash -c "echo $(cat private_vault/a.json)"',
    "bash -c \"bash -c 'cat private_vault/a.json'\"",
    # substitution forms
    'echo "$(cat private_vault/a.json)"',
    'echo "a $(echo $(cat private_vault/a.json)) b"',
    "echo $(echo `cat private_vault/a.json`)",
    "cat <(cat private_vault/a.json)",
    "diff <(cat private_vault/a.json) other",
    "tee >(cat private_vault/a.json)",
    # heredocs: a script is executed, a bare delimiter is expanded
    "bash <<'EOF'\ncat private_vault/a.json\nEOF\n",
    "cat <<EOF\n$(cat private_vault/a.json)\nEOF\n",
    # named in one stage, read by xargs in another
    "echo private_vault/a.json | sudo xargs cat",
    # any command naming a vault, not only the readers
    "python private_vault/x.py",
    "git add private_vault",
    "rm private_vault/a.json",
    "cp private_vault/a.json out.json",
]


@pytest.mark.parametrize("command", WRAPPED_DENY)
def test_denies_readers_behind_wrappers_and_substitution(hermetic_hook_project, command):
    assert not (hermetic_hook_project / "private_vault").exists()
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", WRAPPED_DENY)
def test_allows_the_same_wrapped_forms_elsewhere(hermetic_hook_project, command):
    """Absence counterpart: the same syntax over src/ is allowed."""
    elsewhere = command.replace("private_vault", "src")
    assert guard._matches_dump_command(elsewhere, str(hermetic_hook_project)) is None


# Single quotes are literal; the same text in double quotes is substituted.
def test_single_quoted_substitution_is_literal(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("echo '$(cat private_vault/a.json)'", cwd) is None
    assert guard._matches_dump_command('echo "$(cat private_vault/a.json)"', cwd) is not None
    assert guard._matches_dump_command("echo '`cat private_vault/a.json`'", cwd) is None
    assert guard._matches_dump_command("echo `cat private_vault/a.json`", cwd) is not None


def test_quoted_heredoc_body_is_literal_text_only_for_a_receiver_that_stores_it(hermetic_hook_project):
    """A quoted-delimiter body fed to tee is text no command receives. Fed to
    a bare cat it is printed, and is scanned (as the ember-2-installer guard
    scans it). Control: behind a bare delimiter tee's body runs its
    substitution."""
    cwd = str(hermetic_hook_project)
    body = "see private_vault/a.json and $(cat private_vault/a.json)"
    stored = f"tee notes.txt <<'EOF'\n{body}\nEOF\n"
    assert guard._matches_dump_command(stored, cwd) is None
    assert guard._matches_dump_command(f"cat <<'EOF'\n{body}\nEOF\n", cwd) is not None
    assert guard._matches_dump_command(stored.replace("'EOF'", "EOF"), cwd) is not None


def _nest(inner: str, levels: int) -> str:
    command = inner
    for _ in range(levels):
        command = f"echo $({command})"
    return command


def test_nesting_is_walked_to_the_depth_cap_and_denied_past_it(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command(_nest("echo hi", 3), cwd) is None
    assert guard._matches_dump_command(_nest("echo hi", 8), cwd) is None
    assert guard._matches_dump_command(_nest("cat private_vault/a.json", 8), cwd) == "cat"
    # Past the cap the walk stops and denies, whatever is inside.
    assert guard._matches_dump_command(_nest("echo hi", 9), cwd) == "nested command"
    assert guard._matches_dump_command(_nest("cat private_vault/a.json", 9), cwd) is not None


@pytest.mark.parametrize(
    "command",
    [
        "echo $(cat private_vault/a.json)",
        "sudo cat private_vault/a.json",
        'bash -c "cat private_vault/a.json"',
        "PowerShell echo (gc private_vault/a.json)",
    ],
)
def test_hook_process_denies_wrapped_forms(hermetic_hook_project, command):
    cwd = str(hermetic_hook_project)
    denied = _run_hook({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd})
    assert hook_output(denied)["permissionDecision"] == "deny"
    allowed = _run_hook(
        {"tool_name": "Bash", "tool_input": {"command": command.replace("private_vault", "src")}, "cwd": cwd}
    )
    assert allowed.returncode == 0
    assert allowed.stdout.strip() == ""


def test_hook_process_denies_nesting_past_the_cap(hermetic_hook_project):
    payload = {"tool_name": "Bash", "tool_input": {"command": _nest("echo hi", 9)}, "cwd": str(hermetic_hook_project)}
    assert hook_output(_run_hook(payload))["permissionDecision"] == "deny"
    payload["tool_input"]["command"] = _nest("echo hi", 3)
    assert _run_hook(payload).stdout.strip() == ""


# Print and test commands are checked for redirection targets only.
PRINT_DENY = [
    "echo hi > private_vault/out.txt",
    "printf x >> private_vault/out.txt",
    "Write-Output hi > private_vault/out.txt",
    "Write-Host hi > private_vault/out.txt",
    "test -d x 2> private_vault/err",
    "mkdir -p x > private_vault/log",
    "echo x | tee private_vault/o.txt",
]

PRINT_ALLOW = [
    "echo private_vault/a.json",
    "printf '%s' private_vault",
    "Write-Host private_vault",
    "Write-Output private_vault/a.json",
    "test -d private_vault",
    "[ -d private_vault ] && echo present",
    "[[ -d private_vault ]]",
    "Test-Path private_vault/memory",
    "mkdir private_vault",
    "mkdir -p private_vault/memory",
    "cd private_vault",
    "FOO=1 echo private_vault",
    "sudo test -d private_vault",
]


@pytest.mark.parametrize("command", PRINT_DENY)
def test_denies_a_vault_named_as_a_redirection_target(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", PRINT_DENY)
def test_allows_the_same_redirection_elsewhere(hermetic_hook_project, command):
    assert guard._matches_dump_command(command.replace("private_vault", "src"), str(hermetic_hook_project)) is None


@pytest.mark.parametrize("command", PRINT_ALLOW)
def test_allows_print_and_test_commands_naming_a_vault(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


def test_print_command_feeding_a_reader_is_still_denied(hermetic_hook_project):
    """Control for PRINT_ALLOW: the same echo, piped into a reader, is a read."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("echo private_vault/a.json", cwd) is None
    assert guard._matches_dump_command("echo private_vault/a.json | xargs cat", cwd) is not None


# ---------------------------------------------------------------------------
# The pattern operand of a content search is text, not a path; a wildcard names
# a vault only with the literal text "vault" in it
# ---------------------------------------------------------------------------

PATTERN_ALLOW = [
    "rg private_vault src",
    'grep -rn "private_vault" .',
    "cat p*",
    "ls *t",
    "rg -e private_vault src",
    "rg --regexp=private_vault src",
    "rg -C 2 private_vault src",
    "rg -n --glob '*.py' private_vault src",
    "grep -rn -e private_vault src",
    "egrep -r private_vault src",
    "ag private_vault src",
    "ack private_vault src",
    "Select-String -Pattern private_vault -Path src/a.txt",
    "Select-String -Pattern:private_vault src/a.txt",
    "sls private_vault src/a.txt",
    "findstr /c:private_vault src/a.txt",
    "findstr /s private_vault src/a.txt",
    "cat p?",
    "ls p[a-z]*",
    "cat --input=priv*/x.json",
    "ls private_vau*",
]

# Same utilities with the vault as a path operand. PATTERN_ALLOW's controls.
PATTERN_DENY = [
    "rg KEY private_vault",
    "rg private_vault private_vault",
    "rg -e KEY private_vault",
    "rg -C 2 KEY private_vault",
    "grep -f private_vault/pat.txt src",
    "grep -rn KEY private_vault",
    "ag KEY private_vault",
    "Select-String -Pattern KEY -Path private_vault/a.txt",
    "Select-String private_vault -Path private_vault/a.txt",
    "findstr /c:KEY private_vault/a.txt",
    "findstr /s KEY private_vault/a.txt",
    "cat private_vault/a.json",
    "ls *vault*",
    "ls *vault",
    "cat p*vault/a.json",
    "cat --input=*vault*/x.json",
]


@pytest.mark.parametrize("command", PATTERN_ALLOW)
def test_pattern_text_and_plain_wildcards_do_not_name_a_vault(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


@pytest.mark.parametrize("command", PATTERN_DENY)
def test_a_vault_operand_is_still_denied(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize(
    "name, expected",
    [
        ("private_vault", True),
        ("a/PRIVATE_VAULT/b", True),
        ("*vault*", True),
        ("p*vault", True),
        ("priv*", False),
        ("p*", False),
        ("*t", False),
        ("private_vau?", False),
        ("docs/private_vault.md", False),
        ("src", False),
        (None, False),
    ],
)
def test_names_vault_operand(name, expected):
    vault_guard = load_hook("vault_guard.py")
    assert vault_guard.names_vault_operand(name) is expected


def test_a_real_vault_still_catches_plain_wildcards(in_repo_vault_project):
    """Control for the wildcard rule: with a vault directory in the cwd, the
    same globs match it by location."""
    cwd = str(in_repo_vault_project)
    for command in ("cat p*", "ls *t", "cat priv*/top.json", "cat --input=priv*/top.json", "ls private_vau*"):
        assert guard._matches_dump_command(command, cwd) is not None, command
    # Pattern text stays text, vault or not; a search with no root walks the cwd.
    assert guard._matches_dump_command("grep -rn private_vault src", cwd) is None
    assert guard._matches_dump_command("rg private_vault src", cwd) is None
    assert guard._matches_dump_command("grep -rn private_vault", cwd) is not None


# ---------------------------------------------------------------------------
# Flag values are not search roots; a root that does not exist adds the cwd
# ---------------------------------------------------------------------------

# From an ancestor of an out-of-project vault (rg/ag cannot skip it by
# .gitignore). Each is a recursive search or listing with no root of its own.
ANCESTOR_DENY = [
    "rg -C 2 KEY",
    'rg -g "*.json" KEY',
    "grep -rn -A 2 KEY",
    "Get-ChildItem -Recurse -Depth 3",
    "rg --context 2 KEY",
    "rg -A2 -g '*.json' KEY",
    "rg --glob '*.json' --max-count 3 KEY",
    "rg -t py KEY",
    "rg -j 4 KEY",
    "rg -u -C 2 KEY",
    "grep -rn --include '*.json' KEY",
    "grep -rn --exclude-dir node_modules KEY",
    "grep -rn -m 3 KEY",
    "grep -rnA 2 KEY",
    "ag -A 2 KEY",
    "Get-ChildItem -Recurse -Include *.json",
    "Get-ChildItem -Recurse -Filter *.json",
    "gci -r -Exclude x",
    "gci -Recurse -Depth:3",
    "gci -Recurse -Dep 3",
    "gci -Recurse -Incl *.json",
    "tree -L 2",
    # Unchanged controls: no flag value involved.
    "rg KEY",
    "grep -rn KEY",
    "Get-ChildItem -Recurse",
]

# Roots that do not exist: they may be a flag value this parser missed.
MISSING_ROOT_DENY = [
    "rg KEY nosuchdir",
    "grep -rn KEY nosuchdir",
    "ag KEY nosuchdir",
]


@pytest.mark.parametrize("command", ANCESTOR_DENY)
def test_flag_values_are_not_roots(configured, command):
    assert guard._matches_dump_command(command, str(configured.outside)) is not None


@pytest.mark.parametrize("command", ANCESTOR_DENY)
def test_the_same_search_with_a_real_root_is_allowed(configured, command):
    """Absence counterpart: the same flags, with an existing root that is not
    an ancestor of the vault."""
    src = str(configured.project / "src")
    assert guard._matches_dump_command(f"{command} {src}", str(configured.outside)) is None


@pytest.mark.parametrize("command", MISSING_ROOT_DENY)
def test_a_root_that_does_not_exist_adds_the_cwd(configured, command):
    assert guard._matches_dump_command(command, str(configured.outside)) is not None
    existing = command.replace("nosuchdir", str(configured.project / "src"))
    assert guard._matches_dump_command(existing, str(configured.outside)) is None


def test_missing_root_rule_is_limited_to_the_search_family(configured):
    """find and the listers name their roots strictly: a missing one is just
    a missing path."""
    cwd = str(configured.outside)
    assert guard._matches_dump_command("find nosuchdir -name x", cwd) is None
    assert guard._matches_dump_command("Get-ChildItem -Recurse nosuchdir", cwd) is None
    # Control: the same utilities with no root walk the cwd.
    assert guard._matches_dump_command("find -name x", cwd) is not None


IN_PROJECT_U_DENY = [
    "rg -u -C 2 KEY",
    'rg -uu -g "*.json" KEY',
    "rg --no-ignore -A 2 KEY",
    "grep -rn -A 2 KEY",
    "Get-ChildItem -Recurse -Depth 3",
]


@pytest.mark.parametrize("command", IN_PROJECT_U_DENY)
def test_flag_values_with_the_in_project_vault(in_repo_vault_project, command):
    assert guard._matches_dump_command(command, str(in_repo_vault_project)) is not None
    assert guard._matches_dump_command(f"{command} src", str(in_repo_vault_project)) is None


def test_gitignore_still_hides_the_in_project_vault_from_rg(in_repo_vault_project):
    """Control for IN_PROJECT_U_DENY: without -u, rg skips the ignored vault
    whatever its flags."""
    cwd = str(in_repo_vault_project)
    assert guard._matches_dump_command("rg -C 2 KEY", cwd) is None
    assert guard._matches_dump_command("rg -u -C 2 KEY", cwd) is not None


def test_listing_the_cwd_ignores_flag_values(in_repo_vault_project):
    """`gci -Depth 3` inside a vault lists the cwd; 3 is not a path."""
    cwd = str(in_repo_vault_project)
    assert guard._matches_dump_command("cd private_vault && gci -Depth 3", cwd) is not None
    assert guard._matches_dump_command("cd src && gci -Depth 3", cwd) is None


# ---------------------------------------------------------------------------
# Installer lean-review (PR #43) findings ported: backslash escapes, the words
# of a substitution, the inert-consumer heredoc rule, more nested shells, a
# vault file run as a command. Hermetic project: no vault directory, so only
# the name rule applies unless a test builds a vault. Each deny form has a
# twin over src/ (same syntax, no vault) that must pass.
# ---------------------------------------------------------------------------

ESCAPE_DENY = [
    r"echo \' ; cat private_vault/a.json",
    r"echo it\'s; cat private_vault/a.json",
    r"echo 'it'\''s' ; cat private_vault/a.json",
    r"echo \' $(cat private_vault/a.json)",
    r'echo \" ; cat private_vault/a.json',
    r'echo "say \"hi\"" ; cat private_vault/a.json',
    r"echo \` ; cat private_vault/a.json",
    # A PowerShell path ending in a backslash inside quotes: no Bash escape.
    'gc "C:\\x\\private_vault\\"',
    'type "C:\\x\\private_vault\\a.json"',
]


@pytest.mark.parametrize("command", ESCAPE_DENY)
def test_a_backslash_escape_does_not_hide_the_rest_of_the_line(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", ESCAPE_DENY)
def test_the_same_escapes_over_src_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command.replace("private_vault", "src"), str(hermetic_hook_project)) is None


def test_quote_scan_controls(hermetic_hook_project):
    """Controls for the escape cases: a correctly quoted apostrophe never hid
    anything, and an escaped quote keeps its text literal."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command('echo "it\'s" ; cat private_vault/a.json', cwd) is not None
    # \' is a literal quote, so the single-quoted-looking text stays one word.
    assert guard._matches_dump_command(r"echo \'private_vault\' ", cwd) is None
    assert guard._matches_dump_command(r"echo \' ; cat src/a.py", cwd) is None


SUBSTITUTION_WORD_DENY = [
    "cat $(echo private_vault/a.json)",
    "cat $(printf %s private_vault/a.json)",
    "cat `echo private_vault/a.json`",
    'cat "$(echo private_vault/a.json)"',
    "head -1 $(echo private_vault/a.json)",
    "cat $(cat <<EOF\nprivate_vault/a.json\nEOF\n)",
    "cat $(cat <<'EOF'\nprivate_vault/a.json\nEOF\n)",
    'cat "$(cat <<\'EOF\'\nprivate_vault/a.json\nEOF\n)"',
    "echo $(echo private_vault/a.json) | xargs cat",
    "python $(echo private_vault/x.py)",
]


@pytest.mark.parametrize("command", SUBSTITUTION_WORD_DENY)
def test_substitution_output_is_checked_as_operands_of_the_outer_command(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", SUBSTITUTION_WORD_DENY)
def test_the_same_substitutions_over_src_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command.replace("private_vault", "src"), str(hermetic_hook_project)) is None


def test_substitution_words_only_count_for_the_stage_that_holds_them(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    # echo prints its operands: nothing is read.
    assert guard._matches_dump_command("echo $(echo private_vault/a.json)", cwd) is None
    # Control: the same words reach a reader.
    assert guard._matches_dump_command("cat $(echo private_vault/a.json)", cwd) is not None
    # A substitution in another stage does not leak its words into this one.
    assert guard._matches_dump_command("cat src/a.py; echo $(echo private_vault/a.json)", cwd) is None


def test_substitution_words_check_a_configured_vault_by_location(configured):
    cwd = str(configured.project)
    target = f"{configured.vault.as_posix()}/memory/rec.json"
    assert guard._matches_dump_command(f"cat $(echo {target})", cwd) is not None
    assert guard._matches_dump_command(f"cat $(printf %s {target})", cwd) is not None
    assert guard._matches_dump_command(f"cat $(echo {configured.outside.as_posix()}/notes.txt)", cwd) is None


# A body is dropped only for a receiver that stores it (a bare top-level cat
# prints it, so it is scanned, as in the ember-2-installer guard).
INERT_HEREDOC = [
    "tee notes.txt <<'EOF'\n{body}\nEOF\n",
    "git commit -F - <<'EOF'\n{body}\nEOF\n",
    "gh pr create --body-file - <<'EOF'\n{body}\nEOF\n",
    "git commit -m \"$(cat <<'EOF'\n{body}\nEOF\n)\"",
]
SCRIPT_RECEIVERS = [
    "cat <<'EOF'\n{body}\nEOF\n",
    "cat > run.sh <<'EOF'\n{body}\nEOF\n",
    "cat > run.sh <<EOF\n{body}\nEOF\n",
    "bash <<'EOF'\n{body}\nEOF\n",
    "python3.12 <<'EOF'\n{body}\nEOF\n",
    "python <<'EOF'\n{body}\nEOF\n",
    "sqlite3 <<'EOF'\n{body}\nEOF\n",
    "sudo bash <<'EOF'\n{body}\nEOF\n",
    "cat <<'EOF' | bash\n{body}\nEOF\n",
    "cat <<'EOF' | sh -s\n{body}\nEOF\n",
    "cat <<'EOF' | python3.12 -\n{body}\nEOF\n",
    "echo \"$(cat <<'EOF'\n{body}\nEOF\n)\"",
    "git log $(cat <<'EOF'\n{body}\nEOF\n)",
    "xargs <<'EOF'\n{body}\nEOF\n",
]


PROSE_BODY = "see private_vault/a.json for details"


@pytest.mark.parametrize("template", INERT_HEREDOC)
def test_a_body_given_to_an_inert_consumer_is_text(hermetic_hook_project, template):
    command = template.format(body=PROSE_BODY)
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


@pytest.mark.parametrize("template", SCRIPT_RECEIVERS)
def test_the_same_body_is_scanned_when_the_receiver_runs_or_reads_it(hermetic_hook_project, template):
    """Control for the allow cases above: identical body text, a receiver
    that is not inert (a shell, an interpreter incl. versioned names,
    sqlite3, xargs, a pipe, or a substitution used as words)."""
    assert guard._matches_dump_command(template.format(body=PROSE_BODY), str(hermetic_hook_project)) is not None
    # And the receiver alone is not the cause: no vault in the body, no deny.
    assert guard._matches_dump_command(template.format(body="see src/a.py"), str(hermetic_hook_project)) is None


def test_an_unquoted_delimiter_still_runs_its_substitutions(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    body = "$(cat private_vault/a.json)"
    assert guard._matches_dump_command(f"cat <<EOF\n{body}\nEOF\n", cwd) is not None
    assert guard._matches_dump_command(f"tee out.txt <<EOF\n{body}\nEOF\n", cwd) is not None
    assert guard._matches_dump_command("cat <<EOF\n$(cat src/a.py)\nEOF\n", cwd) is None


NESTED_SHELL_FORMS = [
    "wsl cat {t}",
    "wsl -e cat {t}",
    "wsl --exec cat {t}",
    "wsl -- cat {t}",
    "wsl -d Ubuntu cat {t}",
    "wsl -u root -- cat {t}",
    "wsl --cd /tmp cat {t}",
    "wsl.exe cat {t}",
    'wsl bash -c "cat {t}"',
    'fish -c "cat {t}"',
    'csh -c "cat {t}"',
    'tcsh -c "cat {t}"',
    'bash -c "cat {t}"',
]


@pytest.mark.parametrize("form", NESTED_SHELL_FORMS)
def test_nested_shells_are_walked_for_a_configured_vault(configured, form):
    cwd = str(configured.project)
    vault = form.format(t=f"{configured.vault.as_posix()}/memory/rec.json")
    assert guard._matches_dump_command(vault, cwd) is not None
    # Control: the same wrapper over a file next to the vault.
    other = form.format(t=f"{configured.outside.as_posix()}/notes.txt")
    assert guard._matches_dump_command(other, cwd) is None


@pytest.mark.parametrize("form", NESTED_SHELL_FORMS)
def test_nested_shells_are_walked_for_the_name_rule(hermetic_hook_project, form):
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command(form.format(t="private_vault/a.json"), cwd) is not None
    assert guard._matches_dump_command(form.format(t="src/a.py"), cwd) is None


COMMAND_WORD_DENY = [
    "./private_vault/run.sh",
    "private_vault/run.sh --flag",
    "sudo ./private_vault/run.sh",
    "FOO=1 ./private_vault/run.sh",
    "(./private_vault/run.sh)",
    "true && ./private_vault/run.sh",
    "xargs -n1 ./private_vault/run.sh",
    "python3.12 <<'EOF'\nprint(open('private_vault/a.json').read())\nEOF\n",
    "bash -c ./private_vault/run.sh",
]


@pytest.mark.parametrize("command", COMMAND_WORD_DENY)
def test_running_a_file_under_a_vault_is_denied(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", COMMAND_WORD_DENY)
def test_running_the_same_file_elsewhere_is_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command.replace("private_vault", "scripts"), str(hermetic_hook_project)) is None


def test_the_command_word_rule_matches_a_component_not_a_substring(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("./scripts/run.sh", cwd) is None
    assert guard._matches_dump_command("./scripts/private_vault_notes.sh", cwd) is None
    assert guard._matches_dump_command("./scripts/run_private_vault.sh", cwd) is None
    assert guard._matches_dump_command("./private_vault/run.sh", cwd) is not None


def test_a_wildcard_through_a_vault_alias_is_denied(in_repo_vault_project):
    """The configured vault is a junction or symlink alias of the in-project
    one: a glob through the alias needs the alias's own spelling, which the
    dedup in vault_dirs must keep."""
    project = in_repo_vault_project
    try:
        _link(project / "private_vault", project / "alias")
    except (OSError, AttributeError) as exc:
        pytest.skip(f"cannot create a directory link here: {exc}")
    (project / ".env").write_text("PRIVATE_VAULT_PATH=alias\n", encoding="utf-8")
    cwd = str(project)
    for command in ("cat alias/*.json", "cat al*/top.json", "cat alias/top.json", "ls alias", "ls al*"):
        assert guard._matches_dump_command(command, cwd) is not None, command
    assert guard._matches_dump_command("cat src/*.py", cwd) is None
    assert guard._matches_dump_command("ls src", cwd) is None


def _link(target, link) -> None:
    import os
    import sys

    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def test_nesting_past_the_cap_names_the_limit_in_the_deny_reason(hermetic_hook_project):
    payload = {"tool_name": "Bash", "tool_input": {"command": _nest("echo hi", 9)}, "cwd": str(hermetic_hook_project)}
    reason = hook_output(_run_hook(payload))["permissionDecisionReason"]
    assert "more than 8 levels" in reason
    # Control: an ordinary deny keeps the vault wording.
    payload["tool_input"]["command"] = "cat private_vault/a.json"
    ordinary = hook_output(_run_hook(payload))["permissionDecisionReason"]
    assert "more than 8 levels" not in ordinary
    assert "vault path" in ordinary


# ---------------------------------------------------------------------------
# Final lean review: comments, options after -c, a dedicated nesting type.
# ---------------------------------------------------------------------------

COMMENT_DENY = [
    "# c\ncat private_vault/a",
    "echo hi # note\ncat private_vault/a",
    "# inspect records\ncat private_vault/a.json",
    "ls  # list\nls private_vault",
    "echo a#b; cat private_vault/a",
    "echo a#b && cat private_vault/a",
    # A # inside quotes, or one that does not start a word, is no comment.
    "echo '# not a comment'; cat private_vault/a",
    'echo "x # y"; cat private_vault/a',
    "echo ${#x}; cat private_vault/a",
    "cat private_vault/a # trailing comment",
]


@pytest.mark.parametrize("command", COMMENT_DENY, ids=[c.replace("\n", "|")[:50] for c in COMMENT_DENY])
def test_a_comment_hides_only_the_rest_of_its_line(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", COMMENT_DENY, ids=[c.replace("\n", "|")[:50] for c in COMMENT_DENY])
def test_the_same_commands_over_src_are_allowed(hermetic_hook_project, command):
    """Control: the deny comes from the vault path, not from the comment or
    quote forms."""
    allowed = command.replace("private_vault", "src")
    assert guard._matches_dump_command(allowed, str(hermetic_hook_project)) is None


def test_comment_text_is_not_a_command(hermetic_hook_project):
    """The comment itself is dropped, as the shell drops it: a vault path in
    it names nothing. Control: the same words as a command are denied."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("cat src/a # private_vault/x", cwd) is None
    assert guard._matches_dump_command("cat src/a ; cat private_vault/x", cwd) is not None
    assert guard._matches_dump_command("cat src/a\n# cat private_vault/x", cwd) is None
    assert guard._matches_dump_command("cat src/a\ncat private_vault/x", cwd) is not None


@pytest.mark.parametrize(
    "command",
    ["cat a#b private_vault/x", "cat '# x' private_vault/x", "cat $# private_vault/x", r"cat \# private_vault/x"],
)
def test_a_hash_inside_a_word_quoted_or_escaped_is_not_a_comment(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


def test_a_hash_after_a_separator_starts_a_comment(hermetic_hook_project):
    """Control for the test above: a # that starts a word after `;`."""
    assert guard._matches_dump_command("cat src/a;# cat private_vault/x", str(hermetic_hook_project)) is None


BASH_C_OPTIONS = [
    "bash -c -- 'cat private_vault/a'",
    "bash -c -x 'cat private_vault/a'",
    "sh -c -- 'cat private_vault/a'",
    "bash -c -o pipefail 'cat private_vault/a'",
    "bash -xc -- 'cat private_vault/a'",
    "bash -c 'cat private_vault/a'",  # control: no option, always walked
]


@pytest.mark.parametrize("command", BASH_C_OPTIONS)
def test_options_after_dash_c_do_not_hide_the_command_string(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", BASH_C_OPTIONS)
def test_the_same_dash_c_forms_over_src_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command.replace("private_vault", "src"), str(hermetic_hook_project)) is None


@pytest.mark.parametrize("flag", ["/c", "/k", "/r"])
def test_every_cmd_switch_is_walked(hermetic_hook_project, flag):
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command(f"cmd {flag} type private_vault\\a.json", cwd) is not None
    assert guard._matches_dump_command(f"cmd {flag} type src\\a.json", cwd) is None


def test_a_command_word_reading_nested_command_is_an_ordinary_match(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    hit = guard._matches_dump_command('"nested command" private_vault/x', cwd)
    assert hit and not isinstance(hit, guard._NestedTooDeep)
    # Control: real over-nesting is the dedicated type.
    assert isinstance(guard._matches_dump_command(_nest("echo hi", 9), cwd), guard._NestedTooDeep)
    payload = {"tool_name": "Bash", "tool_input": {"command": '"nested command" private_vault/x'}, "cwd": cwd}
    assert "more than 8 levels" not in hook_output(_run_hook(payload))["permissionDecisionReason"]


# --- parity with the ember-2-installer guards: the shell tokenizer ----------
# Each pair is a command the installer's parser denies, and a near-identical
# benign command (the control).
TOKENIZER_PARITY = [
    # Bash brace expansion runs before the rules.
    ("cat private_{vault,x}/f", "cat private_{docs,x}/f"),
    ("cat {src/a,private_vault/x}", "cat {src/a,src/b}"),
    ("cat private_vaul{a..z}/x", "cat private_doc{a..z}/x"),
    # A Bash backslash before any character is an escape.
    (r"cat private_vau\lt/x", r"cat READ\ME.md"),
    # An unterminated quote runs to the end; the words before it are read.
    ("cat private_vault/x '", "cat README.md '"),
    ('cat private_vault/x "', 'cat README.md "'),
    # A top-level cat heredoc prints its body, which is scanned.
    ("cat <<'EOF' > run.sh\ncat private_vault/x\nEOF\n", "cat <<'EOF' > run.sh\ncat README.md\nEOF\n"),
]


@pytest.mark.parametrize("command", [deny for deny, _ in TOKENIZER_PARITY])
def test_tokenizer_parity_denies(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is not None


@pytest.mark.parametrize("command", [allow for _, allow in TOKENIZER_PARITY])
def test_tokenizer_parity_controls_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


def test_tokenizer_parity_through_the_hook_process(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    denied = hook_output(_run_hook({"tool_name": "Bash", "tool_input": {"command": "cat private_{vault,x}/f"}, "cwd": cwd}))
    assert denied["permissionDecision"] == "deny"
    allowed = _run_hook({"tool_name": "Bash", "tool_input": {"command": "cat private_{docs,x}/f"}, "cwd": cwd})
    assert allowed.stdout.strip() == ""


def test_a_brace_expansion_past_the_caps_is_denied(hermetic_hook_project):
    """A reader whose words cannot all be expanded cannot be checked. Control:
    a print command that ends its pipeline may overflow (its words reach no
    reader), and a command under the caps is checked as usual."""
    cwd = str(hermetic_hook_project)
    big = "{a,b}" * 9  # 512 words from one word
    hit = guard._matches_dump_command(f"cat x{big}", cwd)
    assert isinstance(hit, guard._BraceTooBig)
    assert "brace expansion past the limit" in guard.reason(hit)
    assert guard._matches_dump_command(f"echo x{big}", cwd) is None
    assert guard._matches_dump_command(f"echo x{big} | xargs cat", cwd) is not None
    assert guard._matches_dump_command("cat x{a,b}{a,b}", cwd) is None


def test_any_stage_but_a_trailing_print_past_the_brace_caps_is_denied(hermetic_hook_project):
    """A stage past the brace caps is denied whatever it runs, not only a
    reader: its words cannot be checked. Control: a print or test command
    that ends its pipeline keeps them, since they reach no reader."""
    cwd = str(hermetic_hook_project)
    big = "{a,b}" * 9
    for command in (f"python x{big}", f"touch x{big}", f"git add x{big}"):
        assert isinstance(guard._matches_dump_command(command, cwd), guard._BraceTooBig), command
    assert guard._matches_dump_command(f"echo x{big}", cwd) is None
    assert guard._matches_dump_command(f"test -e x{big}", cwd) is None


def test_a_wrapper_before_git_keeps_its_message_prose(hermetic_hook_project):
    """command, exec and builtin are wrappers for the heredoc prose rule too
    (one table, hook_utils.WRAPPERS), so a git message behind one is text.
    Control: the same heredoc fed to git as words is scanned."""
    cwd = str(hermetic_hook_project)
    body = "see private_vault/a.json for details"
    for wrapper in ("command", "exec", "sudo -u root", "time -p"):
        message = f"{wrapper} git commit -m \"$(cat <<'EOF'\n{body}\nEOF\n)\""
        assert guard._matches_dump_command(message, cwd) is None, wrapper
    assert guard._matches_dump_command(f"command git log $(cat <<'EOF'\n{body}\nEOF\n)", cwd)


def test_a_brace_overflow_is_denied_through_the_hook_process(hermetic_hook_project):
    payload = {"tool_name": "Bash", "tool_input": {"command": "cat x" + "{a,b}" * 9}, "cwd": str(hermetic_hook_project)}
    output = hook_output(_run_hook(payload))
    assert output["permissionDecision"] == "deny"
    assert "brace expansion" in output["permissionDecisionReason"]


# --- parser forms that hide a reader ------------------------------------------
# Each pair is a command that reads the vault and the same command over src/
# (the control: the deny comes from the vault path, not from the form).
REGRESSIONS = [
    # A command word that is only a substitution has no text of its own.
    ("$(echo cat) private_vault/a", "$(echo cat) src/a"),
    ("`echo cat` private_vault/a", "`echo cat` src/a"),
    ('"$(echo cat)" private_vault/a', '"$(echo cat)" src/a'),
    # ...and the same empty word inside $(( )) hid the inner reader.
    ("echo $(( $(cat private_vault/a) ))", "echo $(( $(cat src/a) ))"),
    ("echo $(( `cat private_vault/a` ))", "echo $(( `cat src/a` ))"),
    ("echo $(( 1 + $(cat private_vault/a) ))", "echo $(( 1 + $(cat src/a) ))"),
    # A comment inside a backtick body ends at the closing backtick.
    ("echo `echo a #x`; cat private_vault/a", "echo `echo a #x`; cat src/a"),
    # ${...} is read to its own brace, with its substitutions and operand.
    ("echo ${X:-$(cat private_vault/a)}", "echo ${X:-$(cat src/a)}"),
    ('echo "${X:-$(cat private_vault/a)}"', 'echo "${X:-$(cat src/a)}"'),
    ('bash -c "${X:-cat private_vault/a}"', 'bash -c "${X:-cat src/a}"'),
]

OLDER_BYPASSES = [
    ("cat ${X:-private_vault/a}", "cat ${X:-src/a}"),
    ("cat ${X:+private_vault/a}", "cat ${X:+src/a}"),
    # A shell runs its here-string.
    ("bash <<< 'cat private_vault/a'", "bash <<< 'cat src/a'"),
    ("sh <<<'cat private_vault/a'", "sh <<<'cat src/a'"),
    # $'...' and $"..." are quotes; $'...' decodes its escapes.
    ("cat $'private_vault/a'", "cat $'src/a'"),
    ('cat $"private_vault/a"', 'cat $"src/a"'),
    ("cat $'private_vaul\\x74/a'", "cat $'sr\\x63/a'"),
    ("cat $'private_vaul\\164/a'", "cat $'sr\\143/a'"),
    # The ) of a case pattern does not close $(...).
    ("echo $(case x in x) cat private_vault/a;; esac)", "echo $(case x in x) cat src/a;; esac)"),
    ("echo $(case x in (x) cat private_vault/a;; esac)", "echo $(case x in (x) cat src/a;; esac)"),
    # An escaped backtick inside a backtick body nests a substitution.
    ("echo `echo \\`cat private_vault/a\\``", "echo `echo \\`cat src/a\\``"),
]


@pytest.mark.parametrize("command", [deny for deny, _ in REGRESSIONS])
def test_review_regressions_are_denied_again(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project))


@pytest.mark.parametrize("command", [allow for _, allow in REGRESSIONS])
def test_review_regression_controls_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


@pytest.mark.parametrize("command", [deny for deny, _ in OLDER_BYPASSES])
def test_review_older_bypasses_are_denied(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project))


@pytest.mark.parametrize("command", [allow for _, allow in OLDER_BYPASSES])
def test_review_older_bypass_controls_are_allowed(hermetic_hook_project, command):
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) is None


def test_review_regressions_through_the_hook_process(hermetic_hook_project):
    cwd = str(hermetic_hook_project)
    for deny, allow in REGRESSIONS:
        output = hook_output(_run_hook({"tool_name": "Bash", "tool_input": {"command": deny}, "cwd": cwd}))
        assert output and output["permissionDecision"] == "deny", deny
        assert _run_hook({"tool_name": "Bash", "tool_input": {"command": allow}, "cwd": cwd}).stdout.strip() == ""


def test_a_match_is_never_an_empty_string(hermetic_hook_project):
    """The deny was lost because the match was '' (falsy). Every form whose
    command word has no text reports a non-empty match."""
    cwd = str(hermetic_hook_project)
    for command in ("$(echo cat) private_vault/a", '"" private_vault/a', "'' private_vault/a", "$X private_vault/a"):
        hit = guard._matches_dump_command(command, cwd)
        assert isinstance(hit, str) and hit, command
    assert guard._matches_dump_command("$(echo cat) private_vault/a", cwd) == guard._COMPUTED
    assert "computed at run time" in guard.reason(guard._COMPUTED)


@pytest.fixture
def sub_vault(hermetic_hook_project):
    """A configured vault inside the project at sub/vault (PRIVATE_VAULT_PATH
    relative), with a file and a sibling src/ under sub/."""
    project = hermetic_hook_project
    (project / ".claude").mkdir()
    (project / "sub" / "vault").mkdir(parents=True)
    (project / "sub" / "vault" / "f").write_text("{}", encoding="utf-8")
    (project / "sub" / "src").mkdir()
    (project / ".env").write_text("PRIVATE_VAULT_PATH=sub/vault\n", encoding="utf-8")
    return project


# (deny, allow) by location: no word holds the text "vault" except through
# a path the configured vault resolves, so only the location rule decides.
LOCATION_CASES = [
    # Each reading of a command with a backslash keeps its own cd: the Bash
    # reading's cd was applied a second time to the other reading's paths.
    (r"cd sub; cat vault\f", r"cd sub; cat src\f"),
    (r"cd sub; cat vault/f; echo a\b", r"cd sub; cat src/f; echo a\b"),
    ("bash <<'EOF'\ncd sub\ncat vault\\f\nEOF\n", "bash <<'EOF'\ncd sub\ncat src\\f\nEOF\n"),
    # A computed command word may be any reader, so its operands are paths.
    ("$(echo cat) sub/vault/f", "$(echo cat) sub/src/f"),
    ("$X sub/vault/f", "$X sub/src/f"),
    ("$(echo sudo) $(echo cat) sub/vault/f", "$(echo sudo) $(echo cat) sub/src/f"),
    ("bash <<< 'cat sub/vault/f'", "bash <<< 'cat sub/src/f'"),
    ("cat ${X:-sub/vault/f}", "cat ${X:-sub/src/f}"),
]


@pytest.mark.parametrize("command", [deny for deny, _ in LOCATION_CASES])
def test_review_location_cases_are_denied(sub_vault, command):
    assert guard._matches_dump_command(command, str(sub_vault))


@pytest.mark.parametrize("command", [allow for _, allow in LOCATION_CASES])
def test_review_location_controls_are_allowed(sub_vault, command):
    assert guard._matches_dump_command(command, str(sub_vault)) is None


def test_the_cd_controls_still_deny_in_one_reading(sub_vault):
    """Controls for the per-reading cd: the vault path spelled in one
    reading only, and the plain cd, are denied as before."""
    cwd = str(sub_vault)
    for command in (r"cat sub\vault\f", "cd sub; cat vault/f", "cd sub && cat vault/f"):
        assert guard._matches_dump_command(command, cwd), command


def test_a_computed_directory_keeps_the_utility_name(sub_vault):
    """Only a computed last component makes the command unknown: `$D/ls -R`
    is still a recursive listing of an ancestor of the vault. Control: the
    same listing of a directory beside it."""
    cwd = str(sub_vault)
    for command in ("$D/ls -R sub", "$(dirname x)/ls -R sub", "${D:-/bin}/ls -R sub"):
        assert guard._matches_dump_command(command, cwd) == "ls", command
    assert guard._matches_dump_command("$D/ls -R sub/src", cwd) is None


def test_a_nested_shell_cd_target_is_a_base_of_the_whole_command(sub_vault):
    """Paths are checked against every directory the command may run in, so
    a nested shell's cd target counts for the outer read too. This is
    accepted over-denial: Bash reads <project>/vault/f here. Control: a
    nested cd beside the vault leaves the same read allowed, and the cd
    inside the nested line is denied as before."""
    cwd = str(sub_vault)
    assert guard._matches_dump_command("bash -c 'cd sub'; cat vault/f", cwd)
    assert guard._matches_dump_command("bash -c 'cd sub/src'; cat vault/f", cwd) is None
    assert guard._matches_dump_command("bash -c 'cd sub; cat vault/f'", cwd)


def test_a_herestring_is_text_for_a_command_that_is_not_a_shell(hermetic_hook_project):
    """Only a shell runs its here-string. Control: the same word fed to bash."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("python - <<< 'cat x private_vault'", cwd) is None
    assert guard._matches_dump_command("bash <<< 'cat x private_vault'", cwd)


def test_a_parameter_operand_is_printed_text_for_echo(hermetic_hook_project):
    """echo only prints the default; its substitution still runs. Control:
    a reader given the same default."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("echo ${X:-private_vault/a}", cwd) is None
    assert guard._matches_dump_command("echo ${X:-$(cat private_vault/a)}", cwd)
    assert guard._matches_dump_command("cat ${X:-private_vault/a}", cwd)


def test_case_outside_a_substitution_keeps_its_commands(hermetic_hook_project):
    """A case at the top level and in a $(...) both expose the command after
    a pattern; esac closes it, so a later ) closes the substitution again."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command("case x in x) cat private_vault/a;; esac", cwd)
    assert guard._matches_dump_command("echo $(case x in x) echo a;; esac) $(cat private_vault/a)", cwd)
    assert guard._matches_dump_command("echo $(case x in x) echo a;; esac) $(cat src/a)", cwd) is None


# --- base directories: every directory the command may run in ---------------
# Each pair is a vault read (by location: the configured vault sub/vault)
# and the same command over sub/src, the control. Every one of these reads
# the vault in Bash.
BASE_CASES = [
    # An `esac` read up to a ) ends its case, so the ) closes $(...).
    ('echo "$(case x in x) echo a;; esac)"; cat sub/vault/f', 'echo "$(case x in x) echo a;; esac)"; cat sub/src/f'),
    ('x="$(case x in x) echo a;; esac)" ; cat sub/vault/f', 'x="$(case x in x) echo a;; esac)" ; cat sub/src/f'),
    # A nested read is checked against every base, not the last one.
    ("cd sub/vault; bash <<'X'\ncat f\nX\ncd ..", "cd sub/src; bash <<'X'\ncat f\nX\ncd .."),
    ("cd sub; bash <<EOF\ncat vault/f\nEOF\ncd ..", "cd sub; bash <<EOF\ncat src/f\nEOF\ncd .."),
    ("cd sub; echo $(cat vault/f); cd ..", "cd sub; echo $(cat src/f); cd .."),
    ("cd sub; bash -c 'cat vault/f'; cd ..", "cd sub; bash -c 'cat src/f'; cd .."),
    ("cd sub; eval 'cat vault/f'; cd ..", "cd sub; eval 'cat src/f'; cd .."),
    # A cd inside a substitution removes no base.
    ("cd sub/vault; x=$(cd ..); cat f", "cd sub/src; x=$(cd ..); cat f"),
    ("cd sub/vault; d=`cd ..`; cat f", "cd sub/src; d=`cd ..`; cat f"),
    ("cd sub/vault; `cd ..`; cat f", "cd sub/src; `cd ..`; cat f"),
    ("cd sub/vault; $(cd ..); cat f", "cd sub/src; $(cd ..); cat f"),
    # A redirection target is not where cd goes.
    ("cd sub/vault 2>/dev/null; cat f", "cd sub/src 2>/dev/null; cat f"),
    ("cd sub/vault > out.txt; cat f", "cd sub/src > out.txt; cat f"),
    # A cd in a subshell or a background job removes no base.
    ("cd sub/vault; (cd ..); cat f", "cd sub/src; (cd ..); cat f"),
    ("cd sub/vault; cd .. & cat f", "cd sub/src; cd .. & cat f"),
    ("cd sub/vault && (cd .. ) && cat f", "cd sub/src && (cd .. ) && cat f"),
    # popd returns to a directory this command already reached.
    ("cd sub/vault; pushd ..; popd; cat f", "cd sub/src; pushd ..; popd; cat f"),
    # A ${...} default holding a / is still a computed command word.
    ("${X:-/bin/cat} sub/vault/f", "${X:-/bin/cat} sub/src/f"),
    ('"${X:-/bin/cat}" sub/vault/f', '"${X:-/bin/cat}" sub/src/f'),
    ("${X:-/bin/ls} sub/vault", "${X:-/bin/ls} sub/src"),
    # Every combination of cd targets: a skipped cd, several, a function
    # called after a later cd.
    ("cd sub; (cd ..); cd vault; cat f", "cd sub; (cd ..); cd src; cat f"),
    ("cd sub/src; (cd /); cd ..; (cd /); cd vault; cat f", "cd sub/src; (cd /); cd ..; (cd /); cd src; cat f"),
    ("g() { cd vault; }; cd sub; g; cat f", "g() { cd src; }; cd sub; g; cat f"),
    # ~+ is the working directory: resolved against every base, like ./.
    ("cat ~+/sub/vault/f", "cat ~+/sub/src/f"),
    ("cat ~+0/sub/vault/f", "cat ~+0/sub/src/f"),
    ("cat ~0/sub/vault/f", "cat ~0/sub/src/f"),
    ("cd ~+/sub/vault; cat f", "cd ~+/sub/src; cat f"),
    ("cd ~+/sub; cat vault/f", "cd ~+/sub; cat src/f"),
    # A wrapper's value flag is skipped with its value; one that runs the
    # command in a directory adds that directory as a base.
    ("sudo -D /tmp cat sub/vault/f", "sudo -D /tmp cat sub/src/f"),
    ("time -f %e cat sub/vault/f", "time -f %e cat sub/src/f"),
    ("time -o /tmp/x cat sub/vault/f", "time -o /tmp/x cat sub/src/f"),
    ("/usr/bin/time -f %e cat sub/vault/f", "/usr/bin/time -f %e cat sub/src/f"),
    ("exec -a name cat sub/vault/f", "exec -a name cat sub/src/f"),
    ("sudo -D sub/vault cat f", "sudo -D sub/src cat f"),
    ("sudo --chdir=sub/vault cat f", "sudo --chdir=sub/src cat f"),
    ("sudo -Dsub/vault cat f", "sudo -Dsub/src cat f"),
    ("env -C sub/vault cat f", "env -C sub/src cat f"),
    ("env --chdir sub/vault ls", "env --chdir sub/src ls"),
    # Ten absolute cd targets are ten bases, each a start of its own.
    (
        "cd /x0; cd /x1; cd /x2; cd /x3; cd /x4; cd /x5; cd /x6; cd /x7; cd /x8; cd /x9; cd sub; cat vault/f",
        "cd /x0; cd /x1; cd /x2; cd /x3; cd /x4; cd /x5; cd /x6; cd /x7; cd /x8; cd /x9; cd sub; cat src/f",
    ),
    # The words xargs gives a shell are operands of that shell's readers.
    ("echo sub/vault/f | xargs -I{} sh -c 'cat {}'", "echo sub/src/f | xargs -I{} sh -c 'cat {}'"),
    ("echo sub/vault/f | xargs sh -c 'cat \"$1\"' _", "echo sub/src/f | xargs sh -c 'cat \"$1\"' _"),
    ("echo sub/vault/f | xargs --replace=@ sh -c 'cat @'", "echo sub/src/f | xargs --replace=@ sh -c 'cat @'"),
]


@pytest.mark.parametrize("command", [deny for deny, _ in BASE_CASES])
def test_a_read_is_checked_against_every_base(sub_vault, command):
    assert guard._matches_dump_command(command, str(sub_vault))


@pytest.mark.parametrize("command", [allow for _, allow in BASE_CASES])
def test_the_same_read_beside_the_vault_is_allowed(sub_vault, command):
    assert guard._matches_dump_command(command, str(sub_vault)) is None


def test_an_esac_ends_its_case_before_the_closing_paren(hermetic_hook_project):
    """The same rule by name, and with no false nesting deny: nine closed
    cases in a row nest nothing. Control: the same nine with a read after
    them are denied."""
    cwd = str(hermetic_hook_project)
    assert guard._matches_dump_command('echo "$(case x in x) :;; esac) b"; cat private_vault/f', cwd)
    assert guard._matches_dump_command('echo "$(case x in x) :;; esac) b"; cat src/f', cwd) is None
    nine = "$(case x in x) :;; esac)" * 9
    assert guard._matches_dump_command(f"echo {nine}", cwd) is None
    assert guard._matches_dump_command(f"echo {nine}; cat private_vault/a", cwd)


# A cd target known only at run time leaves the working directory unknown:
# every read or listing with a relative path in the command is denied.
UNKNOWN_CWD = [
    "cd $X && cat f",
    'cd "$X" && cat sub/src/f',
    "cd $(git rev-parse --show-toplevel) && ls src",
    "cd `pwd` && cat f",
    "cd ${D:-sub} && cat f",
    "cd sub/src $(true); cat f",
    "cd - && cat f",
    "cd sub/src; cd ..; cd -; cat f",
    "popd && cat f",
    "pushd && cat f",
    "pushd +1 && cat f",
    "cd $X && grep -r KEY sub/src",
    "cd $X && rg KEY",
    "cd $X && ls",
    "cat f; cd $X",
    "bash -c 'cd $X'; cat f",
    # ~- is the previous directory and ~N a directory stack entry.
    "cd ~-; cat vault/f",
    "cd ~-; ls",
    "cat ~-/vault/f",
    "cd ~1; cat f",
    "cat ~+1/f",
    "cd $X; cat ~+/f",
    # xargs fills in its replace string; a wrapper's directory can be unknown.
    "echo x | xargs -I{} sh -c 'cd {}; cat f'",
    "echo sub | xargs -I{} sh -c 'cd {}/vault && cat f'",
    "echo x | xargs -I% bash -c 'cd %; ls'",
    'sudo -D "$X" cat f',
    # A relative path operand, input redirection or pattern file is a read.
    "cd $X && tail -n 20 a",
    "cd $X && find src -name foo",
    "cd $X && cat < a",
    "cd $X && Get-Content -Tail 5 a",
    "cd $X && sls foo a",
]


@pytest.mark.parametrize("command", UNKNOWN_CWD)
def test_an_unknown_cd_target_denies_a_relative_read(sub_vault, command):
    hit = guard._matches_dump_command(command, str(sub_vault))
    assert isinstance(hit, guard._UnknownDir), command
    assert "cannot resolve the working directory" in guard.reason(hit)


def test_an_unknown_cd_target_leaves_absolute_paths_checked(sub_vault):
    """Control for UNKNOWN_CWD: an absolute path does not depend on the
    working directory, so it is checked as usual, allowed beside the vault
    and denied inside it. A command with no read, and a popd this command
    pushed for, leave nothing unknown."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    for command in (
        f"cd $X && cat {root}/sub/src/f",
        f"cd $X && grep -r KEY {root}/sub/src",
        f"cd $X && ls {root}/sub/src",
        f"cd sub/src $(true); cat {root}/sub/src/f",
        f"bash -c 'cd $X'; cat {root}/sub/src/f",
        "cd $X; echo hi",
        "cd $(git rev-parse --show-toplevel) && git status",
        "pushd sub/src && cat f && popd",
        f"cd ~-; cat {root}/sub/src/f",
        f"echo x | xargs -I{{}} sh -c 'cat {root}/sub/src/f'",
        f'sudo -D "$X" cat {root}/sub/src/f',
        "cat ~/notes.txt",
    ):
        assert guard._matches_dump_command(command, cwd) is None, command
    assert guard._matches_dump_command(f"cd $X && cat {root}/sub/vault/f", cwd) == "cat"


def test_an_unknown_cd_target_counts_only_real_path_operands(sub_vault):
    """After an unknown cd, a flag value, a number, a search pattern or an
    output redirection is not a path the command reads, so an all-absolute
    command is checked as usual. Control: the same commands with one
    relative operand, pattern file or input redirection are denied."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    for command in (
        f"cd $X && tail -n 20 {root}/sub/src/f",
        f"cd $X && head -c 100 {root}/sub/src/f",
        f"cd $X && xxd -l 64 {root}/sub/src/f",
        f"cd $X && od -N 16 {root}/sub/src/f",
        f"cd $X && find {root}/sub/src -name foo",
        f"cd $X && grep -rn foo --include=*.py {root}/sub/src",
        f"cd $X && rg -n foo -g '*.py' {root}/sub/src",
        f"cd $X && cat {root}/sub/src/f > out.txt",
        f"cd $X && ls {root}/sub/src > out.txt",
        f"cd $X && cat < {root}/sub/src/f",
        f"cd $X && grep -f {root}/sub/src/pats {root}/sub/src/f",
        f"cd $X && Get-Content -Tail 5 {root}/sub/src/f",
        f"cd $X && sls -Pattern foo -Path {root}/sub/src/f",
    ):
        assert guard._matches_dump_command(command, cwd) is None, command
    for command in (
        f"cd $X && tail -n 20 {root}/sub/src/f g",
        f"cd $X && find {root}/sub/src g -name foo",
        f"cd $X && grep -f pats.txt {root}/sub/src/f",
        f"cd $X && grep -fpats.txt {root}/sub/src/f",
        f"cd $X && cat < g",
        f"cd $X && Get-Content -Path g",
    ):
        assert isinstance(guard._matches_dump_command(command, cwd), guard._UnknownDir), command


def test_a_plain_vault_read_is_reported_first(sub_vault):
    """A vault read found from the cwd or from another base is reported as
    such, before the unknown-cwd and the base-cap reasons. Control: with
    the read beside the vault, the command still gets those reasons."""
    cwd = str(sub_vault)
    assert guard._matches_dump_command("cat sub/vault/f; cd a; cd b; cd c; cd d; cd e", cwd) == "cat"
    assert guard._matches_dump_command("cd $X; cat sub/vault/f", cwd) == "cat"
    # src does not exist, so grep searches the cwd, an ancestor of the vault.
    assert guard._matches_dump_command("cd $X && grep -r KEY src", cwd) == "grep"
    assert guard._matches_dump_command("cd $X && grep -r KEY", cwd) == "grep"
    assert guard._matches_dump_command("cd $X; cd sub; cat vault/f", cwd) == "cat"
    assert isinstance(guard._matches_dump_command("cat sub/src/f; cd a; cd b; cd c; cd d; cd e", cwd), guard._DirsTooMany)
    assert isinstance(guard._matches_dump_command("cd $X; cat sub/src/f", cwd), guard._UnknownDir)


def test_past_the_base_caps_the_command_is_denied(sub_vault):
    """Every combination of cd targets is resolved within the caps; past
    them the command is denied, never allowed. Five chained relative cds
    reach more than MAX_BASES directories. Control: four are resolved, so
    a read beside the vault is allowed and a read the fourth cd leads into
    the vault is denied by location; the same five need no base for an
    absolute read or for a command with no read."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    hit = guard._matches_dump_command("cd a; cd b; cd c; cd d; cd e; cat f", cwd)
    assert isinstance(hit, guard._DirsTooMany)
    assert f"over {guard.MAX_BASES} directories" in guard.reason(hit)
    assert guard._matches_dump_command("cd a; cd b; cd c; cd d; cat f", cwd) is None
    assert guard._matches_dump_command("cd a; cd b; cd c; cd ../../../sub; cat vault/f", cwd) == "cat"
    assert guard._matches_dump_command(f"cd a; cd b; cd c; cd d; cd e; cat {root}/sub/src/f", cwd) is None
    assert guard._matches_dump_command("cd a; cd b; cd c; cd d; cd e; echo hi", cwd) is None


def test_past_the_check_cost_the_command_is_denied(sub_vault, monkeypatch):
    """Each path check against a base other than the cwd costs one unit plus
    one per component of a path not resolved before; past MAX_BASE_COST
    (lowered here to five checks) the command is denied. Control: the same
    paths with no cd are checked against the cwd alone, and three checks
    are under the budget."""
    cwd = str(sub_vault)
    per_check = 1 + len(PurePath(cwd, "sub", "src", "p0").parts)
    monkeypatch.setattr(guard, "MAX_BASE_COST", 5 * per_check)
    paths = " ".join(f"p{k}" for k in range(9))
    assert isinstance(guard._matches_dump_command(f"cd sub/src; cat {paths}", cwd), guard._DirsTooMany)
    assert guard._matches_dump_command(f"cat {paths}", cwd) is None
    assert guard._matches_dump_command("cd sub/src; cat p0 p1 p2", cwd) is None


def test_a_deep_base_costs_more_than_a_shallow_one(sub_vault):
    """realpath walks every component, so a check against a 255-deep base
    costs about 255 times one against the cwd's child, and the budget stops
    such a chain: it is denied in under max(3.0 s, 30 x the slower of the
    20-deep control runs before and after it), so load on the machine slows
    the bound too (10 to 15 times that control here, about 90 with no
    budget). Control: the 20-deep chain with the same reads is checked and
    allowed."""
    cwd = str(sub_vault)
    shallow, deep = "cd a;" * 20 + " cat x y z w", "cd a;" * 255 + " cat x y z w"

    def timed(command):
        start = time.perf_counter()
        hit = guard._matches_dump_command(command, cwd)
        return hit, time.perf_counter() - start

    before_hit, before = timed(shallow)
    hit, elapsed = timed(deep)
    after_hit, after = timed(shallow)
    assert isinstance(hit, guard._DirsTooMany)
    assert before_hit is None and after_hit is None
    bound = max(3.0, 30 * max(before, after))
    assert elapsed < bound, f"took {elapsed:.2f} s, bound {bound:.2f} s"


def test_the_cost_budget_is_what_stops_a_deep_chain(sub_vault, monkeypatch):
    """The base-cap deny reason names all three caps, so a verdict cannot
    show which one fired. The 255-deep chain is under the directory and move
    caps: with both lifted it is still denied, by the cost budget. Control:
    with the caps lifted, the 20-deep chain with the same reads is allowed."""
    cwd = str(sub_vault)
    monkeypatch.setattr(guard, "MAX_BASES", 10**9)
    monkeypatch.setattr(guard, "MAX_BASE_STEPS", 10**9)
    assert isinstance(guard._matches_dump_command("cd a;" * 255 + " cat x y z w", cwd), guard._DirsTooMany)
    assert guard._matches_dump_command("cd a;" * 20 + " cat x y z w", cwd) is None


def test_base_directory_denies_through_the_hook_process(sub_vault):
    """Each new deny reason reaches the harness. Control: the same command
    beside the vault prints nothing."""
    cwd = str(sub_vault)

    def decide(command):
        return hook_output(_run_hook({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}))

    assert decide("cd sub/vault; x=$(cd ..); cat f")["permissionDecision"] == "deny"
    assert "cannot resolve the working directory" in decide("cd $X && cat f")["permissionDecisionReason"]
    assert "changes directory in more ways" in decide("cd a; cd b; cd c; cd d; cd e; cat f")["permissionDecisionReason"]
    assert decide("cd sub/src; x=$(cd ..); cat f") is None


# A search root comes from the stage's own words: a ${...} default and the
# words a substitution prints are never the pattern or a missing root, and a
# redirection target or its file descriptor (2>) is not a root or a
# listing's operand. (allowed, denied) with the in-repo vault: the project
# root, also the cwd, is its ancestor.
OWN_ROOTS = [
    ('grep -rn "${PAT:-TODO}" src', 'grep -rn "${PAT:-TODO}"'),
    ("grep -r ${X:-a} src", "grep -r ${X:-a}"),
    ('grep -rn "$(echo x)" src', 'grep -rn "$(echo x)" .'),
    ("grep -rn foo src 2>/dev/null", "grep -rn foo . 2>/dev/null"),
    ("grep -rn foo src > out.txt", "grep -rn foo > out.txt"),
    ("grep -rn foo src 2>&1 | head", "grep -rn foo 2>&1 | head"),
    ("cd src && ls 2>/dev/null", "cd private_vault && ls 2>/dev/null"),
    ("cd src && ls > out.txt", "cd private_vault && ls > out.txt"),
]


@pytest.mark.parametrize("allowed, denied", OWN_ROOTS)
def test_a_search_root_comes_from_the_stages_own_words(in_repo_vault_project, allowed, denied):
    cwd = str(in_repo_vault_project)
    assert guard._matches_dump_command(allowed, cwd) is None
    assert guard._matches_dump_command(denied, cwd)


def test_a_printed_root_is_still_a_root(in_repo_vault_project):
    """`$(echo ..)` from src/ walks the project root, an ancestor of the
    vault. Control: `$(echo .)` walks src/ only."""
    cwd = str(in_repo_vault_project / "src")
    for command in ("grep -r KEY $(echo ..)", "find $(echo ..) -name x"):
        assert guard._matches_dump_command(command, cwd), command
    for command in ("grep -r KEY $(echo .)", "find $(echo .) -name x"):
        assert guard._matches_dump_command(command, cwd) is None, command


def test_digits_before_a_redirection_are_its_file_descriptor():
    """`2>/dev/null` gives the stage no word `2`. Control: with a space
    before the `>`, Bash passes 2 as an argument."""

    def words(command):
        return [t.text for t in guard.parse_shell(command).tokens if hasattr(t, "parts")]

    assert words("grep -rn foo src 2>/dev/null") == ["grep", "-rn", "foo", "src", "/dev/null"]
    assert words("cat f 1>&2") == ["cat", "f", "2"]
    assert words("echo 2 >x") == ["echo", "2", "x"]


# A shell given a script file reads its here-string as the script's input.
# (allowed, denied): the same here-string read as commands.
HERESTRING_SCRIPT = [
    ('bash install.sh <<< "cat sub/vault/f"', 'bash <<< "cat sub/vault/f"'),
    ('bash -x install.sh <<< "cat sub/vault/f"', 'bash -x <<< "cat sub/vault/f"'),
    ('bash -o pipefail install.sh <<< "cat sub/vault/f"', 'bash -s <<< "cat sub/vault/f"'),
    ('bash -- install.sh <<< "cat sub/vault/f"', "bash -c 'bash' <<< \"cat sub/vault/f\""),
    ('sh install.sh <<< "cat sub/vault/f"', 'bash $(echo) <<< "cat sub/vault/f"'),
]


@pytest.mark.parametrize("allowed, denied", HERESTRING_SCRIPT)
def test_a_herestring_is_input_for_a_script_file(sub_vault, allowed, denied):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(allowed, cwd) is None
    assert guard._matches_dump_command(denied, cwd)


# --- a walk that starts in a vault -------------------------------------------
# A recursive search with no root walks its working directory, so from inside
# the vault (sub/vault) it reads the vault, .gitignore or not. grep reads a
# cluster as getopt does: an r or R before its first value letter recurses
# (-rnC3, whose -C takes the 3), digits included (-NUM is an option of its
# own: -2r). No word of these is a relative path, which would resolve into
# the vault on its own; find's
# file is an absolute path beside the vault ({root}: the project). Control: the
# same search from sub/src, beside it.
ROOTLESS_SEARCH = [
    "grep -r foo",
    "grep -rn foo",
    "rg foo",
    "rg -u foo",
    "ack foo",
    "find -newer {root}/sub/src/f",
    "grep -drecurse foo",
    "grep -rnC3 foo",
    "grep -rm1 foo",
    "grep -rnA2 foo",
    "grep -Rn5 foo",
    "grep -2r foo",
    "grep -5r foo",
]


@pytest.mark.parametrize("command", ROOTLESS_SEARCH)
def test_a_search_with_no_root_inside_a_vault_is_denied(sub_vault, command):
    command = command.format(root=sub_vault.as_posix())
    assert guard._matches_dump_command(command, str(sub_vault / "sub" / "vault"))
    assert guard._matches_dump_command(command, str(sub_vault / "sub" / "src")) is None


# (deny, allow) from sub/src: a cd or a wrapper directory into the vault, and
# the same into src.
ROOTLESS_AFTER_CD = [
    ("cd ../vault; grep -r foo", "cd ../src; grep -r foo"),
    ("cd ../vault && rg foo", "cd ../src && rg foo"),
    ("sudo -D ../vault rg foo", "sudo -D ../src rg foo"),
    ("env -C ../vault grep -rn foo", "env -C ../src grep -rn foo"),
]


@pytest.mark.parametrize("denied, allowed", ROOTLESS_AFTER_CD)
def test_a_search_with_no_root_after_a_cd_into_a_vault_is_denied(sub_vault, denied, allowed):
    cwd = str(sub_vault / "sub" / "src")
    assert guard._matches_dump_command(denied, cwd)
    assert guard._matches_dump_command(allowed, cwd) is None


def test_a_search_with_no_root_in_a_vault_outside_the_project_is_denied(configured):
    """The configured vault outside the project, which nothing else covers.
    Control: the same searches in its sibling directory are allowed."""
    cwd = str(configured.project)
    vault = configured.vault.as_posix()
    other = (configured.outside / f"{HOOK_VAULT_NAME}_other").as_posix()
    for template in ("cd {d} && grep -rn foo", "cd {d}/memory && grep -r foo", "env -C {d} grep -r foo", "cd {d}; rg foo"):
        denied, allowed = template.format(d=vault), template.format(d=other).replace("/memory", "")
        assert guard._matches_dump_command(denied, cwd), denied
        assert guard._matches_dump_command(allowed, cwd) is None, allowed


# --- options that hid a root, a command or a read -----------------------------
# (deny, allow) from sub/src: find's leading options, grep -d recurse (or a
# -d value GNU grep reads as recurse: -d rec) and grep's recursive clusters
# (-rnC3, -2r) before an ancestor of the vault; the allowed side has them
# before the cwd, or does not recurse (-d skip, -d read; -Cr3, whose -C takes
# `r3`).
LEADING_OPTIONS = [
    ("find -L .. -name x", "find -L . -name x"),
    ("find -H .. -name x", "find -H . -name x"),
    ("find -P .. -name x", "find -P . -name x"),
    ("find -O3 .. -name x", "find -O3 . -name x"),
    ("find -D tree .. -name x", "find -D tree . -name x"),
    ("find -L -- .. -name x", "find -L -- . -name x"),
    ("grep -d recurse foo ..", "grep -d skip foo .."),
    ("grep -nd recurse foo ..", "grep -nd recurse foo ."),
    ("grep --directories recurse foo ..", "grep --directories recurse foo ."),
    ("grep -rnC3 foo ..", "grep -rnC3 foo ."),
    ("grep -2r foo ..", "grep -2r foo ."),
    ("grep -rm1 foo ..", "grep -Cr3 foo .."),
    ("grep -d rec foo ..", "grep -d read foo .."),
    ("grep -nd recu foo ..", "grep -nd skip foo .."),
    ("grep --directories=recur foo ..", "grep --directories=read foo .."),
]


@pytest.mark.parametrize("denied, allowed", LEADING_OPTIONS)
def test_leading_options_do_not_hide_a_root(sub_vault, denied, allowed):
    cwd = str(sub_vault / "sub" / "src")
    assert guard._matches_dump_command(denied, cwd)
    assert guard._matches_dump_command(allowed, cwd) is None


def test_a_recursive_grep_cluster_from_the_project_root_is_denied(in_repo_vault_project):
    """The in-repo vault is under the project root, which the search walks,
    its default `.` included. Control: the same search of src."""
    cwd = str(in_repo_vault_project)
    for command in ("grep -rnC3 foo .", "grep -rnC3 foo", "grep -2r foo ."):
        assert guard._matches_dump_command(command, cwd), command
    assert guard._matches_dump_command("grep -rnC3 foo src", cwd) is None


def test_a_listing_flag_value_is_not_its_root(in_repo_vault_project):
    """A value flag of ls or tree (tree 2.3.2's), in a cluster too, takes the
    next word, so the listing walks the cwd, the project root (an ancestor of
    the vault). Control: the same listings of src."""
    cwd = str(in_repo_vault_project)
    for command in (
        "ls -R -I x",
        "ls -RI x",
        "ls -R --sort size",
        "tree -aL 2",
        "tree -d -L 2",
        "tree --sort size",
        "tree -T title",
        "tree --timefmt %Y",
        "tree --hintro x",
        "tree --houtro x",
        "tree --gitfile x",
        "tree --infofile x",
        "tree --compress 2",
        "tree --scheme https",
        "tree --authority host",
        "tree -aT title",
    ):
        assert guard._matches_dump_command(command, cwd), command
        assert guard._matches_dump_command(f"{command} src", cwd) is None, command


def test_a_file_tree_reads_through_a_flag_is_a_read(sub_vault):
    """tree prints an --hintro or --houtro file into its HTML and reads
    --gitfile and --infofile, so their value is a path it reads, though not a
    root. Control: the same flags given a file in sub/src, and a title, which
    is no path, after a run-time cd."""
    cwd = str(sub_vault / "sub" / "src")
    for flag in ("--hintro", "--houtro", "--gitfile", "--infofile"):
        assert guard._matches_dump_command(f"tree {flag} ../vault/f", cwd), flag
        assert guard._matches_dump_command(f"tree {flag} ../src/f", cwd) is None, flag
    root = sub_vault.as_posix()
    assert guard._matches_dump_command(f"cd $X; tree -T title {root}/sub/src", cwd) is None
    assert isinstance(guard._matches_dump_command(f"cd $X; tree --hintro f {root}/sub/src", cwd), guard._UnknownDir)


# (deny, allow): wrapper options read as getopt reads them, a value letter at
# the end of a cluster taking the next word, and a directory flag inside one.
WRAPPER_CLUSTERS = [
    ("sudo -Hu root cat sub/vault/f", "sudo -Hu root cat sub/src/f"),
    ("sudo -nu root cat sub/vault/f", "sudo -nu root cat sub/src/f"),
    ("sudo -iu root cat sub/vault/f", "sudo -iu root cat sub/src/f"),
    ("env -iu X cat sub/vault/f", "env -iu X cat sub/src/f"),
    ("sudo -ED sub cat vault/f", "sudo -ED sub cat src/f"),
    ("sudo -EDsub cat vault/f", "sudo -EDsub cat src/f"),
    ("env -iC sub cat vault/f", "env -iC sub cat src/f"),
    ("time -pf %e cat sub/vault/f", "time -pf %e cat sub/src/f"),
    ("time -ao out cat sub/vault/f", "time -ao out cat sub/src/f"),
]


@pytest.mark.parametrize("denied, allowed", WRAPPER_CLUSTERS)
def test_wrapper_option_clusters_do_not_hide_the_command(sub_vault, denied, allowed):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(denied, cwd) == "cat"
    assert guard._matches_dump_command(allowed, cwd) is None


def test_wrapper_options_are_one_reading_for_both_rules(hermetic_hook_project):
    """hook_utils.wrapper_options reads the options, so the heredoc prose
    rule finds git behind a cluster too. Control: the same heredoc fed to
    git as words is scanned."""
    words = ["sudo", "-iu", "root", "env", "-iC", "d", "git", "commit"]
    assert guard_utils.command_start(words) == 6
    assert guard_utils.wrapper_options("sudo", ["sudo", "-EDdir", "cat"], 1) == (2, [("-D", "dir", 1)])
    cwd = str(hermetic_hook_project)
    body = "see private_vault/a.json for details"
    assert guard._matches_dump_command(f"sudo -iu root git commit -m \"$(cat <<'EOF'\n{body}\nEOF\n)\"", cwd) is None
    assert guard._matches_dump_command(f"sudo -iu root git log $(cat <<'EOF'\n{body}\nEOF\n)", cwd)


# (deny, allow): xargs options read as getopt reads them, its -a file, and an
# xargs with no command, which echoes what it reads.
XARGS_OPTIONS = [
    ("echo sub/vault/f | xargs --max-args 1 cat", "echo sub/src/f | xargs --max-args 1 cat"),
    ("echo sub/vault/f | xargs --max-procs 2 cat", "echo sub/src/f | xargs --max-procs 2 cat"),
    ("echo sub/vault/f | xargs --max-chars 100 cat", "echo sub/src/f | xargs --max-chars 100 cat"),
    ("echo sub/vault/f | xargs --process-slot-var X cat", "echo sub/src/f | xargs --process-slot-var X cat"),
    ("printf sub/vault/f | xargs --delimiter , cat", "printf sub/src/f | xargs --delimiter , cat"),
    ("echo sub/vault/f | xargs -0n 1 cat", "echo sub/src/f | xargs -0n 1 cat"),
    ("echo sub/vault/f | xargs -tI {} cat {}", "echo sub/src/f | xargs -tI {} cat {}"),
    ("xargs -a sub/vault/f echo", "xargs -a sub/src/f echo"),
    ("xargs --arg-file sub/vault/f echo", "xargs --arg-file sub/src/f echo"),
    ("xargs --arg-file=sub/vault/f cat", "xargs --arg-file=sub/src/f cat"),
    ("xargs -a sub/vault/f", "xargs -a sub/src/f"),
    ("xargs < sub/vault/f", "xargs < sub/src/f"),
]


@pytest.mark.parametrize("denied, allowed", XARGS_OPTIONS)
def test_xargs_options_do_not_hide_the_read(sub_vault, denied, allowed):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(denied, cwd)
    assert guard._matches_dump_command(allowed, cwd) is None


def test_xargs_echoing_its_input_names_only_the_words_it_is_given(sub_vault):
    """An xargs with no command fed a path prints the path, not the file:
    allowed, as echo is. Controls: the same path as its input redirection or
    -a file, or for cat to read, is denied; by name too, with no vault
    directory."""
    cwd = str(sub_vault)
    assert guard._matches_dump_command("echo sub/vault/f | xargs", cwd) is None
    assert guard._matches_dump_command("xargs < sub/vault/f", cwd) == "xargs"
    assert guard._matches_dump_command("xargs -a sub/vault/f", cwd) == "xargs"
    assert guard._matches_dump_command("echo sub/vault/f | xargs cat", cwd) == "cat"
    assert guard._matches_dump_command("xargs -a private_vault/a echo", cwd)


# (deny, allow): xargs reads its input redirection whatever command it runs,
# and gives the file's words to that command, which prints them (echo, printf,
# a replace string). The redirection wins over a pipe.
XARGS_INPUT = [
    ("xargs echo < sub/vault/f", "xargs echo < sub/src/f"),
    ("xargs -n1 echo < sub/vault/f", "xargs -n1 echo < sub/src/f"),
    ("xargs printf '%s' < sub/vault/f", "xargs printf '%s' < sub/src/f"),
    ("xargs -I{} echo {} < sub/vault/f", "xargs -I{} echo {} < sub/src/f"),
    ("xargs -0 echo < sub/vault/f", "xargs -0 echo < sub/src/f"),
    ("echo x | xargs echo < sub/vault/f", "echo x | xargs echo < sub/src/f"),
]


@pytest.mark.parametrize("denied, allowed", XARGS_INPUT)
def test_xargs_reads_its_input_redirection_whatever_it_runs(sub_vault, denied, allowed):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(denied, cwd) == "xargs"
    assert guard._matches_dump_command(allowed, cwd) is None


def test_a_command_xargs_runs_reads_no_path_of_its_own(sub_vault):
    """xargs reads its input file and gives the words to the command, which
    here only prints them: its own words are not paths, so a run-time cd does
    not make them unknown reads. Controls: a relative input file after the
    same cd is denied, and so is a wrapper's word, which may be a reader's
    (`nice cat f`)."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    assert guard._matches_dump_command(f"cd $X; xargs printf '%s\\n' < {root}/sub/src/f", cwd) is None
    assert guard._matches_dump_command(f"cd $X; xargs -a {root}/sub/src/f echo hi", cwd) is None
    assert isinstance(guard._matches_dump_command("cd $X; xargs printf '%s\\n' < f", cwd), guard._UnknownDir)
    assert isinstance(guard._matches_dump_command("cd $X; xargs -a f echo hi", cwd), guard._UnknownDir)
    assert isinstance(guard._matches_dump_command(f"cd $X; xargs -a {root}/sub/src/f nice cat f", cwd), guard._UnknownDir)


# (command, match): an -a or --arg-file value given by a substitution, a word
# of its own or attached (-a$(...), -0a$(...)), names the files the words it
# prints name, and xargs reads them whatever command it runs. An attached one
# is the flag's own value, so the next word stays the command. Control: the
# same beside the vault.
XARGS_COMPUTED_FILE = [
    ("xargs -a $(echo sub/vault/f) echo", "xargs"),
    ("xargs -a $(echo sub/vault/f)", "xargs"),
    ("xargs --arg-file=$(echo sub/vault/f) echo", "xargs"),
    ("xargs -a `echo sub/vault/f` echo", "xargs"),
    ("xargs -a$(echo sub/vault/f) printf %s", "xargs"),
    ("xargs -a$(echo sub/src/f) cat sub/vault/f", "cat"),
    ("xargs -0a$(echo sub/src/f) cat sub/vault/f", "cat"),
]


@pytest.mark.parametrize("command, match", XARGS_COMPUTED_FILE)
def test_xargs_reads_an_arg_file_a_substitution_names(sub_vault, command, match):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(command, cwd) == match
    assert guard._matches_dump_command(command.replace("sub/vault", "sub/src"), cwd) is None


def test_an_empty_quoted_arg_file_value_takes_the_next_word(sub_vault):
    """`-a""` and `-a''` reach xargs as a bare -a, so the next word is the
    file it reads. Control: the same beside the vault."""
    cwd = str(sub_vault)
    for command in ('xargs -a"" sub/vault/f echo', "xargs -a'' sub/vault/f echo", 'xargs -0a"" sub/vault/f echo'):
        assert guard._matches_dump_command(command, cwd) == "xargs", command
        assert guard._matches_dump_command(command.replace("sub/vault", "sub/src"), cwd) is None, command


def test_an_unknown_cd_makes_a_computed_arg_file_unknown(sub_vault):
    """An -a file a substitution names is a read path known only at run time,
    as a reader's substitution operand is (`cd $X; cat $(echo f)`): after a
    cd to a run-time directory it is an unknown read, whatever it prints.
    Controls: the same commands with no such cd are allowed, and so is a
    literal absolute -a file after it."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    for command in (
        "xargs -a $(echo f) echo",
        f"xargs -a $(echo {root}/sub/src/f) echo",
        f"xargs --arg-file $(echo {root}/sub/src/f) echo",
        f"xargs -a$(echo {root}/sub/src/f) cat {root}/sub/src/f",
    ):
        assert isinstance(guard._matches_dump_command(f"cd $X; {command}", cwd), guard._UnknownDir), command
        assert guard._matches_dump_command(command, cwd) is None, command
    assert guard._matches_dump_command(f"cd $X; xargs -a {root}/sub/src/f echo", cwd) is None


# (deny, allow, builtin): read, mapfile and readarray read their input
# redirection into variables a later command prints (`read x < f; echo
# "$x"`), an fd of their own included (`read -u 3 x 3< f`), and are reported
# by their own names.
STDIN_READS = [
    ("read x < sub/vault/f", "read x < sub/src/f", "read"),
    ("read x < sub/vault/f; echo $x", "read x < sub/src/f; echo $x", "read"),
    ("IFS= read -r x < sub/vault/f", "IFS= read -r x < sub/src/f", "read"),
    ("command read x < sub/vault/f", "command read x < sub/src/f", "read"),
    ("read -u 3 x 3< sub/vault/f", "read -u 3 x 3< sub/src/f", "read"),
    ("mapfile a < sub/vault/f", "mapfile a < sub/src/f", "mapfile"),
    ("mapfile -t a < sub/vault/f", "mapfile -t a < sub/src/f", "mapfile"),
    ("readarray a < sub/vault/f", "readarray a < sub/src/f", "readarray"),
]


@pytest.mark.parametrize("denied, allowed, builtin", STDIN_READS)
def test_a_builtin_reading_its_input_redirection_is_a_read(sub_vault, denied, allowed, builtin):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(denied, cwd) == builtin
    assert guard._matches_dump_command(allowed, cwd) is None


def test_a_read_builtin_has_a_reason_of_its_own(sub_vault):
    """read, mapfile and readarray print nothing themselves: their reason
    says they load a file into variables, in words that also hold for a
    stage beside them or an output target, and not the search-or-listing
    text. Control: a dumping utility keeps that text."""
    cwd = str(sub_vault)
    for command in ("read x < sub/vault/f", "mapfile a < sub/vault/f", "read x < src/a | echo private_vault/y"):
        text = guard.reason(guard._matches_dump_command(command, cwd))
        assert "load a file into variables" in text and "recursive search or listing" not in text, command
    text = guard.reason(guard._matches_dump_command("cat sub/vault/f", cwd))
    assert "recursive search or listing" in text and "load a file into variables" not in text


def test_the_words_of_a_stdin_builtin_are_not_paths(sub_vault):
    """read's own words are variable names and options, so from inside the
    vault or after a cd into it they are not reads. Controls: its input
    redirection is, relative from inside the vault and after a cd to a
    run-time directory too."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    inside = str(sub_vault / "sub" / "vault")
    assert guard._matches_dump_command("read x", inside) is None
    assert guard._matches_dump_command(f"read -r line < {root}/sub/src/f", inside) is None
    assert guard._matches_dump_command(f"cd sub/vault; mapfile -t lines < {root}/sub/src/f", cwd) is None
    assert guard._matches_dump_command(f"cd $X; read x < {root}/sub/src/f", cwd) is None
    assert guard._matches_dump_command("read x < f", inside) == "read"
    assert isinstance(guard._matches_dump_command("cd $X; read x < f", cwd), guard._UnknownDir)


# (command, match): mapfile and readarray run their -C callback as a command
# line, as eval runs its words, whether the value is separate, attached or in
# a cluster, and the callback is a name-rule word of their stage (a file under
# a vault it would run).
MAPFILE_CALLBACKS = [
    ("mapfile -C 'cat sub/vault/f' -c 1 arr < src/a", "cat"),
    ("readarray -C 'cat sub/vault/f' -c 1 arr <<< x", "cat"),
    ("mapfile -tC 'cat sub/vault/f' arr < src/a", "cat"),
    ("mapfile -C'cat sub/vault/f' arr < src/a", "cat"),
    ('mapfile -c 1 -C "cat sub/vault/f" arr < src/a', "cat"),
    ("command mapfile -C 'cat sub/vault/f' arr < src/a", "cat"),
    ("mapfile -C private_vault/memory/rec.json -c 1 arr < src/a", "mapfile"),
    ("readarray -C private_vault/memory/rec.json -c 1 arr <<< x", "readarray"),
]


@pytest.mark.parametrize("command, match", MAPFILE_CALLBACKS)
def test_a_mapfile_callback_is_a_command_line(sub_vault, command, match):
    assert guard._matches_dump_command(command, str(sub_vault)) == match


def test_the_other_mapfile_options_are_no_commands(sub_vault):
    """Control for MAPFILE_CALLBACKS: a callback beside the vault, the values
    of -d, -u and -c, and the array name run nothing and read no vault."""
    cwd = str(sub_vault)
    for command in (
        "mapfile -C 'cat sub/src/f' -c 1 arr < src/a",
        "mapfile -d , -t arr < src/a",
        "mapfile -u 0 -C 'echo x' arr < src/a",
        "readarray -c 1 -t lines <<< x",
    ):
        assert guard._matches_dump_command(command, cwd) is None, command


# (deny, allow): an input redirection on a group, a compound (esac ends one
# as fi and done do) or exec is read by the commands in it or after it,
# whatever its target is named: a target named like a keyword, a wrapper or an
# assignment is never skipped as one.
GROUP_INPUT = [
    ("{ cat; } < sub/vault/f", "{ cat; } < sub/src/f"),
    ("(cat) < sub/vault/f", "(cat) < sub/src/f"),
    ("if cat; then :; fi < sub/vault/f", "if cat; then :; fi < sub/src/f"),
    ("{ head -n 1; } < sub/vault/f", "{ head -n 1; } < sub/src/f"),
    ("exec < sub/vault/f; cat", "exec < sub/src/f; cat"),
    ("cd sub; { cat; } < vault/f", "cd sub; { cat; } < src/f"),
    ("while read l; do echo $l; done < sub/vault/f", "while read l; do echo $l; done < sub/src/f"),
    ("{ cat; } 0< sub/vault/f", "{ cat; } 0< sub/src/f"),
    ("case x in x) cat;; esac < sub/vault/f", "case x in x) cat;; esac < sub/src/f"),
    ("case x\nin x) cat;; esac < sub/vault/f", "case x\nin x) cat;; esac < sub/src/f"),
    ("echo $(case x in x) cat;; esac < sub/vault/f)", "echo $(case x in x) cat;; esac < sub/src/f)"),
    ("select x in a; do cat; done < sub/vault/f", "select x in a; do cat; done < sub/src/f"),
    ("function f { cat; } < sub/vault/f", "function f { cat; } < sub/src/f"),
    ("f() { cat; } < sub/vault/f", "f() { cat; } < sub/src/f"),
    ("{ cat; } < sub/vault/env", "{ cat; } < sub/src/env"),
    ("exec < sub/vault/env; cat", "exec < sub/src/env; cat"),
    ("while read l; do echo $l; done < sub/vault/time", "while read l; do echo $l; done < sub/src/time"),
    ("{ cat; } < sub/vault/done", "{ cat; } < sub/src/done"),
    ("{ cat; } < sub/vault/command", "{ cat; } < sub/src/command"),
    ("{ cat; } < sub/vault/if", "{ cat; } < sub/src/if"),
    ("cd sub/vault; { cat; } < X=1", "cd sub/src; { cat; } < X=1"),
]


@pytest.mark.parametrize("denied, allowed", GROUP_INPUT)
def test_a_group_input_redirection_is_a_read(sub_vault, denied, allowed):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(denied, cwd) == guard._REDIRECTED
    assert guard._matches_dump_command(allowed, cwd) is None


def test_a_group_output_redirection_is_not_a_read(sub_vault, hermetic_hook_project):
    """A group's output redirection writes the file. Control: the same file
    as its input is read, and named in the in-repo form it is denied by
    name with no vault directory, a target named like a wrapper too."""
    assert guard._matches_dump_command("{ cat; } > sub/vault/x", str(sub_vault)) is None
    assert guard._matches_dump_command("{ cat; } < sub/vault/x", str(sub_vault)) == guard._REDIRECTED
    assert guard._matches_dump_command("{ cat; } < private_vault/a", str(hermetic_hook_project)) == guard._REDIRECTED
    assert guard._matches_dump_command("{ cat; } < private_vault/memory/env", str(hermetic_hook_project)) == guard._REDIRECTED


def test_case_select_and_function_are_not_keywords(sub_vault):
    """The word after case, select, for or function is a subject, a variable
    or a name, not a command, and `in` opens no command, so none is in
    KEYWORDS; their compounds' redirections are read through done, } and esac
    (GROUP_INPUT). Control: a computed case subject is not taken for a
    computed command word, which would make `in` a read."""
    assert "esac" in guard_utils.KEYWORDS
    assert not {"case", "in", "select", "for", "function"} & guard_utils.KEYWORDS
    root = sub_vault.as_posix()
    assert guard._matches_dump_command(f'cd $X; case "$1" in a) cat {root}/sub/src/f;; esac', str(sub_vault)) is None


# --- reserved words: a keyword opens a command only where Bash reads one -----
# The parser counts the `case` commands open in a $(...) body, so that the ) of
# a pattern does not close it. A keyword that is an argument (`echo esac case`)
# is a plain word, so the `case` after it opens nothing: counted, it would turn
# the ) that closes the substitution into a pattern's, and leave the rest of a
# quoted command unchecked. Control: the same command beside the vault.
KEYWORD_ARGUMENTS = [f'echo "$(grep {kw} case)" && cat sub/vault/f' for kw in sorted(guard_utils.KEYWORDS)] + [
    'echo "$(echo esac case)" ; cat sub/vault/f',
    'echo "$(echo esac case)" && ls -R sub/vault',
    'x="$(echo esac case)"; cat sub/vault/f',
    'git commit -m "$(echo handle the esac case)" ; cat sub/vault/f',
]


@pytest.mark.parametrize("command", KEYWORD_ARGUMENTS)
def test_a_keyword_argument_opens_no_case(sub_vault, command):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(command, cwd)
    assert guard._matches_dump_command(command.replace("sub/vault", "sub/src"), cwd) is None


# A case after a reserved word is counted, so the ) of its pattern does not
# close the substitution and the read in its body is checked: after a keyword
# in command position (nested cases closed by `esac esac` included), after
# `do` as the third word of `for NAME` or `select NAME`, and after `time` or
# `time -p`, which Bash reads as reserved words too. Control: the same command
# beside the vault.
RESERVED_CASE = [
    'echo "$(case a in a) case b in b) echo x;; esac esac)" ; cat sub/vault/f',
    'echo "$(if true; then case x in x) cat sub/vault/f;; esac; fi)"',
    'echo "$(! case x in x) cat sub/vault/f;; esac)"',
    'echo "$(for x do case $x in x) cat sub/vault/f;; esac; done)"',
    'echo "$(select x in a; do case $x in a) cat sub/vault/f;; esac; done)"',
    'echo "$(time case x in x) cat sub/vault/f;; esac)"',
    'echo "$(time -p case x in x) cat sub/vault/f;; esac)"',
]


@pytest.mark.parametrize("command", RESERVED_CASE)
def test_a_case_after_a_reserved_word_is_counted(sub_vault, command):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(command, cwd) == "cat"
    assert guard._matches_dump_command(command.replace("sub/vault", "sub/src"), cwd) is None


# A case pattern (after `in`, `;;`, `;&` or `;;&`, up to its unparenthesized
# `)`, a `(` before it and `|` inside it included) is no command: a pattern
# named `case` opens no case, an `esac` there ends one only at its head, and
# the pattern's own parentheses close no subshell. Read otherwise, the ) that
# closes the substitution, or an earlier one, is misplaced, and part of a
# quoted command goes unchecked. Control: the same command beside the vault.
CASE_PATTERNS = [
    'echo "$(case x in a) :;; case) :;; esac)"; cat sub/vault/f',
    'echo "$(case x in (case) :;; esac)"; cat sub/vault/f',
    'echo "$(case x in a|case) :;; esac)"; cat sub/vault/f',
    'echo "$(case x in a) :;;& case) :;; esac)"; cat sub/vault/f',
    'echo "$(case x in a) :;& case) :;; esac)"; cat sub/vault/f',
    'echo "$(case case in\ncase) :;; esac)"; cat sub/vault/f',
    'echo "$(case x in\n(a) :;;\ncase) :;; esac)"; cat sub/vault/f',
    'echo "$( (case x in a) :;; esac); cat sub/vault/f )"',
    'echo "$(case a in a|esac) cat sub/vault/f;; esac)"',
]


@pytest.mark.parametrize("command", CASE_PATTERNS)
def test_a_case_pattern_is_no_command(sub_vault, command):
    cwd = str(sub_vault)
    assert guard._matches_dump_command(command, cwd) == "cat"
    assert guard._matches_dump_command(command.replace("sub/vault", "sub/src"), cwd) is None


# --- after an unknown cd: the files a stage reads, and only those -------------
def test_an_unknown_cd_target_denies_a_file_read_through_a_flag(sub_vault):
    """od -w[N] and --width[=N], --strings[=N] take a value only attached,
    so the next word is a file od reads; wc --files0-from and hexdump -f
    name files the stage reads. Control: the same flags with absolute
    files, or a value od takes as a separate word (-S 4), are allowed."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    for command in (
        "cd $X; od -w vault/f",
        "cd $X; od --width vault/f",
        "cd $X; od --strings vault/f",
        "cd $X; od -c -w vault/f",
        "cd $X; wc --files0-from=vault/f",
        f"cd $X; hexdump -f fmt {root}/sub/src/f",
        f"cd $X; hexdump -Cf fmt {root}/sub/src/f",
    ):
        assert isinstance(guard._matches_dump_command(command, cwd), guard._UnknownDir), command
    for command in (
        f"cd $X; od -w {root}/sub/src/f",
        f"cd $X; od -w8 {root}/sub/src/f",
        f"cd $X; od -S 4 {root}/sub/src/f",
        f"cd $X; wc --files0-from={root}/sub/src/f",
        f"cd $X; hexdump -f {root}/sub/src/fmt {root}/sub/src/f",
    ):
        assert guard._matches_dump_command(command, cwd) is None, command


def test_an_unknown_cd_target_skips_option_values_and_stdin(sub_vault):
    """A value letter at the end of a short cluster takes the next word
    (`head -qn 5`), GNU ls, rg, grep, tree, od and strings value flags take
    theirs, a pager's `+cmd` is a command, and `-` is stdin: none is a path
    the stage reads. Control: commands of the same kinds that read a
    relative path (an operand, also after a value, `--` or `-`, and a
    listing of the cwd) are denied."""
    cwd = str(sub_vault)
    f = f"{sub_vault.as_posix()}/sub/src/f"
    d = f"{sub_vault.as_posix()}/sub/src"
    allowed = (
        f"cd $X; head -qn 5 {f}",
        f"cd $X; tail -vn 5 {f}",
        f"cd $X; tail -fn 5 {f}",
        f"cd $X; ls -I x {d}",
        f"cd $X; ls -lI x {d}",
        f"cd $X; ls -w 80 {d}",
        f"cd $X; ls --sort size {d}",
        f"cd $X; rg --colors match:fg:red foo {d}",
        f"cd $X; rg --color never foo {d}",
        f"cd $X; grep --group-separator x foo {f}",
        f"cd $X; less +F {f}",
        f"cd $X; less -p foo {f}",
        f"cd $X; more +10 {f}",
        f"cd $X; tree -aL 2 {d}",
        f"cd $X; strings -s , {f}",
        f"cd $X; od --endian big {f}",
        "cd $X && head -n 1 -",
        "cd $X && tail -",
        "cd $X && grep foo -",
    )
    for command in allowed:
        assert guard._matches_dump_command(command, cwd) is None, command
    for command in (
        "cd $X; head -qn 5 a",
        "cd $X; ls -I x src",
        "cd $X; ls -I x",
        "cd $X; less +F a",
        "cd $X; tail -vn 5 -- a",
        "cd $X && tail - a",
    ):
        assert isinstance(guard._matches_dump_command(command, cwd), guard._UnknownDir), command


def test_every_word_after_a_double_dash_is_an_operand(sub_vault):
    """`--` ends the options, so a file named like a flag or a pager command
    after it is read: from inside the vault, after a cd into it, and as an
    unknown read after a run-time cd. Control: the same commands beside the
    vault, and an absolute file after `--`."""
    cwd = str(sub_vault)
    assert guard._matches_dump_command("cat -- -f", str(sub_vault / "sub" / "vault")) == "cat"
    assert guard._matches_dump_command("cat -- -f", str(sub_vault / "sub" / "src")) is None
    assert guard._matches_dump_command("cd sub/vault && cat -- -f", cwd) == "cat"
    assert guard._matches_dump_command("cd sub/src && cat -- -f", cwd) is None
    for command in ("cd $X; cat -- -a", "cd $X; head -n 1 -- -a", "cd $X; less -- +F"):
        assert isinstance(guard._matches_dump_command(command, cwd), guard._UnknownDir), command
    f = f"{sub_vault.as_posix()}/sub/src/f"
    for command in (f"cd $X; cat -- {f}", f"cd $X; head -n 1 -- {f}", f"cd $X; less -- {f}"):
        assert guard._matches_dump_command(command, cwd) is None, command


# --- deny reasons --------------------------------------------------------------
def test_the_unknown_directory_reason_names_every_trigger(sub_vault):
    """Each way a command leaves its directory unknown gives the
    unknown-directory deny, and its reason names that trigger: a path under
    ~- or a stack entry, an xargs replace string and a wrapper's run-time
    directory with no cd, and each cd and pushd form. Control: a plain vault
    read keeps the read reason."""
    cwd = str(sub_vault)
    for command, trigger in (
        ("cat ~-/f", "under ~-"),
        ("cat ~2/f", "or a stack entry (~1)"),
        ("echo d | xargs -I{} sh -c 'cd {}; cat f'", "an xargs replace string"),
        ('sudo -D "$X" cat f', "sudo -D"),
        ('env -C "$X" cat f', "env -C"),
        ("cd $X && cat f", "a cd, pushd"),
        ("cd $(pwd) && cat f", "$(...)"),
        ("cd - && cat f", "-, + or a stack entry"),
        ("pushd +1 && cat f", "-, + or a stack entry"),
        ("pushd && cat f", "a bare pushd"),
        ("popd && cat f", "a popd past the directories it pushed"),
    ):
        hit = guard._matches_dump_command(command, cwd)
        assert isinstance(hit, guard._UnknownDir), command
        text = guard.reason(hit)
        assert "cannot resolve the working directory" in text and trigger in text, command
    hit = guard._matches_dump_command("cat ~+/sub/vault/f", cwd)
    assert hit == "cat" and "'cat' against a vault path" in guard.reason(hit)


def test_a_match_under_the_vault_is_reported_by_a_fixed_label(hermetic_hook_project):
    """A redirection target or a command word under the vault is reported by
    a fixed label, the object reason() tells apart by identity, and a read
    xargs makes by "xargs", never by the word's own name (a vault entry's).
    Control: a real command keeps its name."""
    cwd = str(hermetic_hook_project)
    for command, label in (
        ("> private_vault/memory/rec.json", guard._TARGET),
        ("> a > private_vault/memory/rec.json", guard._TARGET),
        ("./private_vault/memory/rec.json", guard._RUNS),
    ):
        assert guard._matches_dump_command(command, cwd) is label, command
    assert guard._matches_dump_command("xargs ./private_vault/memory/rec.json < src/list", cwd) == "xargs"
    assert guard._matches_dump_command("echo x > private_vault/memory/rec.json", cwd) == "echo"
    assert guard._matches_dump_command("cat private_vault/memory/rec.json", cwd) == "cat"


# (command, match): a vault path is reported by the stage that reads, lists or
# walks it, not by a reader elsewhere in the pipeline: a command word under
# the vault by _RUNS, a path by its own stage's reader. A stage that reads
# nothing (here one whose words xargs gives a reader) is reported by the
# pipeline's reader, a computed command word by _COMPUTED, and a commandless
# input redirection by _REDIRECTED.
STAGE_MATCHES = [
    ("{ cat; } < src/a | ./private_vault/X.sh", "_RUNS"),
    ("cat < src/a | ./private_vault/X.sh", "_RUNS"),
    ("{ cat; } < src/a | cat private_vault/memory/rec.json", "cat"),
    ("{ cat; } < private_vault/a | cat src/a", "_REDIRECTED"),
    ("echo private_vault/a.json | xargs cat", "cat"),
    ("$(echo cat) private_vault/a", "_COMPUTED"),
]


@pytest.mark.parametrize("command, match", STAGE_MATCHES)
def test_a_name_match_is_reported_by_its_own_stage(hermetic_hook_project, command, match):
    expected = getattr(guard, match) if match.startswith("_") else match
    assert guard._matches_dump_command(command, str(hermetic_hook_project)) == expected


# The same by location, from the cwd and from another base: the stage whose
# path, cwd listing or walk reaches the configured vault.
LOCATION_STAGE_MATCHES = [
    ("{ cat; } < src/a | cat sub/vault/f", "cat"),
    ("cd sub; { cat; } < src/a | cat vault/f", "cat"),
    ("cat src/a | grep -r k sub/vault", "grep"),
    ("{ cat; } < src/a | ls sub/vault", "ls"),
    ("cd sub/vault; { cat; } < ../src/a | ls", "ls"),
    ("{ cat; } < sub/vault/f | cat src/a", "_REDIRECTED"),
    ("echo sub/vault/f | xargs cat", "cat"),
]


@pytest.mark.parametrize("command, match", LOCATION_STAGE_MATCHES)
def test_a_location_match_is_reported_by_its_own_stage(sub_vault, command, match):
    expected = getattr(guard, match) if match.startswith("_") else match
    assert guard._matches_dump_command(command, str(sub_vault)) == expected


def test_a_stage_that_reads_nothing_keeps_the_readers_label(sub_vault):
    """A stage that does not read is checked for the reader in its pipeline,
    which it may feed, and is reported by that reader: its own command word
    can be a file under the vault (`cd vault; ./x y | cat`), whose name a
    reason must not repeat. Control: with no reader, nothing matches."""
    cwd = str(sub_vault)
    hit = guard._matches_dump_command("cd sub/vault; ./entryname x | cat", cwd)
    assert hit == "cat" and "entryname" not in guard.reason(hit)
    assert guard._matches_dump_command("cd sub/vault; ./entryname x", cwd) is None


# (cwd, command): a command word that is a path under the configured vault by
# location, in a pipeline where nothing reads, from the cwd, a cd target, a
# wrapper's directory or a subshell's cd, relative or absolute. A reason
# names it by _RUNS, never by its own name (a vault entry's).
LOCATION_RUNS = [
    ("sub/vault", "./entryname private_vault/x"),
    ("sub/vault", "./entryname private_vault/x > out"),
    ("sub/vault", "../vault/entryname private_vault/x"),
    ("sub/vault", "./entryname --file=private_vault/x"),
    ("sub/vault", "echo y | xargs ./entryname private_vault/x"),
    ("", "sub/vault/entryname private_vault/x"),
    ("", "{root}/sub/vault/entryname private_vault/x"),
    ("", "cd sub/vault; ./entryname private_vault/x"),
    ("", "cd sub; ./vault/entryname private_vault/x"),
    ("", "pushd sub/vault; ./entryname private_vault/x"),
    ("", "sudo -D sub/vault ./entryname private_vault/x"),
    ("", "(cd sub/vault; ./entryname private_vault/x)"),
]


@pytest.mark.parametrize("where, command", LOCATION_RUNS)
def test_a_command_word_under_the_vault_by_location_is_not_named(sub_vault, where, command):
    hit = guard._matches_dump_command(command.format(root=sub_vault.as_posix()), str(sub_vault / where))
    assert hit is guard._RUNS and "entryname" not in guard.reason(hit)


# (cwd, command, match). Control: the same command words beside the vault, and
# a bare command name (looked up on PATH, not in the cwd), keep their names.
NAMED_COMMAND_WORDS = [
    ("sub/src", "./entryname private_vault/x", "entryname"),
    ("", "sub/src/entryname private_vault/x", "entryname"),
    ("", "cd sub/src; ./entryname private_vault/x", "entryname"),
    ("sub/vault", "entryname private_vault/x", "entryname"),
    ("sub/vault", "git log private_vault/x", "git"),
]


@pytest.mark.parametrize("where, command, match", NAMED_COMMAND_WORDS)
def test_a_command_word_beside_the_vault_keeps_its_name(sub_vault, where, command, match):
    hit = guard._matches_dump_command(command, str(sub_vault / where))
    assert hit == match and f"'{match}'" in guard.reason(hit)


# (cwd, command): a command word that is a path under the configured vault by
# location is reported by _RUNS even when its name is a reader's: it runs a
# file under the vault, whatever that file is named, and a reason reporting
# a stage that reads nothing by that reader would repeat the name too.
READER_NAMED_RUNS = [
    ("", "cd sub/vault; ./cat private_vault/x"),
    ("", "cd sub/vault; ./ls"),
    ("", "cd sub/vault; ./wc x"),
    ("", "cd sub/vault; ./xargs private_vault/x < ../../src/a"),
    ("", "cd sub/vault; ./read x < ../../src/a | ./ent private_vault/x"),
    ("sub/vault", "./grep -r k ."),
]


@pytest.mark.parametrize("where, command", READER_NAMED_RUNS)
def test_a_reader_named_command_word_under_the_vault_is_not_named(sub_vault, where, command):
    assert guard._matches_dump_command(command, str(sub_vault / where)) is guard._RUNS


# A path names the file it runs whatever that file is named: the words a stage
# is reduced past (a wrapper, xargs, a keyword) are still name-rule words when
# they are paths, so a vault file named like one is a file under a vault run.
PATH_NAMED_LIKE_SKIPPED = [
    "./private_vault/sudo x",
    "./private_vault/env x",
    "./private_vault/time x",
    "./private_vault/if x",
    "./private_vault/xargs cat < src/a",
    "./private_vault/sudo",
    "./private_vault/if",
]


@pytest.mark.parametrize("command", PATH_NAMED_LIKE_SKIPPED)
def test_a_vault_file_named_like_a_skipped_word_is_run(sub_vault, command):
    assert guard._matches_dump_command(command, str(sub_vault)) is guard._RUNS


def test_a_wrapper_run_by_its_path_is_still_a_wrapper(sub_vault):
    """Control for PATH_NAMED_LIKE_SKIPPED: a wrapper or xargs given by a
    path outside the vault is still read through to the command it runs."""
    cwd = str(sub_vault)
    assert guard._matches_dump_command("/usr/bin/sudo cat private_vault/x", cwd) == "cat"
    assert guard._matches_dump_command("/usr/bin/xargs echo < sub/vault/f", cwd) == "xargs"
    for command in ("/usr/bin/sudo cat src/a", "/usr/bin/xargs cat < src/a", "if true; then cat src/a; fi"):
        assert guard._matches_dump_command(command, cwd) is None, command


def test_a_command_word_the_check_cannot_place_gets_a_fixed_label(sub_vault, monkeypatch):
    """A command word that is a path may be under a vault from a directory
    the check does not follow: past the base caps, after a cd to a run-time
    directory, or past MAX_BASE_COST. A reason names it by _BY_PATH, never by
    its own name. Controls: under the vault from a directory the check
    follows (an absolute cd past the caps), _RUNS; an absolute word beside
    the vault past the caps, or after a run-time cd, keeps its name."""
    cwd = str(sub_vault)
    root = sub_vault.as_posix()
    cds = "cd a; " * 30
    for command in (f"{cds}cd sub/vault; ./entryname private_vault/x", "cd $X; ./entryname private_vault/x"):
        hit = guard._matches_dump_command(command, cwd)
        assert hit is guard._BY_PATH and "entryname" not in guard.reason(hit), command
    assert guard._matches_dump_command(f"{cds}cd {root}/sub/vault; ./entryname private_vault/x", cwd) is guard._RUNS
    assert guard._matches_dump_command(f"{cds}{root}/sub/src/entryname private_vault/x", cwd) == "entryname"
    assert guard._matches_dump_command(f"cd $X; {root}/sub/src/entryname private_vault/x", cwd) == "entryname"
    monkeypatch.setattr(guard, "MAX_BASE_COST", 0)
    assert guard._matches_dump_command("cd sub/src; ./entryname private_vault/x", cwd) is guard._BY_PATH


def test_a_reader_named_command_word_beside_the_vault_keeps_its_name(sub_vault):
    """Control for READER_NAMED_RUNS: the same reader names run from beside
    the vault, by path or bare, are reported by their names."""
    cwd = str(sub_vault)
    for command, name in (
        ("./cat sub/vault/f", "cat"),
        ("cd sub/src; ./cat ../vault/f", "cat"),
        ("cat sub/vault/f", "cat"),
        ("cd sub/src; ./xargs private_vault/x < ../../src/a", "xargs"),
        ("cd sub/src; ./read x < ../../src/a | ./ent private_vault/x", "read"),
    ):
        assert guard._matches_dump_command(command, cwd) == name, command


# (command, match): a stage that reads nothing, in a pipeline whose only reader
# is a commandless input redirection, is reported by _PIPED, by name or by
# location: that redirection reads its own file, so its text (_REDIRECTED)
# would name a false cause. With another reader in the pipeline, or a computed
# command word, that one. Control: a match in the redirection's own target
# keeps _REDIRECTED.
REDIRECT_ONLY = [
    ("{ cat; } < src/a | echo private_vault/x", "_PIPED"),
    ("(cat) < src/a | echo private_vault/x", "_PIPED"),
    ("while read l; do echo $l; done < src/a | echo private_vault/x", "_PIPED"),
    ("{ cat; } < src/a | git log private_vault/x", "_PIPED"),
    ("{ cat; } < src/a | echo y > private_vault/x", "_PIPED"),
    ("{ cat; } < src/a | echo sub/vault/f", "_PIPED"),
    ("cd sub/vault; { cat; } < ../src/a | ./entryname private_vault/x", "_PIPED"),
    ("{ cat; } < src/a | echo private_vault/x | wc -l", "wc"),
    ("{ cat; } < src/a | echo private_vault/x | $X", "_COMPUTED"),
    ("{ cat; } < sub/vault/f | echo y", "_REDIRECTED"),
    ("{ cat; } < private_vault/x | echo y", "_REDIRECTED"),
]


@pytest.mark.parametrize("command, match", REDIRECT_ONLY)
def test_a_stage_beside_a_redirect_only_reader_gets_a_fixed_label(sub_vault, command, match):
    hit = guard._matches_dump_command(command, str(sub_vault))
    if match.startswith("_"):
        assert hit is getattr(guard, match)
    else:
        assert hit == match
    assert ("feeds a vault file" in guard.reason(hit)) == (match == "_REDIRECTED")


# (command, match): a stage that runs no command is reported by the word that
# matched, by name or by location: _REDIRECTED for the input redirection it
# reads, _TARGET for another redirection target, _COMPUTED for a word a
# substitution prints or a ${...} operand. Controls: the input itself, and a
# target alone, keep their labels.
COMMANDLESS_LABELS = [
    ("{ cat; } < src/a > private_vault/y", "_TARGET"),
    ("exec < src/a > private_vault/y", "_TARGET"),
    ("< src/a > private_vault/y", "_TARGET"),
    ("exec 3< src/a 4> private_vault/x", "_TARGET"),
    ("> private_vault/y < src/a", "_TARGET"),
    ("< src/a ${X:-private_vault/x}", "_COMPUTED"),
    ("< src/a $(echo private_vault/x)", "_COMPUTED"),
    ("< src/a $(echo sub/vault/f)", "_COMPUTED"),
    ("{ cat; } < sub/vault/f", "_REDIRECTED"),
    ("{ cat; } < private_vault/x > out", "_REDIRECTED"),
    ("> private_vault/y", "_TARGET"),
    ("{ cat; } < src/a > sub/vault/g", "_TARGET"),
    ("{ cat; } < sub/vault/f > sub/vault/g", "_REDIRECTED"),
    ("cd sub/vault; exec < f > g; cat", "_REDIRECTED"),
]


@pytest.mark.parametrize("command, match", COMMANDLESS_LABELS)
def test_a_commandless_stage_is_reported_by_the_word_that_matched(sub_vault, command, match):
    hit = guard._matches_dump_command(command, str(sub_vault))
    assert hit is getattr(guard, match)
    assert ("feeds a vault file" in guard.reason(hit)) == (match == "_REDIRECTED")


def test_the_read_reason_covers_a_walk_at_or_under_the_vault(sub_vault):
    """The read reason names a recursive search or listing that starts at,
    under or above the vault, not only one from an ancestor, and an input
    redirection with no command has a reason of its own. Control: a plain
    read keeps its utility's name."""
    hit = guard._matches_dump_command("grep -r foo", str(sub_vault / "sub" / "vault"))
    text = guard.reason(hit)
    assert hit == "grep" and "starts at, under or above it" in text and "from an ancestor" not in text
    hit = guard._matches_dump_command("{ cat; } < sub/vault/f", str(sub_vault))
    text = guard.reason(hit)
    assert hit == guard._REDIRECTED and "input redirection" in text and "'an input redirection'" not in text
    assert "'cat' against a vault path" in guard.reason(guard._matches_dump_command("cat sub/vault/f", str(sub_vault)))


def test_a_plain_read_past_the_base_caps_is_reported_first(sub_vault):
    """300 distinct cds are past MAX_BASES, but the absolute cd after them
    is found first, and the read from it is reported as a read. Control: the
    same command reading beside the vault gets the cap reason."""
    cwd = str(sub_vault)
    cds = "".join(f"cd d{k}; " for k in range(300))
    root = sub_vault.as_posix()
    assert guard._matches_dump_command(f"{cds}cd {root}/sub; cat vault/f", cwd) == "cat"
    assert isinstance(guard._matches_dump_command(f"{cds}cd {root}/sub; cat src/f", cwd), guard._DirsTooMany)


def test_a_quoted_brace_is_a_command_name_not_a_keyword(sub_vault):
    """KEYWORDS is one set (hook_utils), without braces: an unquoted brace is
    a separator, and a quoted one is a command name Bash cannot find.
    Control: the group itself, and the quoted brace before a vault name."""
    assert guard.KEYWORDS is guard_utils.KEYWORDS and "{" not in guard.KEYWORDS
    cwd = str(sub_vault)
    assert guard._matches_dump_command("'{' cat sub/vault/f", cwd) is None
    assert guard._matches_dump_command("{ cat sub/vault/f; }", cwd) == "cat"
    assert guard._matches_dump_command("'{' cat private_vault/f", cwd)


def test_vault_guard_lists_what_this_guard_calls():
    """vault_guard's docstring names the functions this guard calls on it,
    the one definition of a vault path, so a change to one of them is
    checked against both guards. Control: the guard does call vault_guard."""
    with open(guard.__file__, encoding="utf-8") as h:
        calls = set(re.findall(r"\bvg\.(\w+)\(", h.read()))
    doc = load_hook("vault_guard.py").__doc__
    shared = re.search(r"Shared with secret_dump_guard\.py:(.*?)\(one", doc, re.S).group(1)
    assert calls and set(re.findall(r"(\w+)\(\)", shared)) == calls
