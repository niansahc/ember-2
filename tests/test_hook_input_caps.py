"""
tests/test_hook_input_caps.py

The PreToolUse guards fail closed and bound their work, matching the
ember-2-installer guards. The rationale lives with the caps in
.claude/hooks/hook_utils.py (MAX_COMMAND_CHARS, MAX_PATH_CHARS,
MAX_LIVE_BRACES, MAX_BRACE_WORDS, run_hook).

Each cap is tested on both sides of its boundary, so every deny has its
allow control in the same test. Most cases drive each guard's main()
in-process; the hook-process tests run the real scripts.

Hermetic tmp project: no real vault and no .env are read.
"""

from __future__ import annotations

import io
import json
import random
import sys
import time
import tracemalloc
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT, hook_output, hook_payload, load_hook, run_hook

GUARDS = {name: load_hook(name) for name in ("env_guard.py", "vault_guard.py", "secret_dump_guard.py")}
# The hook_utils module the guards imported, not a second copy.
hook_utils = sys.modules["hook_utils"]
MAX_COMMAND_CHARS = hook_utils.MAX_COMMAND_CHARS
MAX_PATH_CHARS = hook_utils.MAX_PATH_CHARS
MAX_LIVE_BRACES = hook_utils.MAX_LIVE_BRACES
MAX_BRACE_WORDS = hook_utils.MAX_BRACE_WORDS
SHELL_GUARDS = ("env_guard.py", "secret_dump_guard.py")


def test_caps_keep_their_pinned_values():
    """Pinned values. The command and brace caps were copied from the
    ember-2-installer guards (that repo's .claude/hooks/hook-utils.cjs); a
    change on either side is a deliberate edit to both."""
    assert (MAX_COMMAND_CHARS, MAX_LIVE_BRACES, MAX_BRACE_WORDS) == (16384, 256, 256)
    assert MAX_PATH_CHARS == 4096


@pytest.fixture
def decide(monkeypatch, capsys):
    """Run a guard's main() in-process on `payload`; its decision or None."""
    def run(guard: str, payload: dict) -> dict | None:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        GUARDS[guard].main()
        out = capsys.readouterr().out.strip()
        return json.loads(out)["hookSpecificOutput"] if out else None
    return run


def _benign_command(length: int) -> str:
    """An echo of `length` characters that names no .env file or vault."""
    return "echo " + "x" * (length - len("echo "))


# ---------------------------------------------------------------------------
# Over-length shell commands
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("guard", SHELL_GUARDS)
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("length, denied", [(MAX_COMMAND_CHARS, False), (MAX_COMMAND_CHARS + 1, True)])
def test_command_length_cap(guard, tool, length, denied, decide, hermetic_hook_project):
    payload = hook_payload(tool, cwd=str(hermetic_hook_project), command=_benign_command(length))
    out = decide(guard, payload)
    assert (out is not None) == denied
    if denied:
        reason = out["permissionDecisionReason"]
        assert f"over the {MAX_COMMAND_CHARS} limit" in reason
        assert ".claude/hooks/hook_utils.py" in reason


# ---------------------------------------------------------------------------
# Over-length path and pattern fields
# ---------------------------------------------------------------------------

_PATH_GUARDS = ("env_guard.py", "vault_guard.py")


@pytest.mark.parametrize("guard", _PATH_GUARDS)
@pytest.mark.parametrize("tool, field", [
    (tool, field) for tool, fields in sorted(hook_utils.PATH_FIELDS.items()) for field in fields
])
@pytest.mark.parametrize("length, denied", [(MAX_PATH_CHARS, False), (MAX_PATH_CHARS + 1, True)])
def test_path_field_length_cap(guard, tool, field, length, denied, decide, hermetic_hook_project):
    value = "s/" + "a" * (length - 2)
    extra = {"pattern": "x"} if tool == "Grep" else {}
    out = decide(guard, hook_payload(tool, cwd=str(hermetic_hook_project), **{field: value, **extra}))
    assert (out is not None) == denied
    if denied:
        reason = out["permissionDecisionReason"]
        assert f"over the {MAX_PATH_CHARS} limit" in reason
        assert value not in reason  # lengths only, never the input


# ---------------------------------------------------------------------------
# Brace patterns (env_guard)
# ---------------------------------------------------------------------------

def _pairs(n: int) -> str:
    """A dot-name with n brace sets of two alternatives: 2**n words."""
    return ".e" + "{a,b}" * n


def _singles(n: int) -> str:
    """A dot-name with n one-alternative brace sets: n braces, one word."""
    return ".e" + "{a}" * n


def _brace_payloads(pattern: str, cwd: Path) -> list[dict]:
    """The pattern in each kind of field env_guard expands braces in. Shell
    commands are not among them: env_guard splits a command's words at
    `{`, `}` and `,`, so a shell word never holds a brace set."""
    return [
        hook_payload("Glob", cwd=str(cwd), pattern=pattern),
        hook_payload("Grep", cwd=str(cwd), pattern="x", glob=pattern),
        hook_payload("Read", cwd=str(cwd), file_path=str(cwd / pattern)),
    ]


_WORD_BITS = MAX_BRACE_WORDS.bit_length() - 1  # 2**_WORD_BITS == MAX_BRACE_WORDS


@pytest.mark.parametrize("pattern, denied", [
    (_pairs(_WORD_BITS), False),
    (_pairs(_WORD_BITS + 1), True),
    (_singles(MAX_LIVE_BRACES), False),
    (_singles(MAX_LIVE_BRACES + 1), True),
], ids=["words-at-cap", "words-over-cap", "braces-at-cap", "braces-over-cap"])
def test_brace_caps(pattern, denied, decide, hermetic_hook_project):
    for payload in _brace_payloads(pattern, hermetic_hook_project):
        out = decide("env_guard.py", payload)
        assert (out is not None) == denied, payload["tool_name"]
        if denied:
            reason = out["permissionDecisionReason"]
            assert f"{MAX_BRACE_WORDS} alternatives" in reason
            assert f"{MAX_LIVE_BRACES} braces" in reason


# The at-budget set expands MAX_BRACE_WORDS strings: the in-process control
# for the test below. Its K: the largest ratio measured was 2.3 idle and 11.1
# with 12 busy processes.
_AT_BUDGET_SET = "{" + "a," * (MAX_BRACE_WORDS - 1) + "a}" + "x" * 1000
_K_BRACE_SET = 30


@pytest.mark.parametrize("pattern", [
    "{" + "a," * 100000 + "a}" + "x" * 100000,  # one wide set, long tail
    "{" + "a," * 300 + "a}" + "x" * 100000,      # just over the budget
], ids=["wide-set", "set-over-budget"])
def test_brace_set_is_counted_before_its_strings_are_built(pattern):
    """One set with N alternatives and a tail of M characters used to build
    N strings of M characters before the cap could fire (20 K x 20 K: 399
    MB). The set is now counted against the budget first: it is refused, in
    max(1.0 s, K x the at-budget expansion timed before and after it)."""
    env_guard = GUARDS["env_guard.py"]

    def control():
        start = time.perf_counter()
        env_guard._expand_braces(_AT_BUDGET_SET)
        return time.perf_counter() - start

    before = control()
    tracemalloc.start()
    start = time.perf_counter()
    try:
        with pytest.raises(env_guard.BraceLimit):
            env_guard._expand_braces(pattern)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    elapsed = time.perf_counter() - start
    bound = max(1.0, _K_BRACE_SET * max(before, control()))
    assert elapsed < bound, f"took {elapsed:.2f} s, bound {bound:.2f} s"
    assert peak < 50 * 1024 * 1024, f"peak {peak / 1e6:.1f} MB"


def test_brace_set_at_the_budget_expands():
    """Control for the test above: a set of exactly MAX_BRACE_WORDS
    alternatives is expanded, not refused."""
    pattern = "{" + "a," * (MAX_BRACE_WORDS - 1) + "a}" + "x" * 1000
    assert len(GUARDS["env_guard.py"]._expand_braces(pattern)) == MAX_BRACE_WORDS


def test_brace_set_that_names_env_is_still_denied_as_env(decide, hermetic_hook_project):
    """The caps do not change the ordinary .env rule (Glob; Grep is in
    test_env_guard.py)."""
    out = decide("env_guard.py", hook_payload("Glob", cwd=str(hermetic_hook_project), pattern=".env{,.local}"))
    assert out is not None and ".env files" in out["permissionDecisionReason"]


# ---------------------------------------------------------------------------
# Normal input passes every guard
# ---------------------------------------------------------------------------

def _normal_calls(project: Path) -> list[dict]:
    src = project / "src"
    return [
        hook_payload("Read", cwd=str(project), file_path=str(src / "app.py")),
        hook_payload("Edit", cwd=str(project), file_path=str(src / "app.py"),
                     old_string="a", new_string="b"),
        hook_payload("Write", cwd=str(project), file_path=str(src / "new.py"), content="x = 1\n"),
        hook_payload("Grep", cwd=str(project), pattern="def main", path="src", glob="*.py"),
        hook_payload("Glob", cwd=str(project), pattern="src/**/*.{py,md}"),
        hook_payload("Bash", cwd=str(project), command="git status && pytest tests/ -q"),
        hook_payload("PowerShell", cwd=str(project), command="Get-ChildItem src | Select-Object Name"),
    ]


_GUARD_TOOLS = {
    "env_guard.py": {"Read", "Grep", "Glob", "Edit", "Write", "Bash", "PowerShell"},
    "vault_guard.py": {"Read", "Grep", "Glob", "Edit", "Write"},
    "secret_dump_guard.py": {"Bash", "PowerShell"},
}


@pytest.mark.parametrize("guard", sorted(_GUARD_TOOLS))
def test_normal_calls_pass_every_guard(guard, decide, hermetic_hook_project):
    """The cap denies above are this test's positive controls."""
    (hermetic_hook_project / "src").mkdir()
    for payload in _normal_calls(hermetic_hook_project):
        if payload["tool_name"] in _GUARD_TOOLS[guard]:
            assert decide(guard, payload) is None, payload


# ---------------------------------------------------------------------------
# The real hook processes
# ---------------------------------------------------------------------------

# Time bounds that hold under load. A timed run sits between two runs of
# _CONTROL through the same guard, in the same project, and must finish within
# max(3.0 s, K x the slower of them): load slows both, while a check that
# stops scaling as designed takes many times longer. Each family's K is 2.5 to
# 3 times the largest ratio measured idle and with 12 busy processes on 16
# logical CPUs, and the measured ratio is given beside it.
_CONTROL = "cd a;" * 20 + " cat x y z w"
# The deny reasons the floods are checked for (secret_dump_guard's base caps
# and brace caps, env_guard's brace caps).
_DIRS = "changes directory in more ways"
_BRACES = "brace expansion past the limit"
_ENV_BRACES = f"{MAX_BRACE_WORDS} alternatives"


def _timed_hook(guard: str, payload: dict, project: Path):
    start = time.perf_counter()
    result = run_hook(guard, payload, cwd=project)
    return result, time.perf_counter() - start


def _run_in_time(guard: str, payload: dict, project: Path, k: float):
    """The hook result for `payload`, asserted to finish within the bound."""
    control = hook_payload("Bash", cwd=str(project), command=_CONTROL)
    before = _timed_hook(guard, control, project)[1]
    result, elapsed = _timed_hook(guard, payload, project)
    slower = max(before, _timed_hook(guard, control, project)[1])
    bound = max(3.0, k * slower)
    assert elapsed < bound, f"took {elapsed:.2f} s, bound {bound:.2f} s (control {slower:.2f} s)"
    assert result.returncode == 0
    return result


def _assert_verdict(result, reason: str | None) -> None:
    """An allow when `reason` is None, else a deny whose reason holds it."""
    out = hook_output(result)
    if reason is None:
        assert out is None, out["permissionDecisionReason"][:200]
    else:
        assert out is not None and reason in out["permissionDecisionReason"], out


@pytest.mark.parametrize("guard", SHELL_GUARDS)
def test_hook_process_denies_an_over_length_command(guard, hermetic_hook_project):
    payload = hook_payload("Bash", cwd=str(hermetic_hook_project),
                           command=_benign_command(MAX_COMMAND_CHARS + 1))
    result = run_hook(guard, payload, cwd=hermetic_hook_project)
    out = hook_output(result)
    assert result.returncode == 0
    assert out is not None and f"over the {MAX_COMMAND_CHARS} limit" in out["permissionDecisionReason"]


def test_hook_process_denies_an_exponential_brace_pattern_before_the_timeout(hermetic_hook_project):
    """`.e{a,b}` x 21 is under the brace cap and took 5.5 s to expand before
    the alternatives cap, past the 5 s hook timeout. It is denied by that
    cap, in time (the brace family's _K_BRACE)."""
    payload = hook_payload("Glob", cwd=str(hermetic_hook_project), pattern=_pairs(21))
    _assert_verdict(_run_in_time("env_guard.py", payload, hermetic_hook_project, _K_BRACE), _ENV_BRACES)


# ---------------------------------------------------------------------------
# Heredoc scanning stays linear
# ---------------------------------------------------------------------------

def _last_separator_reference(text: str) -> int:
    """The per-prefix scan drop_inert_heredocs used to run once per heredoc
    (hook_utils._last_separator before the separator index), kept as the
    reference the index must reproduce."""
    sep, quote, i, depth = -1, "", 0, 0
    resume: list[tuple[int, str]] = []
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "$" and text[i + 1 : i + 2] == "(":
            resume.append((depth, quote))
            depth, quote, sep, i = 0, "", i + 1, i + 2
            continue
        size, after = hook_utils.shell_step(text, i, quote)
        if not quote and not after:
            if ch == ")":
                if depth:
                    depth -= 1
                elif resume:
                    depth, after = resume.pop()
            elif ch in (";", "&", "|", "`", "\n"):
                sep = i
            elif ch == "(":
                depth, sep = depth + 1, i
        quote, i = after, i + size
    return sep


def test_separator_index_matches_a_scan_of_every_prefix():
    rng = random.Random(318)
    alphabet = "ab <$()\\'\"`;&|\n"
    texts = ['-m "$(cat <<\'EOF\'\nx\nEOF\n)"', 'a "$(b)" c; d', "x\\'y 'z' \"$(", "\\"]
    texts += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40))) for _ in range(2000)]
    for text in texts:
        seps, _ = hook_utils._separator_index(text)
        assert len(seps) == len(text) + 1
        for p in range(len(text) + 1):
            assert seps[p] == _last_separator_reference(text[:p]), (text, p)


# Both guards allow these: they name no .env file and no vault path. K: the
# largest ratio measured was 2.65 (balanced-quote, env_guard, 12 processes).
_HEREDOC_FLOODS = {
    "dense": "<<A\nA\n" * 2730,
    "open-quote": "'" + "<<A\nA\n" * 2729,
    "balanced-quote": "<<A'\nA\n'" * 1820,
}
_K_HEREDOC = 8


@pytest.mark.parametrize("guard", SHELL_GUARDS)
@pytest.mark.parametrize("name", sorted(_HEREDOC_FLOODS))
def test_hook_process_checks_a_heredoc_flood_in_time(guard, name, hermetic_hook_project):
    """Under MAX_COMMAND_CHARS, these took 4-8 s (past the 5 s hook timeout)
    when each heredoc rescanned the text before it."""
    command = _HEREDOC_FLOODS[name]
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(hermetic_hook_project), command=command)
    _assert_verdict(_run_in_time(guard, payload, hermetic_hook_project, _K_HEREDOC), None)


# Brace and backslash floods: a long word whose braces expand to the per-word
# cap, typed or printed by a substitution, with a backslash elsewhere so the
# command is read both ways. Brace expansion has to finish them in time
# without rescanning the word on each step. (command, secret_dump_guard's
# verdict): many-words adds 7680 words to one stage, past MAX_BRACE_STAGE;
# env_guard allows them all. K: the largest ratio measured was 5.48 (typed,
# secret_dump_guard, 12 processes).
_PAD = "x" * 16300
_BRACE_FLOODS = {
    "typed": ("cat a\\b " + _PAD + "{a,b}" * 8, None),
    "printed-only": ("echo a\\b " + _PAD + "{a,b}" * 8, None),
    "substitution": ("echo $(echo " + _PAD + "{a,b}" * 8 + ")", None),
    "substitution-two-readings": ("echo a\\b $(echo " + _PAD + "{a,b}" * 8 + ")", None),
    "live-braces": ("echo a\\b " + "{" * MAX_LIVE_BRACES + "a" * 16000, None),
    "many-words": ("cat a\\b " + " ".join(["w" * 500 + "{a,b}" * 8] * 30), _BRACES),
}
_K_BRACE = 15


@pytest.mark.parametrize("guard", SHELL_GUARDS)
@pytest.mark.parametrize("name", sorted(_BRACE_FLOODS))
def test_hook_process_checks_a_brace_flood_in_time(guard, name, in_repo_vault_project):
    """A vault directory exists, so the expanded words are also resolved
    against it (the costly half). A deny past the brace caps is a finished
    check, and the verdict is the one in the table."""
    command, denied = _BRACE_FLOODS[name]
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=command)
    result = _run_in_time(guard, payload, in_repo_vault_project, _K_BRACE)
    _assert_verdict(result, denied if guard == "secret_dump_guard.py" else None)


def test_a_brace_flood_is_expanded_to_its_last_word_within_the_bound(in_repo_vault_project):
    """Control for the test above: the timed flood really expands. Its last
    alternative names the vault, and the read is denied by name, in time."""
    command = "cat a\\b " + _PAD + "{a,b}" * 7 + "{a,/private_vault}/x"
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=command)
    result = _run_in_time("secret_dump_guard.py", payload, in_repo_vault_project, _K_BRACE)
    _assert_verdict(result, "'cat' against a vault path")


# cd floods: secret_dump_guard finds the directories a command may run in
# once, caps them (MAX_BASES, MAX_BASE_STEPS) and charges each path check
# against them by the components it resolves (MAX_BASE_COST). The deep
# chains are just under the directory cap, where each check walks a long
# path: the cost budget, not the count, has to stop them in time.
# (command, secret_dump_guard's verdict): four-cds-distinct-roots is a read,
# since its roots do not exist and so add the cwd, an ancestor of the vault;
# env_guard allows them all. K: the largest ratio measured was 11.75 (the
# 255-deep budget test below, 12 processes).
_CD_FLOODS = {
    "per-reading": ("cd sub\\x; cat a; " * 900, _DIRS),
    "distinct-chain": ("".join(f"cd d{k}; " for k in range(1500)) + "cat a", _DIRS),
    "up-and-down": ("cd ..; cd a; " * 1200 + "cat f", _DIRS),
    "one-cd-many-paths": ("cd a; cat " + " ".join(f"p{k}" for k in range(2700)), _DIRS),
    "deep-chain-few-paths": ("cd a;" * 255 + " cat x y z w", _DIRS),
    "deep-chain-one-path": ("cd a;" * 255 + " cat x", _DIRS),
    "four-cds-many-roots": ("cd a; cd b; cd c; cd d; find " + "x " * 8000, None),
    "four-cds-distinct-roots": (
        "cd a; cd b; cd c; cd d; grep -r K " + " ".join(f"r{k}" for k in range(2500)),
        "'grep' against a vault path",
    ),
    "absolute-chain": ("".join(f"cd /x{k}; " for k in range(200)) + "cat a b c", None),
}
_K_CD = 30


@pytest.mark.parametrize("guard", SHELL_GUARDS)
@pytest.mark.parametrize("name", sorted(_CD_FLOODS))
def test_hook_process_checks_a_cd_flood_in_time(guard, name, in_repo_vault_project):
    """A vault directory exists, so the reads are resolved against the
    directories. A deny past the base caps is a finished check, and the
    verdict is the one in the table."""
    command, denied = _CD_FLOODS[name]
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=command)
    result = _run_in_time(guard, payload, in_repo_vault_project, _K_CD)
    _assert_verdict(result, denied if guard == "secret_dump_guard.py" else None)


def test_a_cd_flood_is_denied_by_the_base_caps_in_time(in_repo_vault_project):
    """Control for the test above: the per-reading flood is really checked.
    It is denied with the base-cap reason, in time, and its first ten
    repeats, under the caps, are checked and allowed."""
    unit = "cd sub\\x; cat a; "
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=unit * 900)
    _assert_verdict(_run_in_time("secret_dump_guard.py", payload, in_repo_vault_project, _K_CD), _DIRS)
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=unit * 10)
    _assert_verdict(run_hook("secret_dump_guard.py", payload, cwd=in_repo_vault_project), None)


def test_a_deep_cd_chain_is_stopped_by_the_cost_budget_in_time(in_repo_vault_project):
    """Control for the deep-chain floods: the 255-deep chain is under the
    directory cap and is denied by the cost budget, in time; the same reads
    after a 20-deep chain (_CONTROL) are checked and allowed."""
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command="cd a;" * 255 + " cat x y z w")
    _assert_verdict(_run_in_time("secret_dump_guard.py", payload, in_repo_vault_project, _K_CD), "costing over")
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=_CONTROL)
    _assert_verdict(run_hook("secret_dump_guard.py", payload, cwd=in_repo_vault_project), None)


# Redirection floods: every target of a stage is classified as an input or an
# output once. The backslash makes the command read twice. Each took over
# 3 s through the hook before the targets were classified in linear time.
# K: the largest ratio measured was 2.62 (inputs-printed, secret_dump_guard,
# idle).
_REDIRECT_FLOODS = {
    "inputs": "cat " + "<a" * 8000,
    "inputs-two-readings": "cat a\\b " + "<a" * 8000,
    "inputs-printed": "cat a\\b $(echo " + "<a" * 8000 + ")",
    "mixed": "cat a\\b " + "<a >b" * 3200,
}
_K_REDIRECT = 8


@pytest.mark.parametrize("guard", SHELL_GUARDS)
@pytest.mark.parametrize("name", sorted(_REDIRECT_FLOODS))
def test_hook_process_checks_a_redirection_flood_in_time(guard, name, in_repo_vault_project):
    """A vault directory exists, so the targets are resolved against it; no
    target names it, so the flood is allowed."""
    command = _REDIRECT_FLOODS[name]
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=command)
    _assert_verdict(_run_in_time(guard, payload, in_repo_vault_project, _K_REDIRECT), None)


@pytest.mark.parametrize("form", ["cat a\\b {}", "cat a\\b $(echo {})"], ids=["plain", "printed"])
def test_a_redirection_flood_is_checked_to_its_last_target(form, in_repo_vault_project):
    """Control for the test above: the flood is really classified, in the
    stage itself and inside a substitution. With its last target naming the
    vault, the read is denied, in time."""
    command = form.format("<a" * 7980 + " <private_vault/top.json")
    assert len(command) <= MAX_COMMAND_CHARS
    payload = hook_payload("Bash", cwd=str(in_repo_vault_project), command=command)
    result = _run_in_time("secret_dump_guard.py", payload, in_repo_vault_project, _K_REDIRECT)
    _assert_verdict(result, "'cat' against a vault path")


_ENV_NAME = "." + "env"


@pytest.mark.parametrize("words, denied", [(1, False), (600, True)], ids=["short", "over-bound"])
def test_heredoc_after_a_long_command_keeps_its_body_scanned(words, denied, decide, hermetic_hook_project):
    """An inert heredoc body is dropped before the .env check. Past
    hook_utils._MAX_HEREDOC_COMMAND characters of command before `<<`, the
    heredoc counts as not inert, so its body is still checked."""
    command = "cat " + "a " * words + f"<<'EOF'\nsee {_ENV_NAME}\nEOF\n"
    out = decide("env_guard.py", hook_payload("Bash", cwd=str(hermetic_hook_project), command=command))
    assert (out is not None) == denied


# ---------------------------------------------------------------------------
# run_hook fails closed on anything raised
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("exc", [SystemExit(1), KeyboardInterrupt(), RuntimeError("boom")],
                         ids=["SystemExit", "KeyboardInterrupt", "RuntimeError"])
def test_run_hook_denies_whatever_the_check_raises(exc, monkeypatch, capsys):
    def evaluate(_payload):
        raise exc

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook_payload("Read", file_path="src/a.py"))))
    hook_utils.run_hook("test_guard", evaluate, str)  # must not raise
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert type(exc).__name__ in out["permissionDecisionReason"]
    assert "boom" not in out["permissionDecisionReason"]


def test_run_hook_allows_when_the_check_passes(monkeypatch, capsys):
    """Control for the test above: the same call with a passing check."""
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook_payload("Read", file_path="src/a.py"))))
    hook_utils.run_hook("test_guard", lambda _payload: None, str)
    assert capsys.readouterr().out == ""


def test_run_hook_exits_2_when_the_deny_cannot_be_written(monkeypatch):
    """Exit code 2 is the harness's own block signal."""
    def broken_deny(_reason):
        raise OSError("stdout closed")

    monkeypatch.setattr(hook_utils, "deny", broken_deny)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(hook_payload("Read", file_path="src/a.py"))))
    with pytest.raises(SystemExit) as raised:
        hook_utils.run_hook("test_guard", lambda _payload: "target", str)
    assert raised.value.code == 2


# ---------------------------------------------------------------------------
# Hook failure blocks the call (settings.json)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("guard", sorted(_GUARD_TOOLS))
def test_guard_entry_blocks_on_hook_failure(guard):
    """A PreToolUse hook that times out, crashes or cannot start lets the
    call run unless its entry sets onFailure "block" (Claude Code 2.1.295+)."""
    settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    entries = [
        hook for entry in settings["hooks"]["PreToolUse"] for hook in entry["hooks"]
        if hook["command"].rstrip('"').endswith(f"/{guard}")
    ]
    assert len(entries) == 1 and entries[0].get("onFailure") == "block"
