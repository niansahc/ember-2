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
A recursive search or listing (grep -r, grep -d recurse, rg, findstr /s,
gci -Recurse, find, tree, ls -R, ...) counts when its root, the default `.`
included, is at or under a vault (`cd vault && grep -r KEY`), or is an
ancestor of one unless the utility honours .gitignore (rg, ag) and the
vault is the gitignored in-project one. grep's flags are read as getopt
reads them: an r or R before the first value letter of a cluster recurses
(`-rnC3`, `-2r`; not `-Cr3`, whose -C takes `r3`), as does a -d value GNU
grep reads as recurse (`-d rec`). A non-recursive listing of an ancestor
shows only the vault directory's own name and is allowed. A redirection
with no command, whatever its target is named, reads its file into the
commands of a group or compound, or after `exec` (`{ cat; } < x`, `done <
x`, `esac < x`, `exec < x`), so it counts as a read of that file, as does
the input redirection of read, mapfile or readarray (`read x < f`), which
put the file into variables a later command prints; their own words are
variable names and options, not paths, but for the -C callback of mapfile
and readarray, a command line they run (walked as eval's words are) and a
name-rule word.

Command forms walked. The command is parsed by hook_utils.parse_shell (the
ember-2-installer parser, Bash flavor) into pipe stages, Bash brace
expansion is applied to every word, and every stage is reduced to its
effective command before any rule runs:
  - leading `NAME=value` words, the wrappers of hook_utils.WRAPPERS
    (`sudo`, `env`, `time`, `nice`, `nohup`, `command`, `exec`, `builtin`,
    with their options read as getopt reads them: `sudo -D dir`, `time -f
    fmt`, `sudo -iu root`) and hook_utils.KEYWORDS (`if then do esac !` ...)
    are skipped, among the stage's own words only: a redirection target is a
    file whatever its name. A wrapper that runs the command in a directory
    (`sudo -D dir`, `env -C dir`, `sudo -ED dir`) adds it as a base
    directory, as a cd does;
  - a command word computed at run time (`$(echo cat)`, a backtick, `$X`,
    `${X:-cat}`, `${X:-/bin/cat}`) may be any command: it is skipped as a
    wrapper would be,
    the words after it are checked, and the stage counts as a reader
    (`$(echo cat) private_vault/a` is denied by name, and by location with
    a configured vault);
  - the bodies of `$(...)`, backticks, `<(...)` / `>(...)` (not inside
    single quotes), the command string of `bash|sh|zsh|dash|ksh|fish|
    csh|tcsh -c`, `pwsh|powershell [-Command]`, `cmd /c|/k|/r`, `eval`,
    `wsl [flags] [--|-e] CMD` and the -C callback of `mapfile|readarray`
    (`-C cmd`, `-Ccmd`, `-tC cmd`), and a here-string a POSIX shell reads as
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
    esac)`) ends the case first; a case pattern is no command (a pattern
    named `case` opens none, `a|esac)` ends none, and its own parentheses
    close no subshell); digits right before `<` or `>` (`2>`) are the
    redirection's file descriptor, not a word;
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
a vault (`./private_vault/run.sh`) is denied, as is running one named like
a wrapper, xargs or a keyword (`./private_vault/sudo x`), which the
reduction to the effective command skips. A match is reported by the stage
that reads, lists or walks the vault path, not by a reader elsewhere in
its pipeline (a stage that reads nothing, by the reader it may feed, or by
_PIPED when that is only a commandless input redirection, which reads its
own file; a stage that runs no command, by the word that matched:
_REDIRECTED for its input redirection, _TARGET for another target,
_COMPUTED for a word a substitution gives), and a deny reason never
repeats a word under the vault: such a command word or redirection target
is reported by a fixed label (_RUNS, _TARGET). A name read from a command
word that is a path (`./cat`) is reported only when the check places that
file outside every vault from every directory the command may run in: at
or under one it is _RUNS, whatever the file is named, and past the base
caps or after a cd to a run-time directory _BY_PATH.
Heredocs (hook_utils.literal_heredocs). A body behind a quoted delimiter is
dropped only when its receiver stores it: `tee` to a file, `git ... -F -`,
`gh ... --body-file -`, alone in its pipeline, and the `cat` of a
`-m "$(cat <<'EOF' ...)"` message. A bare top-level `cat` prints its body,
so the body is scanned as commands, as is a body fed to any other receiver
(a shell, an interpreter incl. versioned `python3.12`, `sqlite3`, `xargs`, a
pipe). Behind a bare delimiter the body is scanned, and its `$(...)` run.
Value-taking flags (`rg -C 2`, `rg -g '*.py'`, `gci -Depth 3`, `ls -I x`,
`tree --sort size`) are parsed so their values are not mistaken for the
pattern or a search root, a value that is a file the stage reads stays a
read (`tree --hintro x`), every word after `--` is an operand (`cat -- -f`),
and find's leading options (`find -L ..`) do not hide its roots. A root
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
read, and a read before a cd is checked against its target too. `~+` is
the working directory, so `~+/x` is resolved against every base like
`./x`. A target known only at run time (`cd $X`, `cd $(...)`, an xargs
replace string, `cd -`, `cd ~-`, a directory stack entry, a bare pushd, a
popd past the directories the command pushed, `sudo -D "$X"`) leaves the
working directory unknown, as does a path under `~-` or a stack entry: a
read or listing in the command that takes a relative path (an operand, an
input redirection, a pattern file or other file a flag names, a listing
of the cwd, a root; not a flag value, a search pattern, a `-` for stdin or
an output redirection) is denied, and an absolute path is checked as
usual. Past MAX_BASES directories, MAX_BASE_STEPS cd moves tried, or
MAX_BASE_COST units of path checks against directories other than the cwd
(a check costs one unit plus one per component of a path not resolved
before), the command is denied with a reason that names the limits. A
plain vault read is reported as such first: from the cwd, then from the
other bases (past the caps, from the absolute cd targets), before the
unknown-directory and the cap reasons.
xargs. Its options are read as getopt reads them (`-0n 1`, `--max-procs
2`). The words xargs gives a command line it runs (`xargs sh -c 'cat
{}'`) are operands of that line's readers, so the stages that feed it are
checked as a reader's; the files it reads them from, its input redirection
and its -a file, are reads whatever command it runs, since that command
gets their words (`xargs echo < x`, `xargs -a x cmd`; reported as "xargs"),
and with no command xargs echoes them (`xargs < x`). An -a value a
substitution gives names the files its words name, a word of its own or
attached (`xargs -a $(echo x) cmd`, `xargs -a$(echo x) cmd`), and is known
only at run time, as a reader's substitution operand is.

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
    CHDIR_FLAGS,
    KEYWORDS,
    MAX_BRACE_STAGE,
    MAX_BRACE_STEPS,
    MAX_BRACE_WORDS,
    MAX_DEPTH,
    MAX_LIVE_BRACES,
    WRAPPERS,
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
    wrapper_options,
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
# recurse at, under or above one (see _recursive_roots).
_LIST_UTILITIES = frozenset({
    "ls",
    "dir",
    "gci",
    "get-childitem",
    "tree",
    "find",
    "wc",
})
# A stage running one of these prints what it reads or lists (_reader).
_READERS = _READ_UTILITIES | _LIST_UTILITIES
# Bash builtins that read their input redirection into variables a later
# command prints (`read x < f; echo "$x"`): a read of that file only, since
# their own words are variable names and options, but for the callback of
# mapfile and readarray, a command line they run (_callbacks).
_STDIN_READERS = frozenset({"read", "mapfile", "readarray"})
_MAPFILE = frozenset({"mapfile", "readarray"})
# Their option letters that take a value (Bash: "d:u:n:O:tC:c:s:").
_MAPFILE_VALUE = frozenset("dunOCcs")

# Directory changes (see _moves). pushd and Push-Location also push the
# directory they leave; popd and Pop-Location return to a pushed one.
_CD = frozenset({"cd", "chdir", "pushd", "set-location", "sl", "push-location"})
_PUSHD = frozenset({"pushd", "push-location"})
_POPD = frozenset({"popd", "pop-location"})
# A pushd/popd stack index (+1, -2).
_STACK_INDEX = re.compile(r"[+-][0-9]+")
# A path that names the same place from any directory: /x, \x, ~, ~user,
# C:/x. Not C:x (relative to that drive's current directory), and not ~+
# ($PWD), ~- ($OLDPWD) or ~N, ~+N, ~-N (directory stack entries).
_ABSOLUTE = re.compile(r"[/\\]|~(?![-+0-9])|[A-Za-z]:[/\\]")
# The tilde forms of a directory the check cannot know: ~- and the stack
# entries other than ~+0 / ~0, which hook_utils.absolute_path resolves.
_TILDE_UNKNOWN = re.compile(r"~(?:-[0-9]*|\+?0*[1-9][0-9]*)(?=[/\\]|$)")

# The directories one command may run in (_bases). Past any of these caps
# the command is denied: path checks multiply by the directories.
MAX_BASES = 256  # directories found
MAX_BASE_STEPS = 16384  # cd moves tried while finding them
# Path checks against directories other than the cwd: each costs one unit,
# and resolving a path not seen before one unit more per path component
# (realpath walks them; a 255-deep path takes milliseconds).
MAX_BASE_COST = 16384

# Commands that print or test their operands without reading them: only a
# redirection target on such a stage can name a vault.
_REDIRECT_ONLY = frozenset({
    "echo", "printf", "test", "[", "[[", "test-path", "write-output", "write-host", "mkdir",
})

# A leading `NAME=value` or `NAME+=value` word: an assignment for the command
# after it, skipped in command position (_core) as hook_utils.KEYWORDS and the
# wrappers of hook_utils.WRAPPERS are.
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# xargs options (GNU, and BSD -J) that take a value: these letters take the
# rest of the cluster or the next word, these only the rest of the cluster
# (-i[R], -l[N], -e[EOF]), and these long options `--name value` or
# `--name=value` (--replace[=R], --max-lines[=N] and --eof[=E] only the
# latter).
_XARGS_SHORT = frozenset("aEdIJLnPs")
_XARGS_ATTACHED = frozenset("eil")
_XARGS_LONG = frozenset({"--arg-file", "--delimiter", "--max-args", "--max-chars", "--max-procs", "--process-slot-var"})
# The word an xargs-run shell gets for its replace string (`xargs -I{} sh -c
# 'cd {}'`): a value known only at run time (_run_time).
_XARGS_INPUT = "$__xargs_input"

# Flags whose value is a file the stage reads: wc --files0-from reads file
# names from it (and prints the ones it cannot open), hexdump -f a format,
# tree an HTML intro or outro it prints, a gitignore or an info file.
# hexdump's and tree's are also in their tables of value flags (_DUMP_VALUE,
# _TREE_VALUE); wc has no such table, so a separate value is an operand too.
_PATH_VALUE = {
    "wc": frozenset({"--files0-from"}),
    "hexdump": frozenset({"-f", "--format-file"}),
    "tree": frozenset({"--hintro", "--houtro", "--gitfile", "--infofile"}),
}
# Value flags of the whole-file readers, so that a number or a format after
# one is not taken for a path the stage reads (`tail -n 20 x`). In a short
# cluster the first value letter takes the rest of it or the next word
# (`head -qn 5`). od -w[N] and --width[=N], --strings[=N] take a value only
# attached; less and more take `+cmd` words too (`less +F x`).
_DUMP_VALUE = {
    "head": frozenset({"-n", "-c", "--lines", "--bytes"}),
    "tail": frozenset({"-n", "-c", "-s", "--lines", "--bytes", "--sleep-interval", "--pid", "--max-unchanged-stats"}),
    "xxd": frozenset({"-c", "-g", "-l", "-n", "-o", "-s", "--cols", "--groupsize", "--len", "--name", "--seek"}),
    "od": frozenset({"-A", "-j", "-N", "-S", "-t", "--address-radix", "--endian", "--skip-bytes", "--read-bytes", "--format"}),
    "hexdump": _PATH_VALUE["hexdump"] | frozenset({"-e", "-n", "-s", "--format", "--length", "--skip"}),
    "strings": frozenset({
        "-e", "-n", "-s", "-T", "-t", "-U", "--bytes", "--encoding", "--output-separator", "--radix", "--target",
        "--unicode",
    }),
    "less": frozenset({
        "-b", "-h", "-j", "-k", "-o", "-O", "-p", "-P", "-t", "-T", "-x", "-y", "-z", "--buffers", "--jump-target",
        "--lesskey-file", "--log-file", "--LOG-FILE", "--max-back-scroll", "--max-forw-scroll", "--pattern",
        "--prompt", "--tabs", "--tag", "--tag-file", "--window",
    }),
    "more": frozenset({"-n", "--lines"}),
}
# xxd reads each option whole (-ps is one option, not -p -s), so its words
# are matched whole, never split into letters.
_WHOLE_OPTIONS = frozenset({"xxd"})
# Get-Content parameters whose value is not a path, as (name, shortest
# abbreviation); -Path and -LiteralPath values are paths.
_GC_VALUES = (
    ("totalcount", 2), ("tail", 2), ("head", 1), ("first", 3), ("last", 2), ("readcount", 3),
    ("encoding", 2), ("delimiter", 3), ("stream", 2), ("filter", 3), ("include", 1), ("exclude", 2),
)

# Nested command lines (see _nested).
_POSIX_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish", "csh", "tcsh"})
_PS_SHELLS = frozenset({"pwsh", "powershell"})
# Commands that run a command line (_nested): one that xargs runs may read
# the words xargs gives it.
_LINE_RUNNERS = _POSIX_SHELLS | _PS_SHELLS | {"cmd", "wsl"}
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

# The match for a stage that runs no command but reads an input redirection:
# the stdin of a group or compound (`{ cat; } < f`, `done < f`) or of the
# shell itself (`exec < f`), which the commands in it or after it read.
_REDIRECTED = "an input redirection"
# The matches for a redirection target of a stage that runs no command, other
# than the input it reads (`> private_vault/x`), and for a command word under
# a vault, by name or by location, whatever it is named
# (`./private_vault/run.sh`, `cd vault; ./cat x`). Like _REDIRECTED, _PIPED
# and _BY_PATH, a fixed text, never a word of the command: reason() tells
# _REDIRECTED, _TARGET, _RUNS and _PIPED apart by identity, and _reader
# _REDIRECTED, so a command word with the same text is still a command word.
_TARGET = "a redirection target"
_RUNS = "a command under a vault"
# The match for a stage that reads nothing in a pipeline whose only reader is
# a commandless input redirection (`{ cat; } < f | echo private_vault/x`):
# that redirection reads its own file, so _REDIRECTED would name a false
# cause, and the stage's own command word may be a file under a vault.
_PIPED = "a command piped with an input redirection"
# The match named by a command word that is a path the check cannot place:
# under a vault, or not, from a directory past the base caps or known only
# at run time (`cd $X; ./x private_vault/y`). Never the word's own name.
_BY_PATH = "a command run by its path"


class _PathName(str):
    """A utility name read from a command word that is a path (`./cat`,
    `bin/x`), with that word in `word`: a match it would name is reported by
    _RUNS when the file is at or under a vault, and by _BY_PATH when the
    check cannot place it (_matches_dump_command, settle)."""

    word = None


def _path_name(utility: str, word) -> str:
    """`utility` as a _PathName when its command word is a path."""
    if type(word) is not _Token or ("/" not in word and "\\" not in word):
        return utility
    name = _PathName(utility)
    name.word = word
    return name


class _DirsTooMany(str):
    """The match reported when the directories a command may run in are past
    MAX_BASES, MAX_BASE_STEPS or MAX_BASE_COST. A type of its own, as
    _NestedTooDeep."""


_DIRS = _DirsTooMany("directory changes")


class _UnknownDir(str):
    """The match reported when a directory the command may run in is known
    only at run time (a cd target, a wrapper's directory; see _moves), or a
    path is under ~- or a stack entry, and a read or listing in the command
    takes a relative path."""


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
# cmd-style switches (/s, /i, /c:text); a path like /c/x has a second slash.
_SWITCH_RE = re.compile(r"/[a-z]+(?::.*)?", re.IGNORECASE)

# Value-taking flags of the content searchers: the next word is the flag's
# value, not a pattern or a root. (short letters, long names)
_SEARCH_VALUE_FLAGS = {
    "grep": ("ABCmefdD", frozenset({
        "after-context", "before-context", "context", "max-count", "regexp", "file", "directories",
        "devices", "include", "exclude", "exclude-dir", "exclude-from", "binary-files", "label",
        "group-separator",
    })),
    "rg": ("ABCmgtTjefdMEr", frozenset({
        "after-context", "before-context", "context", "max-count", "glob", "iglob", "type", "type-not",
        "type-add", "type-clear", "threads", "regexp", "file", "max-depth", "maxdepth", "replace",
        "ignore-file", "max-filesize", "max-columns", "encoding", "sort", "sortr", "path-separator", "pre",
        "pre-glob", "engine", "color", "colors", "context-separator", "field-context-separator",
        "field-match-separator", "dfa-size-limit", "regex-size-limit", "hostname-bin", "hyperlink-format",
    })),
    "ag": ("ABCmgGpW", frozenset({
        "after-context", "before-context", "context", "max-count", "depth", "ignore", "file-search-regex",
        "path-to-ignore", "ignore-dir", "ignore-file", "type", "color-line-number", "color-match",
        "color-path", "pager", "workers",
    })),
}
# grep recurses with an r or R before the first value letter of a short
# cluster (_grep_recurses), --recursive, or a -d / --directories value that
# is `recurse` or an abbreviation GNU grep accepts (`re` may be `read`).
_GREP_CLUSTER_STOP = re.compile("[rR" + _SEARCH_VALUE_FLAGS["grep"][0] + "]")
_GREP_RECURSIVE = frozenset({"--recursive", "--dereference-recursive"})
_RECURSE_VALUES = frozenset({"rec", "recu", "recur", "recurs", "recurse"})
# PowerShell parameters that take a value, as (name, shortest abbreviation).
_LISTER_VALUES = (("depth", 3), ("include", 3), ("exclude", 2), ("filter", 2))
# GNU ls and dir flags that take the next word as a value (`ls -I '*.pyc'`,
# `ls -w 80`, `ls --sort size`).
_LS_VALUE = frozenset({
    "-I", "-T", "-w", "--block-size", "--format", "--hide", "--ignore", "--indicator-style", "--quoting-style",
    "--sort", "--tabsize", "--time", "--time-style", "--width",
})
# find's options before its starting points (GNU): -H, -L, -P, -D opts,
# -O<level>; `--` ends them.
_FIND_OPTIONS = re.compile(r"-[HLP]|-O[0-9]*")
_SELECT_VALUES = (
    ("pattern", 4), ("path", 4), ("literalpath", 1), ("include", 3), ("exclude", 2), ("context", 2),
    ("encoding", 2),
)
# tree options that take the next word as a value (tree 2.3.2).
_TREE_VALUE = _PATH_VALUE["tree"] | frozenset({
    "-L", "-P", "-I", "-o", "-H", "-T", "--filelimit", "--charset", "--sort", "--timefmt", "--compress", "--scheme",
    "--authority",
})


class _Token(str):
    """A stage word, with the parsed hook_utils.Word it came from (`word`;
    None for a word a substitution prints) and the words its own
    substitutions print (`printed`): the rules read its text, the adapter
    its source and its escapes."""

    word = None
    printed: tuple = ()


class _Redir(_Token):
    """A word that is the target of a redirection (`> x`, `< x`)."""


class _Input(_Redir):
    """The target of an input redirection (`< x`, `<> x`), or the file an
    xargs reads its arguments from (`xargs -a x cmd`): a file the stage
    reads."""


class _Core(list):
    """A stage's effective command and arguments (_core). `chdirs`: (value,
    token) for each wrapper flag that runs the command in a directory
    (`sudo -D dir`, `env -C dir`); `replace`: the replace string of the
    xargs that runs it (`xargs -I {}`), or None; `xargs`: the xargs word of
    an xargs stage, with or without a command, whose input redirections and
    -a files are files xargs reads, else None; `skipped`: the words skipped
    as a wrapper, a keyword or xargs that are paths (`./x/sudo`), which run
    the file they name whatever it is named; `has_input`: it holds an
    _Input (an input redirection or an xargs -a file)."""

    __slots__ = ("chdirs", "replace", "xargs", "skipped", "has_input")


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


def _loose(words: list) -> list:
    return [piece for word in words for piece in _LOOSE.split(word) if piece and piece != word]


def _printed(words: list, level: int, literal, bash: bool) -> tuple:
    """(words, overflowed, by_word): what the substitutions in `words` print,
    which become words of the stage that holds them, brace-expanded within
    MAX_BRACE_STAGE added words, and the operands of their ${...}
    expansions (`cat ${X:-private_vault/a}`); `by_word` holds each word's
    own, by id(), for a value it is (`xargs -a $(echo x)`)."""
    budget = [MAX_BRACE_STAGE]
    out: list = []
    by_word: dict = {}
    over = False
    for w in words:
        mine = list(w.params)
        for inner in w.subs:
            try:
                found = output_words(inner, level + 1, literal, budget if bash else None)
            except BraceOverflow:
                over = True
                found = output_words(inner, level + 1, literal)
            mine.extend(found)
        if mine:
            by_word[id(w)] = tuple(mine + _loose(mine))
        out.extend(mine)
    return out + _loose(out), over, by_word


def _stage_words(stage, level: int, literal, bash: bool) -> tuple:
    """(tokens, overflowed) for one parsed stage: the words after brace
    expansion, the redirection targets (_Redir; _Input for `< x`), then the
    words its substitutions print. `overflowed`: the words are past a brace
    cap and stay as written. A redirection target past a cap raises
    _TooManyWords: it is a file name no rule can skip."""
    words, words_over = _spread(stage.words, bash)
    read = {id(w) for w in stage.inputs}
    inputs, inputs_over = _spread([w for w in stage.redirs if id(w) in read], bash, _Input)
    outputs, outputs_over = _spread([w for w in stage.redirs if id(w) not in read], bash, _Redir)
    redirs, redirs_over = inputs + outputs, inputs_over or outputs_over
    added_redirs = len(redirs) - len(stage.redirs)
    if redirs_over or (added_redirs and len(words) - len(stage.words) + added_redirs > MAX_BRACE_STAGE):
        raise _TooManyWords
    if len(words) - len(stage.words) > MAX_BRACE_STAGE:
        words, words_over = [_token(w.text, w) for w in stage.words], True
    printed, printed_over, by_word = _printed((*stage.words, *stage.redirs), level, literal, bash)
    for token in words:
        if id(token.word) in by_word:
            token.printed = by_word[id(token.word)]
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


def _arg_file(text: str, holder) -> list:
    """The _Input tokens of an xargs -a / --arg-file value: its text and the
    words its substitutions print (`-a $(echo x)`). A value with neither, a
    substitution whose output is unknown, is still a file xargs reads."""
    texts = ([text] if text or not holder.printed else []) + list(holder.printed)
    return [_token(t, holder.word, _Input) for t in texts]


def _value_attached(token: str, k: int) -> bool:
    """The flag word's text ends at its letter at `k`, but a substitution
    follows it, quoted or not (`-a$(...)`, `-a"$(...)"`, a backtick body):
    that letter's value, computed at run time. Word.src writes a
    substitution as $(...) and holds no quotes, so `-a""` is a bare -a that
    takes the next word."""
    word = token.word
    return word is not None and word.src.startswith(token[: k + 1]) and word.src[k + 1 : k + 2] == "$"


def _xargs_options(core: list[str]) -> tuple[int, str | None, list]:
    """(j, replace, arg_files) for an xargs stage, its options read as getopt
    reads them (`-0n 1`, `--max-procs 2`): the index in `core` of the
    command xargs runs, the replace string they set (`-I R`, `-IR`, `-J R`
    (BSD), `-i[R]` and `--replace[=R]`, `{}` by default) or None, and the
    files it reads its arguments from (`-a x`, `--arg-file=x`, a
    substitution's words: `-a $(echo x)`, `-a$(echo x)`) as _Input tokens,
    read as its input redirection is."""
    replace = None
    arg_files: list = []
    j = 1
    while j < len(core) and type(core[j]) is _Token and core[j].startswith("-"):
        word = core[j]
        j += 1
        if word == "--":
            break
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if name in _XARGS_LONG and not eq:
                if name == "--arg-file" and j < len(core):
                    arg_files += _arg_file(core[j], core[j])
                j += 1
            elif name == "--arg-file":
                arg_files += _arg_file(value, word)
            elif name == "--replace":
                replace = value or "{}"
            continue
        for k in range(1, len(word)):
            letter, rest = word[k], word[k + 1 :]
            if letter in _XARGS_SHORT:
                # A substitution right after -a is its value, never a bare -a
                # that takes the next word (`-a$(echo x) cat f`).
                own = bool(rest) or (letter == "a" and _value_attached(word, k))
                holder = word if own else (core[j] if j < len(core) else None)
                value = rest or holder
                j += not own
                if letter in "IJ":
                    replace = value
                if letter == "a" and holder is not None:
                    arg_files += _arg_file(rest if own else holder, holder)
                break
            if letter in _XARGS_ATTACHED:
                if letter == "i":
                    replace = rest or "{}"
                break
    return j, replace, arg_files


def _core(tokens: list[str]) -> tuple[list[str], bool, bool]:
    """(core, via_xargs, computed): the stage's effective command and
    arguments, a _Core. Leading assignments, hook_utils.KEYWORDS and the
    hook_utils.WRAPPERS (sudo, env, time, nice, nohup, command, exec,
    builtin) with their options (hook_utils.wrapper_options) are skipped,
    among the stage's own words only; a wrapper flag that runs the command
    in a directory is kept in core.chdirs. For `xargs [flags] cmd` it is the
    command xargs runs (`via_xargs`: its operands arrive on stdin), with the
    replace string of -I in core.replace and the file of -a after its words;
    core.xargs is the xargs word of any xargs stage, with a command or not,
    else None. A command word computed at run time (_computed) may be any
    command, a reader or a wrapper, so it is skipped as a wrapper would be
    and the stage is reported `computed`. A skipped word that is a path
    (`./x/sudo`, `./x/if`) runs the file it names: it is kept in
    core.skipped for the name rule. With nothing after it, the last word
    skipped as computed or as a path stays the command word."""
    i, n = 0, len(tokens)
    computed = False
    chdirs: list = []
    skipped: list = []
    # Only the stage's own words: a redirection target is a file whatever it
    # is named (`{ cat; } < x/env`, `exec < x/done`).
    while i < n and type(tokens[i]) is _Token:
        word = tokens[i]
        name = command_name(word)
        if _ASSIGNMENT.match(word) or name in KEYWORDS:
            i += 1
        elif _computed(word):
            computed = True
            i += 1
        elif name in WRAPPERS:
            i, values = wrapper_options(name, tokens, i + 1)
            directory = CHDIR_FLAGS.get(name, ())
            chdirs.extend((value, tokens[k]) for flag, value, k in values if flag in directory)
        else:
            break
        if not _ASSIGNMENT.match(word) and ("/" in word or "\\" in word):
            skipped.append(word)
    if (computed or skipped) and i >= n:
        i = n - 1
    core, via_xargs, replace = _Core(tokens[i:]), False, None
    xargs = core[0] if core and type(core[0]) is _Token and command_name(core[0]) == "xargs" else None
    if xargs:
        j, replace, arg_files = _xargs_options(core)
        if j < len(core) and type(core[j]) is _Token:
            core, via_xargs = _Core([*core[j:], *arg_files]), True
            if "/" in xargs or "\\" in xargs:
                skipped.append(xargs)
        else:
            # With no command xargs runs echo, which prints the words it
            # reads (`xargs < x`, `xargs -a x`).
            core = _Core([*core, *arg_files])
    core.chdirs, core.replace, core.xargs, core.skipped = chdirs, replace if via_xargs else None, xargs, skipped
    core.has_input = any(isinstance(t, _Input) for t in core)
    return core, via_xargs, computed


def _callbacks(core: list[str]) -> list[tuple[str, str]]:
    """(text, as written) for each -C callback of a mapfile or readarray
    stage, its own words read as getopt reads them (`-C cmd`, `-Ccmd`, `-tC
    cmd`, `-C$(...)`): a command line it runs for each chunk it reads."""
    words = [t for t in core if type(t) is _Token]
    out: list = []
    k = 1
    while k < len(words) and words[k].startswith("-") and words[k] != "-":
        word = words[k]
        k += 1
        if word == "--":
            break
        for j in range(1, len(word)):
            if word[j] in _MAPFILE_VALUE:
                if word[j + 1 :] or _value_attached(word, j):
                    value = (word[j + 1 :], _source(word)[j + 1 :])
                elif k < len(words):
                    value = (words[k], _source(words[k]))
                    k += 1
                else:
                    break
                if word[j] == "C":
                    out.append(value)
                break
    return out


def _nested(core: list[str]) -> str | None:
    """The command line a stage runs, as written (_source): `bash|fish|csh -c
    STR`, `pwsh [-Command] STR`, `cmd /c|/k|/r STR`, `eval STR`, `wsl [flags]
    [--|-e] CMD`, and the -C callbacks of mapfile and readarray, a line each."""
    if command_name(core[0]) in _MAPFILE:
        return "\n".join(source for _, source in _callbacks(core)) or None
    words = [_source(t) for t in core]
    name, rest = command_name(words[0]), words[1:]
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
    _TooManyWords when a stage has words past a brace cap, unless it is a
    print or test command that ends its pipeline."""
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
            line = _nested(core)
            if line:
                if core.replace:
                    # xargs fills its replace string in at run time
                    # (`xargs -I{} sh -c 'cd {}'`).
                    line = line.replace(core.replace, _XARGS_INPUT)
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

def _depth(path: str) -> int:
    """The number of components of an absolute path (C:/a/b has 3)."""
    return path.replace("\\", "/").rstrip("/").count("/") + 1


def _run_time(token) -> bool:
    """A word whose value is known only at run time: it holds a substitution
    or a parameter expansion (`$X`, `$(pwd)`, `${D:-x}`)."""
    word = getattr(token, "word", None)
    return word is not None and bool(word.subs or word.params or "$" in word.text)


def _cd_value(value: str, token) -> tuple[str | None, bool]:
    """(target, unknown) for one directory a cd or a wrapper flag names, as
    written. It is unknown when known only at run time (`$X`, `$(...)`, an
    xargs replace string), the previous or next directory (`-`, `+`, `~-`)
    or a directory stack entry (`+1`, `~2`)."""
    if _run_time(token) or value in ("-", "+") or _STACK_INDEX.fullmatch(value) or _TILDE_UNKNOWN.match(value):
        return None, True
    return value or None, False


def _cd_targets(core: list[str]) -> tuple[list[str], bool]:
    """(targets, unknown) for a cd, pushd or Set-Location stage: the
    directories it may move to, and whether it may move to one the check
    cannot know (_cd_value). Only its own operand words count: not a
    redirection target (`cd x 2>/dev/null`), a word a substitution prints
    or a flag (`-P`, `-Path`), though `-Path:x` gives x. With no operand,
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
            continue
        if word.startswith("-") and word != "-" and not after_dashes and not _STACK_INDEX.fullmatch(word):
            values = [c for c in _path_candidates(word) if c]
        else:
            operands += 1
            values = [word]
        for value in values:
            target, unsure = _cd_value(value, word)
            unknown = unknown or unsure
            if target:
                targets.append(target)
    if not operands and not targets:
        if name == "pushd":
            unknown = True
        elif name not in _PUSHD:
            targets.append("~")
    return targets, unknown


def _moves(readings) -> tuple[list[list[str]], bool]:
    """(targets, unknown): for each reading, the cd targets found anywhere in
    it (nested command lines, substitutions and subshells included), with
    the directories wrappers run a command in (`sudo -D dir`, `env -C
    dir`), and whether any reading may move to a directory the check cannot
    know (see _cd_value). A popd past the directories pushed before it in
    its reading, or given an argument, is unknown too: it returns to one
    from before the command. A stage whose command word is a word a
    substitution prints (`x=$(cd ..)`) is no cd: that cd runs in the
    substitution, which is walked as a pipeline of its own."""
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
                    for value, token in core.chdirs:
                        target, unsure = _cd_value(value, token)
                        unknown = unknown or unsure
                        if target:
                            targets.append(target)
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
    An absolute target lands in the same place whatever ran before it, so
    each distinct one is a starting point of its own and only the relative
    targets are combined, from the cwd and from each absolute target.
    `budget` is [moves left]. Raises _TooManyDirs past MAX_BASES
    directories or when the moves run out."""
    absolute = [absolute_path(t, start) for t in targets if _ABSOLUTE.match(t)]
    counts: dict[str, int] = {}
    for target in targets:
        if not _ABSOLUTE.match(target):
            counts[target] = counts.get(target, 0) + 1
    names = list(counts)
    limits = [counts[t] for t in names]
    for origin in dict.fromkeys([start, *absolute]):
        if origin not in found:
            found[origin] = None
            if len(found) > MAX_BASES:
                raise _TooManyDirs
        first = (origin, (0,) * len(names))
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


def _bases(per_reading: list[list[str]], start: str) -> tuple[list[str], bool]:
    """(bases, capped): the directories the command may run in, the cwd
    first, then every absolute cd target, then for each reading every
    combination of its cd targets (_combinations). Past the caps `capped`
    is True and `bases` holds only the cwd and the absolute targets (at
    most MAX_BASES), so a plain vault read from one of those is still
    reported as such, at the cost of a few checks."""
    found = {start: None}
    try:
        for target in (t for targets in per_reading for t in targets if _ABSOLUTE.match(t)):
            found[absolute_path(target, start)] = None
            if len(found) > MAX_BASES:
                raise _TooManyDirs
    except _TooManyDirs:
        return list(found)[:MAX_BASES], True
    origins = len(found)
    budget = [MAX_BASE_STEPS]
    done: list = []
    try:
        for targets in per_reading:
            if targets and targets not in done:
                done.append(targets)
                _combinations(start, targets, found, budget)
    except _TooManyDirs:
        return list(found)[:origins], True
    return list(found), False


def _relative_reads(paths: list[str], direct, base: str) -> bool:
    """`paths` or `direct` read or list a path that depends on the working
    directory: a relative operand, a listing of the cwd, or a recursive
    search or listing with a relative root (its default `.` included)."""
    if any(not _ABSOLUTE.match(p) for p in paths):
        return True
    for tokens, utility, _ in direct:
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


def _parse_search(tokens: list[str], utility: str) -> tuple[list[int], set[int], list[str]]:
    """For grep/rg/ag/ack: the indices of the positional words (not flags,
    not flag values), those of the words that are pattern text -- the value
    of -e/--regexp, or the first positional when no flag supplies the
    pattern -- and the pattern files it reads (-f/--file). A short cluster
    takes the value of its first value letter: `-A 2`, `-rnA 2`, `-A2`."""
    short, long_names = _SEARCH_VALUE_FLAGS[_search_family(utility)]
    positional: list[int] = []
    pattern: set[int] = set()
    files: list[str] = []
    explicit = False
    i, n = 1, len(tokens)
    while i < n:
        word = tokens[i]
        i += 1
        if word == "--":
            positional.extend(range(i, n))
            break
        if word.startswith("--"):
            name, eq, value = word[2:].partition("=")
            if name in ("regexp", "file", "files"):
                explicit = True
            if name == "regexp" and eq:
                pattern.add(i - 1)
            if name == "file" and eq:
                files.append(value)
            if name in long_names and not eq and i < n:
                if name == "regexp":
                    pattern.add(i)
                if name == "file":
                    files.append(tokens[i])
                i += 1
        elif word.startswith("-") and len(word) > 1:
            for k, letter in enumerate(word[1:], 2):
                if letter not in short:
                    continue
                explicit = explicit or letter in "ef"
                attached = k < len(word)
                if letter == "e":
                    pattern.add(i - 1 if attached else i)
                if letter == "f" and (attached or i < n):
                    files.append(word[k:] if attached else tokens[i])
                if not attached and i < n:
                    i += 1
                break
        else:
            positional.append(i - 1)
    if not explicit and positional:
        pattern.add(positional[0])
    return positional, pattern, files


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


def _value_of(word: str, flags, split: bool = True) -> tuple[str | None, str | None]:
    """(flag, value) for an option word that gives one of `flags` a value:
    the flag, and its value when attached (`--lines=5`, `-n5`, `-qn5`) or
    None when the value is the next word (`-n`, `-qn`, `--lines`). With
    `split` a short cluster is read as getopt reads it, its first value
    letter taking the rest of the word. (None, None) for any other word."""
    if not word.startswith("-") or word == "-":
        return None, None
    if word.startswith("--"):
        flag, eq, value = word.partition("=")
        return (flag, value if eq else None) if flag in flags else (None, None)
    if word in flags:
        return word, None
    if split:
        for k in range(1, len(word)):
            if "-" + word[k] in flags:
                return "-" + word[k], word[k + 1 :] or None
    return None, None


def _takes_next(word: str, flags) -> bool:
    """The option word `word` gives one of `flags` the next word as its
    value (`-I x`, `-lw 80`, `--sort size`)."""
    flag, value = _value_of(word, flags)
    return flag is not None and value is None


def _operands(tokens: list[str], utility: str = "") -> list[str]:
    """Positional arguments: not flags, not flag values, not cmd-style
    switches. Every word after the first `--` is one (`cat -- -f`)."""
    out: list[str] = []
    skip = False
    words = iter(tokens[1:])
    for token in words:
        if skip:
            skip = False
        elif token.startswith("-"):
            if token == "--":
                out.extend(words)
                break
            if utility == "tree":
                skip = _takes_next(token, _TREE_VALUE)
            elif utility in _LISTERS:
                skip = ":" not in token and _ps_value_flag(token, _LISTER_VALUES) is not None
                skip = skip or (utility in ("ls", "dir") and _takes_next(token, _LS_VALUE))
        elif not _SWITCH_RE.fullmatch(token):
            out.append(token)
    return out


def _find_roots(words: list[str]) -> list[str]:
    """The starting points of a find: the words after its leading options
    (_FIND_OPTIONS, `-D opts`, `--`) up to the first word of its expression
    (`-name`, `(`, `!`)."""
    i = 1
    while i < len(words) and (words[i] == "-D" or _FIND_OPTIONS.fullmatch(words[i])):
        i += 2 if words[i] == "-D" else 1
    if i < len(words) and words[i] == "--":
        i += 1
    roots = []
    for t in words[i:]:
        if t.startswith(("-", "(", "!")):
            break
        roots.append(t)
    return roots


def _grep_recurses(tokens: list[str]) -> bool:
    """A grep that recurses, each flag word read as getopt reads it: a short
    cluster recurses when r or R comes before its first value letter
    (`-rnC3`; a digit is an option, -NUM, so `-2r` too; not `-Cr3`, whose -C
    takes `r3`), and its -d, like --directories, takes the rest of the word
    or the next word, which recurses when it is `recurse` or an abbreviation
    (_RECURSE_VALUES: `-d rec`, `-nd recurse`, `--directories=recur`). Every
    flag word is read, a word another flag takes included, so `-e -r` still
    counts."""
    words = tokens[1:]
    for k, word in enumerate(words):
        if not word.startswith("-") or word == "-":
            continue
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if name in _GREP_RECURSIVE:
                return True
            if name == "--directories" and (value if eq else "".join(words[k + 1 : k + 2])) in _RECURSE_VALUES:
                return True
            continue
        stop = _GREP_CLUSTER_STOP.search(word, 1)
        if stop is None:
            continue
        if stop.group() in "rR":
            return True
        if stop.group() == "d" and (word[stop.end() :] or "".join(words[k + 1 : k + 2])) in _RECURSE_VALUES:
            return True
    return False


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
    redirection targets unless `full`, and read, mapfile and readarray only
    those, the words their substitutions print and a mapfile or readarray
    -C callback (_callbacks); a content search's pattern text contributes
    nothing."""
    if utility in _REDIRECT_ONLY and not full:
        return [t for t in tokens[1:] if isinstance(t, _Redir)], []
    if utility in _STDIN_READERS:
        callbacks = [text for text, _ in _callbacks(tokens)] if utility in _MAPFILE else []
        return [t for t in tokens[1:] if isinstance(t, _Redir) or type(t) is str] + callbacks, []
    skip = _pattern_indices(tokens, utility)
    args = [t for i, t in enumerate(tokens) if i and i not in skip]
    return [c for t in args for c in _path_candidates(t)], [t for t in args if t.startswith("-")]


def _path_operands(tokens: _Core, utility: str, computed: bool) -> list[str]:
    """The paths a reading or listing stage reads or lists, as written: its
    own operand words, not its flags, flag values, search pattern or a `-`
    for stdin (`tail -n 20 x`, `find x -name y`, `rg -g '*.py' k x`); the
    pattern files of a search (`grep -f pats`), a Get-Content -Path value, a
    findstr /g: or /f: file and the other flag values that name a file it
    reads (_PATH_VALUE: `wc --files0-from=x`); and its input redirections
    (`< x`) and xargs -a files, the only paths of an xargs stage whose
    command is neither a reader nor a wrapper, and of read, mapfile and
    readarray. Every word after `--` is an operand. An output
    redirection (`> x`) is written, not read. After a computed command word
    (`computed`) every word that is not a flag may be a path."""
    paths = _stage_paths(tokens, utility, computed)
    return [p for p in paths if p != "-"]


def _stage_paths(tokens: _Core, utility: str, computed: bool) -> list[str]:
    """_path_operands before a `-` (stdin) is dropped."""
    own = [tokens[0], *(t for t in tokens[1:] if type(t) is _Token)]
    inputs = [c for t in tokens if isinstance(t, _Input) for c in _path_candidates(t)]
    if computed:
        return _operands(["", *own]) + inputs
    if utility in _STDIN_READERS:
        return inputs
    if tokens.xargs and utility not in _READERS and utility not in WRAPPERS:
        # xargs reads these; a command that is not a reader only prints the
        # words it is given (`xargs printf '%s\n' < x`). A wrapper's words
        # may hold a reader's (`xargs -a x nice cat f`).
        return inputs
    if _search_family(utility):
        positional, pattern, files = _parse_search(own, utility)
        return [own[i] for i in positional if i not in pattern] + files + inputs
    if utility == "find":
        return _find_roots(own) + inputs
    if utility in ("select-string", "sls", "gc", "get-content"):
        table = _SELECT_VALUES if utility in ("select-string", "sls") else _GC_VALUES
        pattern = _pattern_indices(own, utility)
        out: list[str] = []
        i = 1
        while i < len(own):
            word = own[i]
            i += 1
            name = _ps_value_flag(word, table)
            if name and name not in ("path", "literalpath"):
                i += ":" not in word
            elif word.startswith("-"):
                out.extend(_path_candidates(word))  # -Path:x
            elif i - 1 not in pattern:
                out.append(word)
        return out + inputs
    if utility == "findstr":
        switches = [t for t in own[1:] if _SWITCH_RE.fullmatch(t)]
        plain = _operands(own, utility)
        explicit = any(s.lower().startswith(("/c:", "/g:")) for s in switches)
        files = [s.split(":", 1)[1] for s in switches if s.lower().startswith(("/g:", "/f:"))]
        return (plain if explicit else plain[1:]) + files + inputs
    path_flags = _PATH_VALUE.get(utility, frozenset())
    if utility in _DUMP_VALUE:
        flags = _DUMP_VALUE[utility]
        out = []
        i = 1
        while i < len(own):
            word = own[i]
            i += 1
            if word == "--":
                out.extend(own[i:])  # every word after it is a file
                break
            if utility in ("less", "more") and word.startswith("+"):
                continue  # a command for the pager (`less +F x`)
            if not word.startswith("-") or word == "-":
                out.append(word)
                continue
            flag, value = _value_of(word, flags, utility not in _WHOLE_OPTIONS)
            if flag is not None and value is None and i < len(own):
                value = own[i]
                i += 1
            if flag in path_flags and value:
                out.append(value)
        return out + inputs
    found = []
    for k, word in enumerate(own[1:], 1):
        flag, value = _value_of(word, path_flags)
        if flag is not None:
            value = value if value is not None else (own[k + 1] if k + 1 < len(own) else "")
            found += [value] if value else []
    return _operands(own, utility) + found + inputs


# ---------------------------------------------------------------------------
# Recursion
# ---------------------------------------------------------------------------

def _recursive_roots(tokens: list[str], utility: str, base: str, exists=os.path.exists) -> list[str] | None:
    """Directories a recursive content search or listing in this stage
    walks, each once, or None when the stage does not recurse. Flag values
    are not roots (`rg -C 2 KEY`, `gci -Recurse -Depth 3`). For
    grep/rg/ag/ack, a root that does not exist on disk (`exists`) may be a
    flag value this parse missed, so the cwd is searched as well. The roots
    and the pattern are read from the stage's own words: a redirection
    target is not a root, and the words its substitutions print and its
    ${...} operands are roots of their own (`grep -r KEY $(echo ..)`),
    never the pattern and never a missing root (`grep -rn "${PAT:-TODO}"
    src` searches src)."""
    roots = _roots(tokens, utility, base, exists)
    return None if roots is None else list(dict.fromkeys(roots))


def _roots(tokens: list[str], utility: str, base: str, exists) -> list[str] | None:
    """_recursive_roots before duplicates are dropped."""
    searches = utility in _ALWAYS_RECURSIVE or (utility in _GREP and _grep_recurses(tokens))
    if not searches and utility not in ("tree", "find", "findstr") and utility not in _LISTERS:
        return None  # checked for every base: nothing else walks a tree
    own = [tokens[0], *(t for t in tokens[1:] if type(t) is _Token)]
    printed = [t for t in tokens[1:] if type(t) is str]
    if searches:
        positional, pattern, _ = _parse_search(own, utility)
        roots = [own[i] for i in positional if i not in pattern] or ["."]
        if any(
            not _escaped(r) and not set("*?[") & set(r) and not exists(absolute_path(r, base))
            for r in dict.fromkeys(roots)
        ):
            roots.append(".")
        return roots + printed
    if utility == "find":
        return (_find_roots(own) or ["."]) + printed
    plain = _operands(own, utility)
    if utility == "tree":
        return (plain or ["."]) + printed
    switches = [t.lower() for t in tokens[1:] if _SWITCH_RE.fullmatch(t)]
    if utility == "findstr":
        if not any("s" in s.split(":")[0] for s in switches):
            return None
        specs = plain if any(s.startswith(("/c:", "/g:")) for s in switches) else plain[1:]
        return ([os.path.dirname(s) or "." for s in specs] or ["."]) + printed
    flags = [t for t in tokens[1:] if t.startswith("-")]
    recurses = any(f.lower() in _PS_RECURSE or (not f.startswith("--") and "R" in f) for f in flags) or "/s" in switches
    if not recurses:
        return None
    return ([(os.path.dirname(a) if set("*?[") & set(a) else a) or "." for a in plain] or ["."]) + printed


def _lists_cwd(tokens: list[str], utility: str) -> bool:
    """A listing with no path argument lists the cwd (`cd vault && ls`). A
    redirection target is not one (`ls 2>/dev/null`, `ls > out.txt`)."""
    if utility not in _LIST_UTILITIES or utility == "wc":
        return False  # wc with no file counts stdin
    return not _operands([t for t in tokens if not isinstance(t, _Redir)], utility)


def _utility(core: _Core) -> str:
    """The command name of a stage. A stage that runs no command gets a
    fixed label, never its target's name: _REDIRECTED when it reads an input
    redirection (`{ cat; } < x`, `exec < x`), else _TARGET (`> x`); a match
    in it is reported by the word that matched (_commandless_labels)."""
    if isinstance(core[0], _Redir):
        return _REDIRECTED if core.has_input else _TARGET
    return command_name(core[0])


def _commandless_labels(core: list[str]) -> dict:
    """For a stage that runs no command, the fixed label of each path
    candidate by the word it comes from, the first one winning: _REDIRECTED
    for the input redirection it reads, _TARGET for another redirection
    target, _COMPUTED for a word a substitution prints or a ${...} operand."""
    labels: dict = {}
    for t in core:
        label = _REDIRECTED if isinstance(t, _Input) else _TARGET if isinstance(t, _Redir) else _COMPUTED
        for c in (t, *_path_candidates(t)):
            labels.setdefault(c, label)
    return labels


def _reader(core: _Core, utility: str) -> str | None:
    """The match for a stage that prints what it reads or lists, else None:
    a reading or listing utility, a redirection with no command
    (_REDIRECTED), or read, mapfile or readarray holding an input
    redirection (`read x < f`), reports its utility; an xargs stage holding
    an input redirection or an -a file reports "xargs" (_path_name), which
    reads the file and gives its words to the command it runs, or echoes
    them with none (`xargs echo < x`, `xargs -a x printf '%s'`, `xargs < x`)."""
    if utility in _READERS or utility is _REDIRECTED:
        return utility
    if utility in _STDIN_READERS and core.has_input:
        return utility
    if core.xargs and core.has_input:
        return _path_name("xargs", core.xargs)
    return None


def _ignores_gitignore(tokens: list[str]) -> bool:
    """`-u` (in any short-flag cluster), `--no-ignore*` or `--unrestricted`
    among the stage's flags."""
    return any(
        f.startswith("--no-ignore") or f == "--unrestricted" or (not f.startswith("--") and "u" in f[1:].lower())
        for f in tokens[1:]
        if f.startswith("-")
    )


def _reaches_vault(
    direct: list[tuple[list[str], str, str]], base: str, vaults, vg, forms, inside, exists=os.path.exists, relative_only=False
) -> str | None:
    """The label of the first recursive stage of `direct` ((tokens, utility,
    label)) rooted at or under a vault, or at an ancestor of one, its
    default root `.` included (`cd vault && grep -r KEY`), else None. `vg`
    is the loaded vault_guard module; `forms(root, base)` is vg.path_forms,
    `inside(root, base)` the at-or-under check on those forms
    (vg.covers_vault) and `exists` os.path.exists, all counted by the
    caller. With `relative_only` the absolute roots are skipped: they were
    checked from the cwd and name the same place from every base."""
    for tokens, utility, label in direct:
        roots = _recursive_roots(tokens, utility, base, exists)
        if roots is None:
            continue
        if relative_only:
            roots = [r for r in roots if not _ABSOLUTE.match(r)]
        # A walk that starts in a vault reads it whatever .gitignore says.
        if any(inside(root, base) for root in roots):
            return label
        # rg/ag skip the gitignored in-project vault unless told not to.
        honours_gitignore = utility in _GITIGNORE_AWARE and not _ignores_gitignore(tokens)
        reachable = [v for v in vaults if not (v.in_project and honours_gitignore)]
        if any(vg.above_vault(forms(root, base), v) for root in roots for v in reachable):
            return label
    return None


def _matches_dump_command(command: str, cwd: str | None = None) -> str | None:
    """Return the matched utility name if a pipeline in `command` names a
    vault path in a stage (print and test commands: in a redirection), or
    runs a content-reading, listing or counting utility that names a vault
    path anywhere in its pipeline or recurses from, at or under one, else
    None. The match is the label of the stage that reads, lists or walks
    the vault path (the pipeline's reader for a stage that reads nothing):
    _COMPUTED for a command word known only at run time, _REDIRECTED,
    _TARGET or _COMPUTED for a stage with no command, by the word that
    matched, _PIPED for a stage beside one that is the only reader, "xargs"
    for a file xargs reads, and for a name read from a command word that is
    a path (_PathName, settled at the end) _RUNS when that file is at or
    under a vault and _BY_PATH when the check cannot place it, never that
    word's name; a command word under a vault by name is _RUNS too. A
    command the check cannot follow gets a marker of its own: _NESTED
    (nesting depth), _BRACES (brace expansion), _DIRS (the base caps) or
    _UNRESOLVED (an unknown working directory). Substitutions and nested
    shells are walked, and every path is resolved against every directory
    the command may run in (see module docstring)."""
    try:
        readings = _pipelines(command)
    except NestingLimit:
        return _NESTED
    except _TooManyWords:
        return _BRACES
    start = os.path.normpath(cwd or os.getcwd())
    per_reading, unknown = _moves(readings)
    vg = vaults = None
    # Path resolution (realpath) is the costly step, and the readings and
    # the bases repeat most paths, so each absolute path is resolved once.
    resolved: dict = {}  # absolute path -> inside a vault
    forms_of: dict = {}  # absolute path -> vault_guard.path_forms
    spent = 0  # cost of the checks against bases other than the cwd

    def charge(base: str, units: int) -> None:
        nonlocal spent
        if base != start:
            spent += units
            if spent > MAX_BASE_COST:
                raise _TooManyDirs

    def inside(path: str, base: str) -> bool:
        key = absolute_path(path, base)
        if key in resolved:
            charge(base, 1)
        else:
            resolved[key] = vg.covers_vault(forms(path, base), vaults)
        return resolved[key]

    def forms(path: str, base: str) -> list:
        key = absolute_path(path, base)
        charge(base, 1 if key in forms_of else 1 + _depth(key))
        if key not in forms_of:
            forms_of[key] = vg.path_forms(path, base)
        return forms_of[key]

    def exists_from(base: str):
        def exists(path: str) -> bool:
            charge(base, 1 + _depth(path))
            return os.path.exists(path)

        return exists

    found_bases = None  # _bases(per_reading, start), computed on first use

    def bases() -> tuple:
        nonlocal found_bases
        if found_bases is None:
            found_bases = _bases(per_reading, start)
        return found_bases

    def load_vaults() -> list:
        """The vault directories, read once (vg.vault_dirs reads .env or its cache)."""
        nonlocal vaults
        if vaults is None:
            vaults = vg.vault_dirs()
        return vaults

    def place(word) -> bool | None:
        """Whether a command word that is a path (_PathName.word) is at or
        under a vault: True from the cwd or another directory the command may
        run in, None when the check cannot follow them all (past the base
        caps or MAX_BASE_COST, a cd to a run-time directory, a path under ~-
        or a stack entry), else False."""
        if not load_vaults():
            return False
        relative = not _ABSOLUTE.match(word)
        found, capped = bases() if relative else ([start], False)
        try:
            if any(inside(word, base) for base in found):
                return True
        except _TooManyDirs:
            return None
        return None if relative and (capped or unknown or _TILDE_UNKNOWN.match(word)) else False

    def settle(match):
        """The match as reported: a name read from a command word that is a
        path (_PathName) is _RUNS when that file is at or under a vault,
        _BY_PATH when the check cannot place it, else the plain name."""
        if not isinstance(match, _PathName):
            return match
        placed = place(match.word)
        return _RUNS if placed else _BY_PATH if placed is None else str(match)

    def local(pipeline) -> tuple:
        """(match, rest) for one pipeline: the name rule, then the location
        rule from the cwd, which also settles every absolute path. `rest`
        holds what the other bases still have to check, or is None."""
        nonlocal vg
        # A name read from a command word that is a path is a _PathName.
        utilities = [_path_name(_utility(core), core[0]) for core, _, _ in pipeline]
        readers = [_reader(core, u) for (core, _, _), u in zip(pipeline, utilities)]
        # `hit` is the pipeline's reader, which a stage that reads nothing may
        # feed. A commandless input redirection reads only its own file.
        hit = next((r for r in readers if r and r is not _REDIRECTED), None)
        # A computed command word may be any reader.
        if not hit and any(computed for _, _, computed in pipeline):
            hit = _COMPUTED
        # A shell that xargs runs reads the words it is given
        # (`echo x | xargs -I{} sh -c 'cat {}'`).
        if not hit:
            hit = next((u for (_, via_xargs, _), u in zip(pipeline, utilities) if via_xargs and u in _LINE_RUNNERS), None)
        if not hit and any(r is _REDIRECTED for r in readers):
            hit = _PIPED
        # The name rule needs the text "vault" in some word, as parsed (an
        # escape or a brace can split it in the raw command).
        if not hit and not any("vault" in t.lower() for core, _, _ in pipeline for t in (*core, *core.skipped)):
            return None, None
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
        # (`echo private_vault/x | xargs cat`). A match is the label of the
        # stage that names, reads, lists or walks the vault path: its own
        # read (its reader, or _COMPUTED for a command word known only at run
        # time). A stage that reads nothing is checked for the pipeline's
        # reader, which it may feed, and reported by it (_PIPED when the only
        # reader is a commandless input redirection): its own command word
        # may be a file under a vault. A word under the vault by name is
        # reported by a fixed label, and a name read from a command word that
        # is a path is settled once the match is known (settle).
        feeds = any(via_xargs for _, via_xargs, _ in pipeline)
        owns = [reader or (_COMPUTED if computed else None) for (_, _, computed), reader in zip(pipeline, readers)]
        labels = [own or hit or u or _COMPUTED for own, u in zip(owns, utilities)]
        named: dict = {}  # path candidate -> the label of the first stage naming it
        # The paths the stages that read or list take (those of a stage with
        # a computed command word, and those of every stage when one feeds
        # xargs): the ones an unknown cwd makes unknown.
        reads: list[str] = []
        read_by: dict = {}
        for (core, _, computed), utility, own, label in zip(pipeline, utilities, owns, labels):
            if utility in _CD and not hit:
                continue
            # A stage that runs no command is reported by the word that matched.
            commandless = isinstance(core[0], _Redir)
            by_word, default = (_commandless_labels(core), _COMPUTED) if commandless else ({}, label)
            # Running a file under a vault (./private_vault/run.sh) is a read,
            # named like a wrapper, xargs or a keyword too (./private_vault/sudo).
            if vg.names_vault_operand(core[0]):
                if commandless:
                    return by_word[core[0]], None
                return (own if own in (_COMPUTED, "xargs") else _RUNS), None
            if any(vg.names_vault_operand(w) for w in core.skipped):
                return _RUNS, None
            candidates, flags = _name_args(core, utility, full=bool(hit))
            matched = next((c for c in (*candidates, *flags) if vg.names_vault_operand(c)), None)
            if matched is not None:
                return by_word.get(matched, default), None
            # After a computed command word, the next word may be an operand;
            # a stage with no command is checked for the input it reads first.
            first = _path_candidates(core[0]) if computed or isinstance(core[0], _Input) else []
            for c in first + candidates:
                named.setdefault(c, by_word.get(c, default))
            if feeds or own:
                operands = _path_operands(core, utility, computed)
                reads += operands
                for c in operands:
                    read_by.setdefault(c, by_word.get(c, default))
        if not hit or not load_vaults():
            return None, None
        # Stages that run their own operands; an xargs stage gets them on stdin.
        direct = [(core, u, label) for (core, via_xargs, _), u, label in zip(pipeline, utilities, labels) if not via_xargs]
        lists = next((label for core, u, label in direct if _lists_cwd(core, u)), None)
        paths = list(dict.fromkeys([*named, *reads]))
        for c in paths:
            if inside(c, start):
                return named.get(c) or read_by[c], None
        if lists and inside(".", start):
            return lists, None
        walker = _reaches_vault(direct, start, vaults, vg, forms, inside)
        if walker:
            return walker, None
        if not _relative_reads(paths, direct, start):
            return None, None
        relative = [(c, named.get(c) or read_by[c]) for c in paths if not _ABSOLUTE.match(c)]
        return None, (relative, reads, direct, lists)

    def elsewhere(rest, bases: list[str]) -> str | None:
        """The location rule from the bases other than the cwd, for the
        relative paths and roots `rest` (from local) left."""
        relative, _, direct, lists = rest
        for base in bases[1:]:
            for c, label in relative:
                if inside(c, base):
                    return label
            if lists and inside(".", base):
                return lists
            walker = _reaches_vault(direct, base, vaults, vg, forms, inside, exists_from(base), relative_only=True)
            if walker:
                return walker
        return None

    def unresolved(rest) -> bool:
        """A cd to a directory known only at run time, or a path under one
        (`~-/x`), with a relative path in a read or listing: it may be
        anywhere, a vault included."""
        _, reads, direct, _ = rest
        return (unknown or any(_TILDE_UNKNOWN.match(p) for p in reads)) and _relative_reads(reads, direct, start)

    # A plain vault read is reported as such, before the unknown-cwd and the
    # base-cap reasons: first from the cwd, then from the other bases (only
    # the absolute cd targets when the command is past the caps).
    pending = []
    for pipeline in _flatten(readings):
        match, rest = local(pipeline)
        if match:
            return settle(match)
        if rest:
            pending.append(rest)
    found, capped = bases() if pending else ([], False)
    try:
        match = next((m for m in (elsewhere(rest, found) for rest in pending) if m), None)
    except _TooManyDirs:
        match, capped = None, True
    if match:
        return settle(match)
    if any(unresolved(rest) for rest in pending):
        return _UNRESOLVED
    return _DIRS if capped else None


def evaluate(data) -> str | None:
    """The match for a shell call, else None: a utility name (or a fixed
    label: _COMPUTED, _REDIRECTED, _PIPED, _TARGET, _RUNS, _BY_PATH) for a
    vault read, or a marker for a command the check cannot follow (_NESTED,
    _BRACES, _DIRS, _UNRESOLVED; see reason). An unusable payload is allowed
    through, as an unparseable one is."""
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
            f"may run in, {MAX_BASE_STEPS} cd combinations tried, or path checks "
            f"against them costing over {MAX_BASE_COST} units, one per path "
            "component), so it is denied rather than allowed unchecked. Split "
            "it into simpler commands or use absolute paths. See "
            ".claude/hooks/secret_dump_guard.py."
        )
    if isinstance(matched_utility, _UnknownDir):
        return (
            "Vault Privacy Rule (#188): this command cannot resolve the working "
            "directory: it may move to a directory known only at run time (a "
            "cd, pushd, sudo -D or env -C to $X, $(...), an xargs replace "
            "string, -, + or a stack entry; a bare pushd; a popd past the "
            "directories it pushed), or it names a path under ~- or a stack "
            "entry (~1). So a relative path in a read or listing may be inside "
            "a vault and is denied. Use absolute paths, or a literal directory "
            "in place of the run-time one. See .claude/hooks/secret_dump_guard.py."
        )
    vault = "private_vault/ or the configured PRIVATE_VAULT_PATH"
    if matched_utility is _REDIRECTED:
        what = (
            f"an input redirection (`{{ cmd; }} < f`, `done < f`, `exec < f`) feeds a vault file ({vault}) "
            "to the commands that read it, which would put vault content into this transcript."
        )
    elif matched_utility is _TARGET:
        what = f"a redirection target in this command is a vault path ({vault})."
    elif matched_utility is _RUNS:
        what = f"this command runs a file under a vault ({vault}), which may put vault content into this transcript."
    elif matched_utility is _PIPED:
        what = f"a command in a pipeline that reads an input redirection names a vault path ({vault})."
    elif matched_utility in _STDIN_READERS:
        what = (
            f"'{matched_utility}' in a pipeline that names or reads a vault path ({vault}): read, mapfile "
            "and readarray load a file into variables, which a later command may print into this transcript."
        )
    else:
        what = (
            f"'{matched_utility}' against a vault path ({vault}, named, or reached by a "
            "recursive search or listing that starts at, under or above it) would put vault "
            "content or entry names (record IDs) into this transcript."
        )
    return (
        f"Vault Privacy Rule (#188): {what} This is a known-form prevention check, not a "
        "guarantee -- see .claude/hooks/secret_dump_guard.py. Inspect vault data in a "
        "separate terminal; existence checks (Test-Path, test -d) are allowed."
    )


def main():
    run_hook("secret_dump_guard", evaluate, reason)


if __name__ == "__main__":
    main()
