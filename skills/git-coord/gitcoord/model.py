"""The coord branch's file formats, claim paths and durations. Pure: no git, no clock."""
import calendar
import fnmatch
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List

PRIORITY = {"high": 2, "normal": 1, "low": 0}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
MAX_MESSAGES = 20
MAX_DONE = 5
MAX_MSG = 500  # characters
UNTIL = "%Y-%m-%dT%H:%MZ"


@dataclass
class Claim:
    path: str
    until: str
    task: str = ""
    after: str = ""  # a commit with someone else's finished work on this path, which I must have first
    on: str = ""  # the remote branch that has it
    has: str = ""  # git's id of the path's content in that commit: matches after a squash or rebase merge
    est: int = 0  # minutes the holder first estimated
    since: int = 0  # when it was granted (epoch)


@dataclass
class Landed:
    """Finished work an agent let go of: whoever holds the path next needs this commit first."""
    path: str
    sha: str
    branch: str
    when: int
    obj: str = ""  # git's id of the path's content at sha


@dataclass
class Request:
    seq: int
    paths: List[str]
    minutes: int
    task: str = ""


@dataclass
class Agent:
    name: str
    status: str = "idle"
    task: str = ""
    note: str = ""
    where: str = ""
    claims: List[Claim] = field(default_factory=list)
    waiting: List[Request] = field(default_factory=list)
    messages: List[str] = field(default_factory=list)
    done: List[str] = field(default_factory=list)
    landed: List[Landed] = field(default_factory=list)
    uses: List["Use"] = field(default_factory=list)
    timings: List[str] = field(default_factory=list)  # "estimate actual" in minutes, for the last tasks


@dataclass
class Use:
    """A path my work depends on but doesn't change: I'm told when someone finishes work on it."""
    path: str
    since: int


@dataclass
class Task:
    id: str
    title: str
    status: str = "open"
    priority: str = "normal"
    blocked_by: List[str] = field(default_factory=list)
    body: str = ""


@dataclass
class State:
    agents: Dict[str, Agent] = field(default_factory=dict)
    tasks: Dict[str, Task] = field(default_factory=dict)
    activity: Dict[str, float] = field(default_factory=dict)  # last active epoch per agent


AGENT_SCALARS = ("status", "task", "note", "where")
AGENT_LISTS = ("claims", "waiting", "messages", "done", "landed", "uses", "timings")


def _sections(lines):
    """`key: value` scalars and `key:` + `- item` lists, from lines after the heading."""
    scalars, lists, key = {}, {}, None
    for line in lines:
        s = line.strip()
        if s.startswith("- ") and key:
            lists[key].append(s[2:].strip())
        elif ":" in s and not s.startswith("#"):
            k, v = (x.strip() for x in s.split(":", 1))
            k = k.lower()
            if v:
                scalars[k], key = v, None
            else:
                lists[k], key = [], k
        elif s:
            key = None
    return scalars, lists


def _parse_claim(item):
    parts = [p.strip() for p in item.split(" | ")]
    c = Claim(parts[0], "")
    for p in parts[1:]:
        k, _, v = p.partition(" ")
        if k == "until":
            c.until = v
        elif k == "task":
            c.task = v
        elif k in ("est", "since") and v.isdigit():
            setattr(c, k, int(v))
        elif k == "after":
            c.after, _, rest = v.partition(" on ")
            c.on, _, c.has = rest.partition(" has ")
    return c


def _parse_landed(item):
    parts = [p.strip() for p in item.split(" | ")]
    if len(parts) < 4 or not parts[3].isdigit():
        return None
    return Landed(parts[0], parts[1], parts[2], int(parts[3]), parts[4] if len(parts) > 4 else "")


def _parse_request(item):
    parts = [p.strip() for p in item.split(" | ")]
    r = Request(int(parts[0].lstrip("#")), [x.strip() for x in parts[1].split(",") if x.strip()], 30)
    for p in parts[2:]:
        k, _, v = p.partition(" ")
        if k == "for":
            r.minutes = parse_duration(v)
        elif k == "task":
            r.task = v
    return r


def parse_agent(name, text):
    scalars, lists = _sections(text.splitlines()[1:])
    a = Agent(name, **{k: scalars.get(k, "") for k in AGENT_SCALARS})
    a.status = a.status or "idle"
    a.claims = [_parse_claim(i) for i in lists.get("claims", [])]
    a.waiting = [_parse_request(i) for i in lists.get("waiting", [])]
    a.messages, a.done = lists.get("messages", []), lists.get("done", [])
    a.landed = [x for x in map(_parse_landed, lists.get("landed", [])) if x]
    a.timings = lists.get("timings", [])
    a.uses = [Use(p.strip(), int(w.removeprefix("since").strip() or 0)) for p, _, w in
              (u.partition(" | ") for u in lists.get("uses", [])) if w.removeprefix("since").strip().isdigit()]
    return a


def one_line(s):
    """Values are one line each: a newline in a note or message could otherwise forge claim lines."""
    return " ".join(str(s).split())


def render_agent(a):
    out = [f"# {a.name}"] + [f"{k}: {one_line(getattr(a, k))}".rstrip() for k in AGENT_SCALARS]
    out.append("claims:")
    out += [f"- {one_line(c.path)} | until {c.until}" + (f" | task {one_line(c.task)}" if c.task else "")
            + (f" | est {c.est} | since {c.since}" if c.est else "")
            + (f" | after {one_line(c.after)} on {one_line(c.on)}" + (f" has {one_line(c.has)}" if c.has else "")
               if c.after else "") for c in a.claims]
    out.append("waiting:")
    out += [f"- #{r.seq} | {', '.join(one_line(p) for p in r.paths)} | for {r.minutes}m"
            + (f" | task {one_line(r.task)}" if r.task else "") for r in a.waiting]
    out.append("messages:")
    out += [f"- {one_line(m)}" for m in a.messages]
    out.append("done:")
    out += [f"- {one_line(d)}" for d in a.done]
    out.append("landed:")
    out += [f"- {one_line(x.path)} | {one_line(x.sha)} | {one_line(x.branch)} | {x.when}"
            + (f" | {one_line(x.obj)}" if x.obj else "") for x in a.landed]
    out.append("uses:")
    out += [f"- {one_line(u.path)} | since {u.since}" for u in a.uses]
    out.append("timings:")
    out += [f"- {one_line(x)}" for x in a.timings]
    return "\n".join(out) + "\n"


def parse_task(id_, text):
    lines = text.splitlines()
    title = lines[0].lstrip("# ").split(":", 1)[-1].strip() if lines else ""
    head, body = lines[1:], []
    if "" in head:
        i = head.index("")
        head, body = head[:i], head[i + 1:]
    scalars, _ = _sections(head)
    return Task(id_, title, status=scalars.get("status", "open"), priority=scalars.get("priority", "normal"),
                blocked_by=[b for b in re.split(r"[,\s]+", scalars.get("blocked_by", "")) if b],
                body="\n".join(body).strip())


def render_task(t):
    out = [f"# {t.id}: {one_line(t.title)}", f"status: {t.status}", f"priority: {t.priority}"]
    if t.blocked_by:
        out.append(f"blocked_by: {', '.join(one_line(b) for b in t.blocked_by)}")
    if t.body:
        out += ["", t.body]
    return "\n".join(out) + "\n"


UNITS = {"h": 60, "hr": 60, "hrs": 60, "hour": 60, "hours": 60,
         "m": 1, "min": 1, "mins": 1, "minute": 1, "minutes": 1}


def parse_duration(s):
    """Minutes from 40m, 2h, 1h30m, and the ways people (and models) also write them: 40, "40 min", "1 hour"."""
    t = (s or "").strip().lower()
    parts = re.findall(r"(\d+)\s*([a-z]+)", t)
    if t.isdigit():
        minutes = int(t)
    elif parts and not re.sub(r"(\d+)\s*([a-z]+)", "", t).strip() and all(u in UNITS for _, u in parts):
        minutes = sum(int(n) * UNITS[u] for n, u in parts)
    else:
        minutes = 0
    if minutes <= 0:
        raise ValueError(f"not a duration: {s!r} (use 40m, 2h or 1h30m)")
    return minutes


def fmt_until(epoch):
    return time.strftime(UNTIL, time.gmtime(epoch))


def until_epoch(s):
    return calendar.timegm(time.strptime(s, UNTIL))


def norm_claim(raw):
    """A claim as a repo-relative / path, however it was typed (src\\auth\\, ./src, /src, trailing comment)."""
    p = raw.split(" #")[0].strip().replace("\\", "/")
    return p.removeprefix("./").strip("/")


def fold(path):
    return unicodedata.normalize("NFC", path).lower()


def _glob(p):
    return any(ch in p for ch in "*?[")


def _literal(g):
    """The directory a glob can't match outside of: docs/*.md -> docs."""
    head = re.split(r"[*?\[]", g, 1)[0]
    return head[:head.rfind("/")] if "/" in head else ""


def _under(p, d):
    return d == "" or p == d or p.startswith(d + "/")


def split_claim(claim):
    """app.py#login -> ("app.py", "login"); a plain path has no symbol (None)."""
    path, _, sym = claim.partition("#")
    return path, sym or None


def overlaps(a, b):
    """Could two claims touch the same lines? Symbols (file#name) of one file overlap only when one contains
    the other, like C and C.m."""
    (pa, sa), (pb, sb) = split_claim(a), split_claim(b)
    if not _paths_overlap(pa, pb):
        return False
    if sa is None or sb is None:
        return True
    return sa == sb or sa.startswith(sb + ".") or sb.startswith(sa + ".")


def _paths_overlap(a, b):
    """Could two claims touch the same file? Case-folded and NFC, so every OS agrees.
    ponytail: a glob is compared by its literal directory, so it may over-block, never under-block."""
    a, b = fold(a), fold(b)
    if _glob(a) and _glob(b):
        la, lb = _literal(a), _literal(b)
        return _under(la, lb) or _under(lb, la)
    if _glob(b):
        a, b = b, a
    if _glob(a):
        la = _literal(a)
        return fnmatch.fnmatchcase(b, a) or _under(b, la) or _under(la, b)
    return _under(a, b) or _under(b, a)


def covers(claim, rel, icase):
    """Does my claim cover this whole path? Compared the way this file system does. A symbol claim never does."""
    if "#" in claim:
        return False
    claim, rel = unicodedata.normalize("NFC", claim), unicodedata.normalize("NFC", rel)
    if icase:
        claim, rel = claim.lower(), rel.lower()
    if _glob(claim):
        return fnmatch.fnmatchcase(rel, claim)
    return rel == claim or rel.startswith(claim + "/")
