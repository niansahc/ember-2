"""
.claude/hooks/secret_dump_guard.py

PreToolUse hook for Bash|PowerShell -- denies commands that print vault
content through a known whole-file-dump or content-search utility (cat,
gc, grep -r, rg, findstr /s, Select-String -Recurse, ...), or that list or
count vault entries (ls, dir, gci, tree, find, wc), including when the
vault is named in one pipe stage and read in another. Entry names are
record IDs, so a listing is a read. Reads hook JSON from stdin. Returns a
deny decision if the command matches; silent pass-through otherwise.
Read/Grep/Glob are vault_guard.py.

"The vault" is vault_guard.py's definition (by name and by location). A
path argument counts when it names a private_vault directory, or resolves
to a location at or under a vault from any directory the command may run
in (see Base directories below). Flag values (--file=x, if=x, -Path:x)
count as path arguments for both rules.
A recursive search or listing (grep -r, rg, findstr /s, gci -Recurse,
find, tree, ls -R, ...) counts when its root is an ancestor of one,
unless the utility honours
.gitignore (rg, ag) and the vault is the gitignored in-project one. A
non-recursive listing of an ancestor shows only the vault directory's own
name and is allowed.

Command forms walked. The command is parsed by hook_utils.parse_shell (the
ember-2-installer parser, Bash flavor) into pipe stages, Bash brace
expansion is applied to every word, and every stage is reduced to its
effective command before any rule runs:
  - leading `NAME=value` words, `sudo`, `env`, `time`, `nice`, `nohup`,
    `command`, `exec`, `builtin` and shell keywords (`if then do { !` ...)
    are skipped;
  - a command word computed at run time (`$(echo cat)`, a backtick, `$X`,
    `${X:-cat}`, `${X:-/bin/cat}`) may be any command: it is skipped as a
    wrapper would be,
    the words after it are checked, and the stage counts as a reader
    (`$(echo cat) private_vault/a` is denied by name, and by location with
    a configured vault);
  - the bodies of `$(...)`, backticks, `<(...)` / `>(...)` (not inside
    single quotes), the command string of `bash|sh|zsh|dash|ksh|fish|
    csh|tcsh -c`, `pwsh|powershell [-Command]`, `cmd /c|/k|/r`, `eval` and
    `wsl [flags] [--|-e] CMD`, and a here-string a POSIX shell reads as
    commands (`bash <<< 'cmd'`; not `bash install.sh <<< text`, where it is
    the script's input) are parsed as command lines of their own, to a
    nesting depth of 8 (deeper is denied, with a reason that names the
    limit);
  - the words of a substitution are also operands of the stage that holds
    it, since its output becomes words of that command: `cat $(echo
    private_vault/a.json)` is a read of the vault, though the body only
    echoes. So is the operand of a ${NAME<op>WORD} expansion (`cat
    ${X:-private_vault/a}`), and the substitutions inside one are walked;
  - $'...' (escapes decoded: `$'private_vaul\\x74'`) and $"..." are quotes;
    a backtick body ends at the first unescaped backtick, so a `#` inside
    it ends there and `\\`...\\`` nests; the `)` of a `case` pattern does not
    close the `$(...)` around it, but an `esac` just before a `)` (`;;
    esac)`) ends the case first; digits right before `<` or `>` (`2>`) are
    the redirection's file descriptor, not a word;
  - parentheses start a new segment, so `echo (gc x)` exposes `gc`;
  - a backslash is an escape as in Bash: before any character outside
    quotes (`private_vau\\lt` is `private_vault`), before $ ` " \\ inside
    double quotes. PowerShell and cmd read a backslash as a path separator
    whatever follows, so a command holding one is parsed both ways and
    denied if either reading is. A word that held an escape is not taken
    for a missing search root in the Bash reading: the other reading has it
    as the path it spells (`rg KEY C:\\x\\src`);
  - a quote left open runs to the end of the command, and the words before
    it are read (`cat private_vault/x '`);
  - brace expansion ({a,b}, nested lists, {1..3} and {a..e} ranges) makes
    `cat private_{vault,x}/f` name the vault. Past a cap (MAX_BRACE_WORDS
    words from one word, MAX_BRACE_STAGE added in one stage,
    MAX_BRACE_STEPS steps, MAX_LIVE_BRACES braces in one word, all in
    hook_utils.py) nothing is expanded and the command is denied with a
    reason that names the limit, unless the stage only prints or tests its
    words and ends its pipeline.
Name rule. A stage that names a vault path is denied whatever its utility
(`python private_vault/x.py` too); echo/printf/test/[/[[/Test-Path/
Write-Output/Write-Host/mkdir are checked for redirection targets only
(`echo x > private_vault/y`), and cd only adds base directories. The
pattern operand of a content search is text, not a path, and is exempt
(`rg private_vault src`). A wildcard names a vault only when it carries the
literal text "vault" (`*vault*`); `priv*` is caught by location when a
vault directory exists. The command word counts too: running a file under
a vault (`./private_vault/run.sh`) is denied.
Heredocs (hook_utils.literal_heredocs). A body behind a quoted delimiter is
dropped only when its receiver stores it: `tee` to a file, `git ... -F -`,
`gh ... --body-file -`, alone in its pipeline, and the `cat` of a
`-m "$(cat <<'EOF' ...)"` message. A bare top-level `cat` prints its body,
so the body is scanned as commands, as is a body fed to any other receiver
(a shell, an interpreter incl. versioned `python3.12`, `sqlite3`, `xargs`, a
pipe). Behind a bare delimiter the body is scanned, and its `$(...)` run.
Value-taking flags (`rg -C 2`, `rg -g '*.py'`, `gci -Depth 3`) are parsed
so their values are not mistaken for the pattern or a search root. A root
that does not exist on disk adds the cwd as a root (grep/rg family). The
pattern and the roots come from the stage's own words: the words its
substitutions print and its ${...} operands are roots of their own (`grep
-r KEY $(echo ..)`), never the pattern or a missing root (`grep -rn
"${PAT:-TODO}" src` searches src), and a redirection target is not a root.

Base directories. Every path is resolved against every directory the
command may run in: the payload cwd, and each directory reached by
applying some of its cd, pushd and Set-Location targets (from any
reading, nested command line, substitution or subshell), each at most as
often as it appears, in any order. Nothing removes one, so a cd in a
subshell, a substitution or a background job, `cd -` and popd hide no
read, and a read before a cd is checked against its target too. A target
known only at run time (`cd $X`, `cd $(...)`, `cd -`, a bare pushd, a
popd past the directories the command pushed) leaves the working directory
unknown: a read or listing in the command that takes a relative path, a
listing of the cwd included, is denied, and an absolute path is checked as
usual. Past MAX_BASES directories, MAX_BASE_STEPS cd moves tried, or
MAX_BASE_CHECKS path checks against directories other than the cwd, the
command is denied with a reason that names the limits.

.env is NOT handled here. env_guard.py owns .env for every tool (Read,
Grep, Glob, Bash, PowerShell) and denies any command that names a .env
file, whatever the utility. This hook used to substring-match ".env",
which both missed most readers and wrongly denied `cat .env.example`.

This is PREVENTION of known command forms, not redaction, and it is not
a guarantee (issue #188).

Threat model. These guards prevent accidental exposure by an agent: a tool
call that would put vault content or entry names into the transcript by
mistake, in a known form. They are pattern checks, not a sandbox, and do not
defend against deliberate evasion (a path built at runtime, a script or
encoding, a program that opens the file itself).

Claude Code's hook system has no mechanism to redact or replace tool
output after a command runs: PostToolUse hooks receive tool_response but
their only return-value fields are systemMessage/additionalContext/
terminalSequence -- there is no field to modify what the model already
saw, and the docs state plainly that "PostToolUse hooks can't undo
actions since the tool has already executed." PreToolUse is the only
stage with any leverage, and it can only pattern-match the command
string about to run -- it has no visibility into what that command's
output will actually be. So this hook recognizes the "dump, search, or
list a vault path" family and nothing else. A command written a
different way -- a Python one-liner, a different utility, base64, a script, a path
built at runtime ($VAR, %VAR%), a flag value taken for a path or missed
as one -- is not caught: the space of "ways to print a file's content" in a
shell is unbounded, and claiming to catch all of it would be worse than
admitting this only raises the bar for common forms.

Comments. A `#` that starts a word, outside quotes, comments out the rest of
its line, as in both shells; the lines after it are still read.
"""

import os
import re
import shlex

# Same directory; Python puts it on sys.path when this file runs as a script.
from hook_utils import (
    MAX_BRACE_STAGE,
    MAX_BRACE_STEPS,
    MAX_BRACE_WORDS,
    MAX_DEPTH,
    MAX_LIVE_BRACES,
    BraceOverflow,
    NestingLimit,
    absolute_path,
    command_name,
    expand_braces,
    literal_heredocs,
    output_words,
    parse_shell,
    pipelines,
    run_hook,
)

# Content-reading utilities, lowercase (PowerShell and Windows executables
# are case-insensitive): whole-file dumps, plus content searches, which
# print matching lines and recurse with -r / /s / -Recurse. Deliberately
# narrow -- see module docstring.
_READ_UTILITIES = frozenset({
    # whole-file dumps
    "cat",
    "type",
    "more",
    "less",
    "head",
    "tail",
    "xxd",
    "hexdump",
    "od",
    "strings",
    "get-content",
    "gc",
    # content searches
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "ack",
    "findstr",
    "select-string",
    "sls",
})

# Listing and counting utilities: their output is vault entry names (record
# IDs) or a count of them. Denied when they name a vault, or when they
# recurse from an ancestor of one (see _recursive_roots).
_LIST_UTILITIES = frozenset({
    "ls",
    "dir",
    "gci",
    "get-childitem",
    "tree",
    "find",
    "wc",
})

# Directory changes (see _moves). pushd and Push-Location also push the
# directory they leave; popd and Pop-Location return to a pushed one.
_CD = frozenset({"cd", "chdir", "pushd", "set-location", "sl", "push-location"})
_PUSHD = frozenset({"pushd", "push-location"})
_POPD = frozenset({"popd", "pop-location"})
# A pushd/popd stack index (+1, -2).
_STACK_INDEX = re.compile(r"[+-][0-9]+")
# A path that names the same place from any directory: /x, \x, ~, C:/x
# (C:x is relative to that drive's current directory).
_ABSOLUTE = re.compile(r"[/\\~]|[A-Za-z]:[/\\]")

# The directories one command may run in (_bases). Past any of these caps
# the command is denied: path checks multiply by the directories, and each
# resolution can cost up to a millisecond (realpath).
MAX_BASES = 256  # directories found
MAX_BASE_STEPS = 16384  # cd moves tried while finding them
MAX_BASE_CHECKS = 1024  # path resolutions against directories other than the cwd

# Commands that print or test their operands without reading them: only a
# redirection target on such a stage can name a vault.
_REDIRECT_ONLY = frozenset({
    "echo", "printf", "test", "[", "[[", "test-path", "write-output", "write-host", "mkdir",
})

# Words skipped in command position. Wrappers map to the flags that take a
# value; keywords open a block and run nothing themselves.
_WRAPPERS = {
    "time": frozenset(),
    "nohup": frozenset(),
    "command": frozenset(),
    "exec": frozenset(),
    "builtin": frozenset(),
    "nice": frozenset({"-n"}),
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-r", "-t", "-T", "-U"}),
    "env": frozenset({"-u", "-C", "-S"}),
}
_KEYWORDS = frozenset({"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "{", "}", "!"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
_XARGS_VALUE = frozenset({"-n", "-P", "-I", "-L", "-s", "-d", "-E", "-a"})

# Nested command lines (see _nested).
_POSIX_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
_PS_SHELLS = frozenset({"pwsh", "powershell"})
# pwsh/powershell flags that take the next word as a value.
_PS_SHELL_VALUE = frozenset({
    "executionpolicy", "ep", "windowstyle", "w", "outputformat", "o", "inputformat", "in",
    "configurationname", "config", "workingdirectory", "wd", "settingsfile", "version", "v",
})
# wsl flags that take the next word as a value; `--` and -e/--exec end the flags.
_WSL_VALUE = frozenset({"-d", "--distribution", "-u", "--user", "--cd", "--shell-type"})
_SHELL_C_FLAG = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")


class _NestedTooDeep(str):
    """The match reported when a command nests past hook_utils.MAX_DEPTH. A
    type of its own: a command word that reads "nested command" is an
    ordinary match."""


_NESTED = _NestedTooDeep("nested command")

# The match for a stage whose command is known only at run time ($(...),
# `...`, $VAR, ${...}) and for a command word with no text: it may be any
# reader, so it is never an empty (allowing) match.
_COMPUTED = "a command computed at run time"


class _DirsTooMany(str):
    """The match reported when the directories a command may run in are past
    MAX_BASES, MAX_BASE_STEPS or MAX_BASE_CHECKS. A type of its own, as
    _NestedTooDeep."""


_DIRS = _DirsTooMany("directory changes")


class _UnknownDir(str):
    """The match reported when a cd target is known only at run time and a
    read or listing in the command takes a relative path (see _moves)."""


_UNRESOLVED = _UnknownDir("an unresolved working directory")


class _TooManyDirs(Exception):
    """The directories a command may run in are past a cap."""

# Recursion, per utility family. Content searches that always recurse:
_ALWAYS_RECURSIVE = frozenset({"rg", "ag", "ack"})
# ...and those that honour .gitignore unless told not to (-u, --no-ignore).
_GITIGNORE_AWARE = frozenset({"rg", "ag"})
_GREP = frozenset({"grep", "egrep", "fgrep"})
_LISTERS = frozenset({"get-childitem", "gci", "ls", "dir"})
# PowerShell accepts any unambiguous prefix of -Recurse.
_PS_RECURSE = frozenset({"-r", "-re", "-rec", "-recu", "-recur", "-recurs", "-recurse", "--recursive"})
_GREP_RECURSE_RE = re.compile(r"-[a-zA-Z]*[rR][a-zA-Z]*|--(?:dereference-)?recursive|--directories=recurse")
# cmd-style switches (/s, /i, /c:text); a path like /c/x has a second slash.
_SWITCH_RE = re.compile(r"/[a-z]+(?::.*)?", re.IGNORECASE)

# Value-taking flags of the content searchers: the next word is the flag's
# value, not a pattern or a root. (short letters, long names)
_SEARCH_VALUE_FLAGS = {
    "grep": ("ABCmefdD", frozenset({
        "after-context", "before-context", "context", "max-count", "regexp", "file", "directories",
        "devices", "include", "exclude", "exclude-dir", "binary-files", "label",
    })),
    "rg": ("ABCmgtTjefdMEr", frozenset({
        "after-context", "before-context", "context", "max-count", "glob", "iglob", "type", "type-not",
        "type-add", "threads", "regexp", "file", "max-depth", "maxdepth", "replace", "ignore-file",
        "max-filesize", "max-columns", "encoding", "sort", "sortr", "path-separator", "pre", "pre-glob",
        "engine",
    })),
    "ag": ("ABCmgGpW", frozenset({
        "after-context", "before-context", "context", "max-count", "depth", "ignore", "file-search-regex",
        "path-to-ignore", "ignore-dir", "ignore-file", "type",
    })),
}
# PowerShell parameters that take a value, as (name, shortest abbreviation).
_LISTER_VALUES = (("depth", 3), ("include", 3), ("exclude", 2), ("filter", 2))
_SELECT_VALUES = (
    ("pattern", 4), ("path", 4), ("literalpath", 1), ("include", 3), ("exclude", 2), ("context", 2),
    ("encoding", 2),
)
_TREE_VALUE = frozenset({"-L", "-P", "-I", "-o", "-H", "--filelimit", "--charset"})


class _Token(str):
    """A stage word, with the parsed hook_utils.Word it came from (`word`;
    None for a word a substitution prints): the rules read its text, the
    adapter its source and its escapes."""

    word = None


class _Redir(_Token):
    """A word that is the target of a redirection (`> x`, `< x`)."""


def _token(text: str, word, cls=_Token) -> _Token:
    token = cls(text)
    token.word = word
    return token


def _source(token: str) -> str:
    """What a nested shell receives for `token`: the word as written, with
    its substitutions as $(body), unless brace expansion changed it."""
    word = getattr(token, "word", None)
    return word.src if word is not None and token == word.text else token


def _escaped(token: str) -> bool:
    """`token` held a Bash backslash escape (`C:\\x` read as `C:x`). The
    reading with every backslash a separator has the same word as a path,
    so this one is not taken for a missing search root (_recursive_roots)."""
    word = getattr(token, "word", None)
    return word is not None and word.escaped


# ---------------------------------------------------------------------------
# Parsing: hook_utils.parse_shell, then wrappers and nested shells
# ---------------------------------------------------------------------------

class _BraceTooBig(str):
    """The match reported when a brace expansion is past the caps (see
    _stage_words). A type of its own, as _NestedTooDeep."""


_BRACES = _BraceTooBig("brace expansion")


class _TooManyWords(Exception):
    """A stage whose brace expansion is past the caps cannot be checked."""


# Splits a printed word into loose pieces as well (`$(echo a,private_vault/x)`,
# `--file=private_vault/x`): over-reading only adds candidates.
_LOOSE = re.compile("[\\s\"'`;|&<>(){}=,$]+")


def _spread(words: list, bash: bool, cls=_Token) -> tuple:
    """(tokens, overflowed) for a list of parsed words after Bash brace
    expansion; past a cap the words stay as written. A word with a
    substitution is never empty: the substitution is its value."""
    if bash:
        try:
            expanded = [
                _token(text, w, cls)
                for w in words
                for text in (expand_braces(w.text, w.live) or ([""] if w.subs else []))
            ]
            return expanded, False
        except BraceOverflow:
            pass
    return [_token(w.text, w, cls) for w in words], bash


def _printed(words: list, level: int, literal, bash: bool) -> tuple:
    """(words, overflowed): what the substitutions in `words` print, which
    become words of the stage that holds them, brace-expanded within
    MAX_BRACE_STAGE added words, and the operands of their ${...}
    expansions (`cat ${X:-private_vault/a}`)."""
    budget = [MAX_BRACE_STAGE]
    out: list = []
    over = False
    for w in words:
        out.extend(w.params)
        for inner in w.subs:
            try:
                found = output_words(inner, level + 1, literal, budget if bash else None)
            except BraceOverflow:
                over = True
                found = output_words(inner, level + 1, literal)
            out.extend(found)
    loose = [piece for word in out for piece in _LOOSE.split(word) if piece and piece != word]
    return out + loose, over


def _stage_words(stage, level: int, literal, bash: bool) -> tuple:
    """(tokens, overflowed) for one parsed stage: the words after brace
    expansion, the redirection targets (_Redir), then the words its
    substitutions print. `overflowed`: the words are past a brace cap and
    stay as written. A redirection target past a cap raises _TooManyWords:
    it is a file name no rule can skip."""
    words, words_over = _spread(stage.words, bash)
    redirs, redirs_over = _spread(stage.redirs, bash, _Redir)
    added_redirs = len(redirs) - len(stage.redirs)
    if redirs_over or (added_redirs and len(words) - len(stage.words) + added_redirs > MAX_BRACE_STAGE):
        raise _TooManyWords
    if len(words) - len(stage.words) > MAX_BRACE_STAGE:
        words, words_over = [_token(w.text, w) for w in stage.words], True
    printed, printed_over = _printed((*stage.words, *stage.redirs), level, literal, bash)
    return [*words, *redirs, *printed], words_over or printed_over


def _computed(token: str) -> bool:
    """A command word whose name is known only at run time: its last path
    component, as written (substitutions as $(body)), holds a substitution
    or a parameter expansion. `$D/ls` is still `ls`; `$(echo cat)`,
    `c$(echo at)`, `$X`, `${X:-cat}` and `${X:-/bin/cat}` (last component
    `cat}`) are computed."""
    word = getattr(token, "word", None)
    if word is None or not (word.subs or word.params or "$" in word.text):
        return False
    name = command_name(word.src)
    return "$" in name or "`" in name or ")" in name or "}" in name


def _core(tokens: list[str]) -> tuple[list[str], bool, bool]:
    """(core, via_xargs, computed): the stage's effective command and
    arguments. Leading assignments, shell keywords and wrappers (sudo, env,
    time, nice, nohup, ...) are skipped, and for `xargs [flags] cmd` the
    command xargs runs (`via_xargs`: its operands arrive on stdin). A
    command word computed at run time (_computed) may be any command, a
    reader or a wrapper, so it is skipped as a wrapper would be and the
    stage is reported `computed`; with nothing after it, it stays the
    command word."""
    i, n = 0, len(tokens)
    computed = False
    while i < n:
        word = tokens[i]
        name = command_name(word)
        if _ASSIGNMENT.match(word) or name in _KEYWORDS:
            i += 1
        elif _computed(word):
            computed = True
            i += 1
        elif name in _WRAPPERS:
            i += 1
            while i < n and tokens[i].startswith("-") and len(tokens[i]) > 1:
                i += 2 if tokens[i] in _WRAPPERS[name] else 1
        else:
            break
    if computed and i >= n:
        i = n - 1
    core = tokens[i:]
    if core and command_name(core[0]) == "xargs":
        j = 1
        while j < len(core) and core[j].startswith("-"):
            j += 2 if core[j] in _XARGS_VALUE else 1
        if core[j:]:
            return core[j:], True, computed
    return core, False, computed


def _nested(core: list[str]) -> str | None:
    """The command line a shell stage runs: `bash|fish|csh -c STR`, `pwsh
    [-Command] STR`, `cmd /c|/k|/r STR`, `eval STR`, `wsl [flags] [--|-e] CMD`."""
    name, rest = command_name(core[0]), core[1:]
    if name in _POSIX_SHELLS:
        for k, word in enumerate(rest):
            if _SHELL_C_FLAG.fullmatch(word):
                k += 1
                # Options may follow -c; a lone `--` ends them.
                while k < len(rest) and rest[k][:1] in ("-", "+") and len(rest[k]) > 1:
                    flag = rest[k]
                    k += 1
                    if flag == "--":
                        break
                    k += flag in ("-o", "+o", "-O", "+O")
                return rest[k] if k < len(rest) else None
    elif name == "eval":
        return " ".join(rest) or None
    elif name == "wsl":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            flag = rest[k]
            k += 1
            if flag in ("--", "-e", "--exec"):
                break
            k += flag in _WSL_VALUE
        return shlex.join(rest[k:]) or None
    elif name == "cmd":
        for k, word in enumerate(rest):
            if word.lower() in ("/c", "/k", "/r"):
                return " ".join(rest[k + 1 :]) or None
    elif name in _PS_SHELLS:
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            flag = rest[k][1:].lower().split(":", 1)[0]
            k += 1
            if flag and "command".startswith(flag):
                break
            if flag in _PS_SHELL_VALUE:
                k += 1
            elif flag and ("file".startswith(flag) or "encodedcommand".startswith(flag)):
                return None  # a script or an encoded blob, not a command line
        return " ".join(rest[k:]) or None
    return None


class _Scope:
    """A command line run by a nested shell (a heredoc body, a here-string,
    `bash -c STR`, ...): its readings (see _pipelines). Every reading is
    checked, and its cd moves count for the whole command (_moves)."""

    __slots__ = ("readings",)

    def __init__(self, readings):
        self.readings = readings


def _reads_commands(core: list[str]) -> bool:
    """A POSIX shell stage that may read commands from stdin: no script file
    among its own words after its options (`bash`, `bash -x`), a script
    word known only at run time, or -s, or -c (its command string may run a
    shell that reads stdin). Given a script file (`bash install.sh`), stdin
    is the script's input."""
    rest = [t for t in core[1:] if type(t) is _Token]
    k = 0
    while k < len(rest):
        flag = rest[k]
        if flag in ("-", "--"):
            k += 1
            break
        if len(flag) < 2 or flag[0] not in "-+":
            break
        if flag.startswith("--"):
            k += 2 if flag in ("--rcfile", "--init-file") else 1
            continue
        if "c" in flag[1:] or "s" in flag[1:]:
            return True
        # -o OPTION, +O OPTION, -eo pipefail: the next word is the value.
        k += 2 if flag[-1] in "oO" else 1
    return k >= len(rest) or _run_time(rest[k])


def _script_pipelines(script, depth: int, literal) -> list:
    """The items of one parsed reading: its pipelines, each a list of
    (tokens, via_xargs, computed) stages, then the pipelines of its
    substitutions, and a _Scope for each heredoc body a command reads, each
    here-string a shell runs, and each nested shell command line. Raises
    _TooManyWords when a stage that reads, lists, or feeds the next stage
    has words past a brace cap."""
    outer: list = []
    inner: list = []
    for pipeline in pipelines(script):
        stages = []
        for k, st in enumerate(pipeline):
            tokens, overflowed = _stage_words(st, depth, literal, script.bash)
            core, via_xargs, computed = _core(tokens)
            # Only a print or test command that ends its pipeline may keep
            # words past a cap: they reach no reader.
            if overflowed and (not core or command_name(core[0]) not in _REDIRECT_ONLY or k < len(pipeline) - 1):
                raise _TooManyWords
            if core:
                stages.append((core, via_xargs, computed))
            for sub in [s for w in (*st.words, *st.redirs) for s in w.subs] + [s for h in st.heredocs for s in h.subs]:
                inner.extend(_script_pipelines(sub, depth + 1, literal))
            for heredoc in st.heredocs:
                if heredoc not in literal:
                    # A body a command reads or runs is a command line of its own.
                    inner.append(_Scope(_pipelines(heredoc.body, depth + 1)))
            if core and (computed or (command_name(core[0]) in _POSIX_SHELLS and _reads_commands(core))):
                # A shell runs its here-string as a script (bash <<< 'cmd').
                for w in st.herestrings:
                    inner.append(_Scope(_pipelines(w.src, depth + 1)))
        for core, _, _ in stages:
            line = _nested([_source(t) for t in core])
            if line:
                inner.append(_Scope(_pipelines(line, depth + 1)))
        if stages:
            outer.append(stages)
    return outer + inner


def _pipelines(command: str, depth: int = 0) -> list:
    """The readings of `command`, each a list of items (_script_pipelines).
    A command holding a backslash is read twice, as Bash reads it (an
    escape) and with every backslash a path separator (PowerShell, cmd).
    Each reading's cd moves are combined on their own (_bases)."""
    if depth > MAX_DEPTH:
        raise NestingLimit
    command = command.replace("\r\n", "\n")
    out: list = []
    for backslash_literal in ((False, True) if "\\" in command else (False,)):
        script = parse_shell(command, "bash", depth, backslash_literal)
        out.append(_script_pipelines(script, depth, literal_heredocs(script)))
    return out


def _flatten(readings) -> list:
    """Every pipeline of every reading, nested command lines included."""
    out: list = []

    def walk(items):
        for item in items:
            if isinstance(item, _Scope):
                for reading in item.readings:
                    walk(reading)
            else:
                out.append(item)

    for reading in readings:
        walk(reading)
    return out


# ---------------------------------------------------------------------------
# Base directories: every directory the command may run in
# ---------------------------------------------------------------------------

def _run_time(token) -> bool:
    """A word whose value is known only at run time: it holds a substitution
    or a parameter expansion (`$X`, `$(pwd)`, `${D:-x}`)."""
    word = getattr(token, "word", None)
    return word is not None and bool(word.subs or word.params or "$" in word.text)


def _cd_targets(core: list[str]) -> tuple[list[str], bool]:
    """(targets, unknown) for a cd, pushd or Set-Location stage: the
    directories it may move to, as written, and whether it may move to one
    the check cannot know. Only its own operand words count: not a
    redirection target (`cd x 2>/dev/null`), a word a substitution prints
    or a flag (`-P`, `-Path`), though `-Path:x` gives x. A word known only
    at run time (`$X`, `$(...)`), `-` and `+` (the previous and the next
    directory) and a stack index (`pushd +1`) are unknown. With no operand,
    cd goes home, bash pushd swaps the top two directories (unknown) and
    Push-Location stays where it is."""
    name = command_name(core[0])
    targets: list[str] = []
    unknown = False
    operands = 0
    after_dashes = False
    for word in (t for t in core[1:] if type(t) is _Token):
        if word == "--" and not after_dashes:
            after_dashes = True
        elif _run_time(word) or word in ("-", "+") or _STACK_INDEX.fullmatch(word):
            operands += 1
            unknown = True
        elif word.startswith("-") and not after_dashes:
            targets.extend(c for c in _path_candidates(word) if c)
        else:
            operands += 1
            if word:
                targets.append(word)
    if not operands and not targets:
        if name == "pushd":
            unknown = True
        elif name not in _PUSHD:
            targets.append("~")
    return targets, unknown


def _moves(readings) -> tuple[list[list[str]], bool]:
    """(targets, unknown): for each reading, the cd targets found anywhere in
    it (nested command lines, substitutions and subshells included), and
    whether any reading may move to a directory the check cannot know (see
    _cd_targets). A popd past the directories pushed before it in its
    reading, or given an argument, is unknown too: it returns to one from
    before the command. A stage whose command word is a word a substitution
    prints (`x=$(cd ..)`) is no cd: that cd runs in the substitution, which
    is walked as a pipeline of its own."""
    per_reading: list[list[str]] = []
    unknown = False
    for reading in readings:
        targets: list[str] = []
        pushed = 0

        def walk(items):
            nonlocal unknown, pushed
            for item in items:
                if isinstance(item, _Scope):
                    for nested in item.readings:
                        walk(nested)
                    continue
                for core, _, _ in item:
                    if type(core[0]) is not _Token:
                        continue
                    name = command_name(core[0])
                    if name in _POPD:
                        if pushed and not any(type(t) is _Token for t in core[1:]):
                            pushed -= 1
                        else:
                            unknown = True
                    elif name in _CD:
                        found, unsure = _cd_targets(core)
                        targets.extend(found)
                        unknown = unknown or unsure
                        pushed += name in _PUSHD

        walk(reading)
        per_reading.append(targets)
    return per_reading, unknown


def _combinations(start: str, targets: list[str], found: dict, budget: list) -> None:
    """Add to `found` (an ordered set) every directory reached from `start`
    by applying some of `targets`, each at most as often as it appears, in
    any order: a cd in a subshell, a substitution, a background job or a
    branch may not run, and one in a function may run after a later one.
    `budget` is [moves left]. Raises _TooManyDirs past MAX_BASES
    directories or when the moves run out."""
    counts: dict[str, int] = {}
    for target in targets:
        counts[target] = counts.get(target, 0) + 1
    names = list(counts)
    # An absolute target ends in the same place however often it runs.
    limits = [1 if _ABSOLUTE.match(t) else counts[t] for t in names]
    first = (start, (0,) * len(names))
    seen = {first}
    frontier = [first]
    while frontier:
        following = []
        for path, used in frontier:
            for k, target in enumerate(names):
                if used[k] == limits[k]:
                    continue
                budget[0] -= 1
                if budget[0] < 0:
                    raise _TooManyDirs
                state = (absolute_path(target, path), used[:k] + (used[k] + 1,) + used[k + 1 :])
                if state in seen:
                    continue
                seen.add(state)
                following.append(state)
                if state[0] not in found:
                    found[state[0]] = None
                    if len(found) > MAX_BASES:
                        raise _TooManyDirs
        frontier = following


def _bases(per_reading: list[list[str]], start: str) -> list[str]:
    """The directories the command may run in: the cwd, and for each reading
    every combination of its cd targets (_combinations). Raises
    _TooManyDirs past the caps."""
    found = {start: None}
    budget = [MAX_BASE_STEPS]
    done: list = []
    for targets in per_reading:
        if targets and targets not in done:
            done.append(targets)
            _combinations(start, targets, found, budget)
    return list(found)


def _relative_reads(paths: list[str], direct, base: str) -> bool:
    """`paths` or `direct` read or list a path that depends on the working
    directory: a relative operand, a listing of the cwd, or a recursive
    search or listing with a relative root (its default `.` included)."""
    if any(not _ABSOLUTE.match(p) for p in paths):
        return True
    for tokens, utility in direct:
        if _lists_cwd(tokens, utility):
            return True
        roots = _recursive_roots(tokens, utility, base)
        if roots and any(not _ABSOLUTE.match(r) for r in roots):
            return True
    return False


# ---------------------------------------------------------------------------
# Operands
# ---------------------------------------------------------------------------

def _ps_value_flag(token: str, table) -> str | None:
    """The PowerShell parameter in `table` that `token` abbreviates, or None.
    PowerShell accepts any unambiguous prefix (-Dep, -Incl)."""
    if not token.startswith("-") or token.startswith("--") or len(token) < 2:
        return None
    word = token[1:].split(":", 1)[0].lower()
    return next((name for name, least in table if len(word) >= least and name.startswith(word)), None)


def _search_family(utility: str) -> str | None:
    if utility in _GREP:
        return "grep"
    if utility == "rg":
        return "rg"
    return "ag" if utility in ("ag", "ack") else None


def _parse_search(tokens: list[str], utility: str) -> tuple[list[int], set[int]]:
    """For grep/rg/ag/ack: the indices of the positional words (not flags,
    not flag values) and of the words that are pattern text -- the value of
    -e/--regexp, or the first positional when no flag supplies the pattern.
    A short cluster takes the value of its first value letter: `-A 2`,
    `-rnA 2`, `-A2`."""
    short, long_names = _SEARCH_VALUE_FLAGS[_search_family(utility)]
    positional: list[int] = []
    pattern: set[int] = set()
    explicit = False
    i, n = 1, len(tokens)
    while i < n:
        word = tokens[i]
        i += 1
        if word == "--":
            positional.extend(range(i, n))
            break
        if word.startswith("--"):
            name, eq, _ = word[2:].partition("=")
            if name in ("regexp", "file", "files"):
                explicit = True
            if name == "regexp" and eq:
                pattern.add(i - 1)
            if name in long_names and not eq and i < n:
                if name == "regexp":
                    pattern.add(i)
                i += 1
        elif word.startswith("-") and len(word) > 1:
            for k, letter in enumerate(word[1:], 2):
                if letter not in short:
                    continue
                explicit = explicit or letter in "ef"
                attached = k < len(word)
                if letter == "e":
                    pattern.add(i - 1 if attached else i)
                if not attached and i < n:
                    i += 1
                break
        else:
            positional.append(i - 1)
    if not explicit and positional:
        pattern.add(positional[0])
    return positional, pattern


def _pattern_indices(tokens: list[str], utility: str) -> set[int]:
    """Indices of the words of a content search that are pattern text. A
    pattern is not a path (`rg private_vault src` searches src for a word)."""
    if _search_family(utility):
        return _parse_search(tokens, utility)[1]
    if utility == "findstr":
        found = {i for i, t in enumerate(tokens) if i and t.lower().startswith("/c:")}
        explicit = found or any(t.lower().startswith("/g:") for t in tokens[1:])
        first = next((i for i, t in enumerate(tokens) if i and not t.startswith("-") and not _SWITCH_RE.fullmatch(t)), None)
        return found if explicit or first is None else {first}
    if utility in ("select-string", "sls"):
        pattern: set[int] = set()
        positional: list[int] = []
        explicit = False
        i = 1
        while i < len(tokens):
            word = tokens[i]
            i += 1
            name = _ps_value_flag(word, _SELECT_VALUES)
            if name:
                if name == "pattern":
                    explicit = True
                    pattern.add(i - 1 if ":" in word else i)
                if ":" not in word:
                    i += 1
            elif not word.startswith("-"):
                positional.append(i - 1)
        if not explicit and positional:
            pattern.add(positional[0])
        return pattern
    return set()


def _operands(tokens: list[str], utility: str = "") -> list[str]:
    """Positional arguments: not flags, not flag values, not cmd-style
    switches."""
    out: list[str] = []
    skip = False
    for token in tokens[1:]:
        if skip:
            skip = False
        elif token.startswith("-"):
            if utility == "tree":
                skip = token in _TREE_VALUE
            elif utility in _LISTERS:
                skip = ":" not in token and _ps_value_flag(token, _LISTER_VALUES) is not None
        elif not _SWITCH_RE.fullmatch(token):
            out.append(token)
    return out


def _path_candidates(token: str) -> list[str]:
    """`token`, plus the value of `--flag=value`, `if=value` and PowerShell
    `-Param:value`. Bare flags are not paths."""
    candidates = [] if token.startswith("-") else [token]
    if "=" in token:
        candidates.append(token.split("=", 1)[1])
    if token.startswith("-") and ":" in token:
        candidates.append(token.split(":", 1)[1])
    return [c for c in candidates if c]


def _name_args(tokens: list[str], utility: str, full: bool) -> tuple[list[str], list[str]]:
    """The path candidates and the flag words of a stage, for the name rule.
    A print or test command (echo, Test-Path, ...) contributes only its
    redirection targets unless `full`; a content search's pattern text
    contributes nothing."""
    if utility in _REDIRECT_ONLY and not full:
        return [t for t in tokens[1:] if isinstance(t, _Redir)], []
    skip = _pattern_indices(tokens, utility)
    args = [t for i, t in enumerate(tokens) if i and i not in skip]
    return [c for t in args for c in _path_candidates(t)], [t for t in args if t.startswith("-")]


# ---------------------------------------------------------------------------
# Recursion
# ---------------------------------------------------------------------------

def _recursive_roots(tokens: list[str], utility: str, base: str) -> list[str] | None:
    """Directories a recursive content search or listing in this stage
    walks, or None when the stage does not recurse. Flag values are not
    roots (`rg -C 2 KEY`, `gci -Recurse -Depth 3`). For grep/rg/ag/ack, a
    root that does not exist on disk may be a flag value this parse missed,
    so the cwd is searched as well. The roots and the pattern are read from
    the stage's own words: a redirection target is not a root, and the
    words its substitutions print and its ${...} operands are roots of
    their own (`grep -r KEY $(echo ..)`), never the pattern and never a
    missing root (`grep -rn "${PAT:-TODO}" src` searches src)."""
    own = [tokens[0], *(t for t in tokens[1:] if type(t) is _Token)]
    printed = [t for t in tokens[1:] if type(t) is str]
    flags = [t for t in tokens[1:] if t.startswith("-")]
    if utility in _ALWAYS_RECURSIVE or (
        utility in _GREP and any(_GREP_RECURSE_RE.fullmatch(f) for f in flags)
    ):
        positional, pattern = _parse_search(own, utility)
        roots = [own[i] for i in positional if i not in pattern] or ["."]
        if any(
            not _escaped(r) and not set("*?[") & set(r) and not os.path.exists(absolute_path(r, base))
            for r in roots
        ):
            roots.append(".")
        return roots + printed
    plain = _operands(own, utility)
    if utility == "tree":
        return (plain or ["."]) + printed
    if utility == "find":
        roots = []
        for t in own[1:]:
            if t.startswith(("-", "(", "!")):
                break
            roots.append(t)
        return (roots or ["."]) + printed
    switches = [t.lower() for t in tokens[1:] if _SWITCH_RE.fullmatch(t)]
    if utility == "findstr":
        if not any("s" in s.split(":")[0] for s in switches):
            return None
        specs = plain if any(s.startswith(("/c:", "/g:")) for s in switches) else plain[1:]
        return ([os.path.dirname(s) or "." for s in specs] or ["."]) + printed
    if utility in _LISTERS:
        recurses = (
            any(f.lower() in _PS_RECURSE or (not f.startswith("--") and "R" in f) for f in flags)
            or "/s" in switches
        )
        if not recurses:
            return None
        return ([(os.path.dirname(a) if set("*?[") & set(a) else a) or "." for a in plain] or ["."]) + printed
    return None


def _lists_cwd(tokens: list[str], utility: str) -> bool:
    """A listing with no path argument lists the cwd (`cd vault && ls`). A
    redirection target is not one (`ls 2>/dev/null`, `ls > out.txt`)."""
    if utility not in _LIST_UTILITIES or utility == "wc":
        return False  # wc with no file counts stdin
    return not _operands([t for t in tokens if not isinstance(t, _Redir)], utility)


def _ignores_gitignore(tokens: list[str]) -> bool:
    """`-u` (in any short-flag cluster), `--no-ignore*` or `--unrestricted`
    among the stage's flags."""
    return any(
        f.startswith("--no-ignore") or f == "--unrestricted" or (not f.startswith("--") and "u" in f[1:].lower())
        for f in tokens[1:]
        if f.startswith("-")
    )


def _reaches_vault(direct: list[tuple[list[str], str]], base: str, vaults, vg, forms) -> bool:
    """A recursive stage rooted at an ancestor of a vault. `vg` is the
    loaded vault_guard module; `forms(root, base)` is vg.path_forms, cached
    and counted by the caller."""
    for tokens, utility in direct:
        roots = _recursive_roots(tokens, utility, base)
        if roots is None:
            continue
        # rg/ag skip the gitignored in-project vault unless told not to.
        honours_gitignore = utility in _GITIGNORE_AWARE and not _ignores_gitignore(tokens)
        reachable = [v for v in vaults if not (v.in_project and honours_gitignore)]
        if any(vg.above_vault(forms(root, base), v) for root in roots for v in reachable):
            return True
    return False


def _matches_dump_command(command: str, cwd: str | None = None) -> str | None:
    """Return the matched utility name if a pipeline in `command` names a
    vault path in a stage (print and test commands: in a redirection), or
    runs a content-reading, listing or counting utility that names a vault
    path anywhere in its pipeline or recurses from an ancestor of one, else
    None. Substitutions and nested shells are walked, and every path is
    resolved against every directory the command may run in (see module
    docstring)."""
    try:
        readings = _pipelines(command)
    except NestingLimit:
        return _NESTED
    except _TooManyWords:
        return _BRACES
    start = os.path.normpath(cwd or os.getcwd())
    per_reading, unknown = _moves(readings)
    vg = vaults = found = None
    # Path resolution (realpath) is the costly step, and the readings and
    # the bases repeat most paths, so each absolute path is resolved once.
    resolved: dict = {}  # absolute path -> inside a vault
    forms_of: dict = {}  # absolute path -> vault_guard.path_forms
    spent = 0  # resolutions against bases other than the cwd

    def charge(base: str) -> None:
        nonlocal spent
        if base != start:
            spent += 1
            if spent > MAX_BASE_CHECKS:
                raise _TooManyDirs

    def inside(path: str, base: str) -> bool:
        key = absolute_path(path, base)
        if key not in resolved:
            charge(base)
            resolved[key] = vg.inside_vault(path, base, vaults)
        return resolved[key]

    def forms(path: str, base: str) -> list:
        key = absolute_path(path, base)
        if key not in forms_of:
            charge(base)
            forms_of[key] = vg.path_forms(path, base)
        return forms_of[key]

    def bases() -> list[str]:
        nonlocal found
        if found is None:
            found = _bases(per_reading, start)
        return found

    def check(pipeline) -> str | None:
        nonlocal vg, vaults
        utilities = [command_name(core[0]) for core, _, _ in pipeline]
        hit = next((u for u in utilities if u in _READ_UTILITIES or u in _LIST_UTILITIES), None)
        # A computed command word may be any reader.
        if not hit and any(computed for _, _, computed in pipeline):
            hit = _COMPUTED
        # The name rule needs the text "vault" in some word, as parsed (an
        # escape or a brace can split it in the raw command).
        if not hit and not any("vault" in t.lower() for core, _, _ in pipeline for t in core):
            return None
        if vg is None:
            # vault_guard holds the one definition of "a vault path". It is
            # imported only here: most Bash calls run no read or list
            # utility and name no vault, and its imports cost ~15 ms.
            import vault_guard as vg
        # The parsed path candidates (operands, and the value of
        # --flag=value, if=value and -Param:value) feed both rules, so
        # --file=private_vault/x is caught by name with no vault directory.
        # The name rule also reads each whole flag word (-f/x/private_vault).
        # With a reader or lister in the pipeline, every stage counts
        # (`echo private_vault/x | xargs cat`). A match is never empty: an
        # empty command word is reported as _COMPUTED.
        paths: list[str] = []
        # The operands of the stages that read or list, and of every stage
        # when one feeds xargs: the paths an unknown cwd makes unknown.
        reads: list[str] = []
        feeds = any(via_xargs for _, via_xargs, _ in pipeline)
        for (core, _, computed), utility in zip(pipeline, utilities):
            if utility in _CD and not hit:
                continue
            # Running a file under a vault (./private_vault/run.sh) is a read.
            if vg.names_vault_operand(core[0]):
                return hit or utility or _COMPUTED
            candidates, flags = _name_args(core, utility, full=bool(hit))
            if any(vg.names_vault_operand(c) for c in (*candidates, *flags)):
                return hit or utility or _COMPUTED
            # After a computed command word, the next word may be an operand.
            operands = (_path_candidates(core[0]) if computed else []) + candidates
            paths += operands
            if feeds or computed or utility in _READ_UTILITIES or utility in _LIST_UTILITIES:
                reads += operands
        if not hit:
            return None
        if vaults is None:
            vaults = vg.vault_dirs()  # reads .env (or its cache)
        if not vaults:
            return None
        # Stages that run their own operands; an xargs stage gets them on stdin.
        direct = [(core, u) for (core, via_xargs, _), u in zip(pipeline, utilities) if not via_xargs]
        relative = _relative_reads(paths, direct, start)
        # A cd to a directory known only at run time: a relative path in a
        # read or listing may be anywhere, a vault included.
        if unknown and relative and _relative_reads(reads, direct, start):
            return _UNRESOLVED
        # Absolute paths name the same place from every base.
        for base in bases() if relative else [start]:
            if any(inside(c, base) for c in paths):
                return hit
            if any(_lists_cwd(core, u) for core, u in direct) and inside(".", base):
                return hit
            if _reaches_vault(direct, base, vaults, vg, forms):
                return hit
        return None

    try:
        return next((m for m in map(check, _flatten(readings)) if m), None)
    except _TooManyDirs:
        return _DIRS


def evaluate(data) -> str | None:
    """The matched utility (or the nesting marker) for a shell call, else
    None. An unusable payload is allowed through, as an unparseable one is."""
    tool_input = data.get("tool_input") if isinstance(data, dict) else None
    command = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
    if not isinstance(command, str) or not command:
        return None
    cwd = data.get("cwd")
    return _matches_dump_command(command, cwd if isinstance(cwd, str) else None)


def reason(matched_utility: str) -> str:
    if isinstance(matched_utility, _NestedTooDeep):
        return (
            f"Vault Privacy Rule (#188): this command nests substitutions or "
            f"shells more than {MAX_DEPTH} levels deep, which the vault "
            "check does not follow, so it is denied rather than allowed "
            "unchecked. Flatten the command. See "
            ".claude/hooks/secret_dump_guard.py."
        )
    if isinstance(matched_utility, _BraceTooBig):
        return (
            f"Vault Privacy Rule (#188): this command has a brace expansion past "
            f"the limit ({MAX_BRACE_WORDS} words from one word, {MAX_BRACE_STAGE} "
            f"added in one pipe stage, {MAX_BRACE_STEPS} expansion steps or "
            f"{MAX_LIVE_BRACES} braces in one word), so it cannot be checked "
            "for vault reads and is denied. Split it into simpler commands. "
            "See .claude/hooks/secret_dump_guard.py."
        )
    if isinstance(matched_utility, _DirsTooMany):
        return (
            f"Vault Privacy Rule (#188): this command changes directory in more "
            f"ways than the vault check follows (over {MAX_BASES} directories it "
            f"may run in, {MAX_BASE_STEPS} cd combinations tried, or "
            f"{MAX_BASE_CHECKS} path checks against them), so it is denied rather "
            "than allowed unchecked. Split it into simpler commands or use "
            "absolute paths. See .claude/hooks/secret_dump_guard.py."
        )
    if isinstance(matched_utility, _UnknownDir):
        return (
            "Vault Privacy Rule (#188): this command cannot resolve the working "
            "directory (a cd to $X, $(...), - or +, a bare pushd, or a popd past "
            "the directories it pushed), so a relative path in a read or listing "
            "may be inside a vault and is denied. Use absolute paths or a literal "
            "cd target. See .claude/hooks/secret_dump_guard.py."
        )
    return (
        f"Vault Privacy Rule (#188): '{matched_utility}' against a "
        "vault path (private_vault/ or the configured "
        "PRIVATE_VAULT_PATH, named or reached by a recursive "
        "search or listing from an ancestor) would put vault "
        "content or entry names (record IDs) into this "
        "transcript. This is a known-form prevention check, "
        "not a guarantee -- see .claude/hooks/secret_dump_guard.py. "
        "Inspect vault data in a separate terminal; existence "
        "checks (Test-Path, test -d) are allowed."
    )


def main():
    run_hook("secret_dump_guard", evaluate, reason)


if __name__ == "__main__":
    main()
