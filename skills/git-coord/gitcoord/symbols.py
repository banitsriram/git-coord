"""Where functions and classes start and end, for claims like app.py#login. Pure.

ponytail: a line-based heuristic, not a parser. Covers the common shapes in Python, JS/TS, Go, Rust, Java,
Kotlin, C#, Swift, Ruby, PHP and C/C++. A symbol it can't find guards nothing, and the caller falls back to
whole-file rules whenever a change can't be placed. Add a real parser per language only if this misleads."""
import re

MODS = (r"(?:(?:export|default|declare|pub(?:\([^)]*\))?|public|private|protected|internal|static|final|abstract|"
        r"async|override|open|inline|virtual|unsafe|extern|sealed|partial|readonly|const(?=\s+fn))\s+)*")
DEF = re.compile(r"^\s*" + MODS + r"(?:def|class|function\*?|interface|type|enum|struct|union|trait|impl|fn|func|fun|"
                 r"module|record|object|protocol|extension|namespace)\s+(?:<[^>]*>\s*)?"
                 r"(?:\(\s*\w+\s+\*?(\w+)[^)]*\)\s*)?(?:self\.)?([A-Za-z_$][\w$]*)")
ARROW = re.compile(r"^\s*" + MODS + r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s+)?"
                   r"(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)")
METHOD = re.compile(r"^\s*" + MODS + r"(?:[\w<>\[\],.?*&:]+\s+)*?([A-Za-z_~]\w*)\s*(?:<[^>]*>)?\s*\(([^)]*)\)?")
KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "else", "do", "try", "new", "sizeof", "elif",
            "unless", "until", "case", "when", "with", "using", "lock", "foreach", "typeof", "await", "yield",
            "throw", "delete", "in", "of", "not", "and", "or", "match", "loop", "defer", "go", "select"}


def _indent(line):
    return len(line) - len(line.lstrip(" \t"))


def _kind(path):
    if path.endswith((".py", ".pyi")):
        return "indent"
    if path.endswith((".rb", ".rake")):
        return "ruby"
    return "brace"


def _definition(lines, i, kind):
    line = lines[i]
    m = DEF.match(line)
    if m:
        return f"{m.group(1)}.{m.group(2)}" if m.group(1) else m.group(2)
    if kind != "brace":
        return None
    m = ARROW.match(line)
    if m:
        return m.group(1)
    m = METHOD.match(line)
    if not m or m.group(1) in KEYWORDS or line.rstrip().endswith(";") or "=>" in line:
        return None
    if any(q in (m.group(2) or "") for q in "\"'`"):
        return None  # a call with a string argument, like describe("x", ...)
    first = line.split()[0] if line.split() else ""
    if first in KEYWORDS:
        return None
    nxt = next((x.strip() for x in lines[i + 1:i + 3] if x.strip()), "")
    return m.group(1) if "{" in line[m.end(1):] or nxt.startswith("{") else None


def _indent_end(lines, i):
    n, end = _indent(lines[i]), i
    for k in range(i + 1, len(lines)):
        s = lines[k].strip()
        if not s:
            continue
        if _indent(lines[k]) <= n and not s.startswith((")", "]", "}")):
            break
        end = k
    return end


def _ruby_end(lines, i):
    n = _indent(lines[i])
    if re.search(r";\s*end\b", lines[i]):
        return i
    for k in range(i + 1, len(lines)):
        s = lines[k].strip()
        if _indent(lines[k]) == n and re.match(r"end\b", s):
            return k
    return _indent_end(lines, i)


def _brace_end(lines, i):
    """The line where the block opened on or after line i closes; skips strings and comments."""
    depth, opened, block, tick = 0, False, False, False
    for k in range(i, min(len(lines), i + 5000)):
        line, j = lines[k], 0
        if not block and not tick and line.lstrip().startswith("#"):
            continue  # preprocessor lines and attributes
        while j < len(line):
            ch, two = line[j], line[j:j + 2]
            if block:
                if two == "*/":
                    block, j = False, j + 2
                    continue
            elif tick:
                if ch == "\\":
                    j += 1
                elif ch == "`":
                    tick = False
            elif two == "/*":
                block, j = True, j + 2
                continue
            elif two == "//":
                break
            elif ch == "`":
                tick = True
            elif ch == '"':
                j += 1
                while j < len(line) and line[j] != '"':
                    j += 2 if line[j] == "\\" else 1
            elif ch == "'":
                close = re.match(r"'(?:\\.|[^'\\]){1,6}'", line[j:])
                if close:  # a char literal; a lone ' is a Rust lifetime or an apostrophe
                    j += close.end() - 1
            elif ch == "{":
                depth, opened = depth + 1, True
            elif ch == "}":
                depth -= 1
                if opened and depth == 0:
                    return k
            elif ch == ";" and not opened and depth == 0:
                return k  # a declaration with no body
            j += 1
        if not opened and k - i > 50:
            return i
    return i


def symbols(text, path):
    """{name: [(first line, last line), ...]}, 1-based and inclusive. Members are named Outer.inner."""
    lines = [x.rstrip("\r") for x in text.split("\n")]
    kind = _kind(path)
    end_of = {"indent": _indent_end, "ruby": _ruby_end, "brace": _brace_end}[kind]
    found = []
    for i in range(len(lines)):
        name = _definition(lines, i, kind)
        if name:
            found.append((i + 1, end_of(lines, i) + 1, name))
    out, stack = {}, []
    for start, end, name in sorted(found, key=lambda x: (x[0], -x[1])):
        while stack and stack[-1][1] < start:
            stack.pop()
        full = f"{stack[-1][2]}.{name}" if stack and "." not in name else name
        stack.append((start, end, full))
        out.setdefault(full, []).append((start, end))
    return out


def chain(syms, line):
    """The symbols that contain line, outermost first."""
    hits = [(e - s, name) for name, ranges in syms.items() for s, e in ranges if s <= line <= e]
    return [name for _, name in sorted(hits, key=lambda x: -x[0])]


def changed_lines(text, old):
    """The lines an Edit replacing old would change, or None when old isn't found exactly once."""
    if not old or text.count(old) != 1:
        return None
    start = text[:text.index(old)].count("\n") + 1
    return range(start, start + old.count("\n") + 1)
