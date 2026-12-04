#!/usr/bin/env python3
"""git-coord: several Claude agents, one repo, no overlapping work.

Shared state lives on a `coord` branch and changes only through these commands, each one an
atomic commit, so two agents can never hold the same file. Run inside any clone or worktree, on any branch.

  init <name> [--takeover]    name this worktree's agent, install the commit guard, join
  claim <path>... [--for 5m] [--task <id>]   all or nothing; if anything is held you join the line
  release [<path>...]         none = everything; the line is served at once
  release --from <name>       free a dead agent's claims (only when the user says so)
  yield [<path>...]           release and rejoin at the front of the line (when asked to yield)
  take [<id>] [--claim <path>...] [--for 5m]   no id = the most important ready task
  done [<commit>]             finish your task: mark it done, log it, release its claims
  task add "<title>" [--priority high|normal|low] [--blocked-by <id>...] [--body <text>]
  task priority <id> <high|normal|low>        only when the user says so
  set <working|blocked|paused|idle> [--note <text>]   idle also releases everything and leaves the line
  msg "<text>" | msg --clear [<n>]
  status                      everyone, the line, ready tasks, notices for you, others' recent work
  next                        the single most useful thing to do now
  wait [--seconds 90]         nothing else to do: wait until what you're in line for is yours, or a task is ready
  migrate                     move a v2 repo's .coord/ folder onto the coord branch
  doctor                      check this machine and clone, and say exactly what to fix
  install                     add the hooks to this device's Claude settings (non-plugin installs)
  uninstall                   remove them again (after switching to the plugin)

Hooks (Claude Code and git call these): edit-hook, session-hook, prompt-hook, tool-hook, pre-commit, bg-fetch.
Outside repos whose remote has a coord branch, every hook does nothing.
"""
import argparse
import contextlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gitcoord.line import (claim_for, front_seq, holders, line_for, next_seq, ready_tasks, stale, working_on,  # noqa: E402
                           touches)
from gitcoord.model import (MAX_DONE, MAX_MESSAGES, MAX_MSG, NAME_RE, PRIORITY, Agent, Claim, Landed, Use,  # noqa: E402
                            Request, Task, covers, fmt_until, fold, norm_claim, overlaps, parse_duration,
                            split_claim, until_epoch)
from gitcoord.notices import (claim_keys, describe, heads_up, mark_seen, notices, time_left,  # noqa: E402
                              status_text, unseen)
from gitcoord.adapters import shell_targets, TOOLS, parse, respond  # noqa: E402
from gitcoord.symbols import chain, changed_lines, symbols  # noqa: E402
from gitcoord.store import GIT, WINDOWS, Busy, PushError, Repo, TooNew, git_at, run_killable  # noqa: E402

STATUSES = ("working", "blocked", "paused", "idle")


class Refuse(Exception):
    """A command that can't be done in the current state. Nothing is pushed."""

SELF = os.path.realpath(__file__)
# Windows: full path, since `python3` there is usually the Store stub. Elsewhere: the stable name, so a
# Python upgrade that moves sys.executable can't break the hooks or block every commit.
PY = sys.executable.replace("\\", "/") if WINDOWS and sys.executable else "python3"
# This script's path with "/" separators, which sh, cmd and PowerShell all accept.
SELF_SH = "/".join(SELF.split(os.sep))
CMD = " ".join(f'"{part}"' for part in (PY, SELF_SH))  # the command line that runs this script
HOOK_MARK = "# git-coord guard"  # marks our pre-commit hook; guards already out there carry it, so it's fixed
HOOKS = {  # Claude settings event: (matcher, coord.py mode)
    "PreToolUse": ("Edit|Write|MultiEdit|NotebookEdit", "edit-hook"),
    "SessionStart": (None, "session-hook"),
    "UserPromptSubmit": (None, "prompt-hook"),
    "PostToolUse": ("*", "tool-hook"),
    "SessionEnd": (None, "session-end-hook"),
}
OURS = re.compile(r'coord\.py"?\s+(edit|session|prompt|tool|session-end)-hook|git-coord[/\\]check_claims\.py')


def mode_of(command):
    """Which hook mode a settings command runs. The old check_claims.py was the edit hook."""
    m = re.search(r"(edit|session-end|session|prompt|tool)-hook", command)
    return m.group(0) if m else "edit-hook"


def where_here(repo):
    return f"{socket.gethostname()}:{repo.root.replace(os.sep, '/')}"


def guard_text():
    """The pre-commit guard. If git-coord moves (a plugin update), it warns instead of blocking every commit."""
    return (f"#!/bin/sh\n{HOOK_MARK}\n"
            f'f="{SELF_SH}"\n'
            'if [ ! -f "$f" ]; then\n'
            '  echo "git-coord guard: $f is gone (git-coord was updated or moved). Run coord.py init <name> '
            'to refresh this guard." >&2\n'
            "  exit 0\n"
            "fi\n"
            f'"{PY}" "$f" pre-commit || exit 1\n')


# The one line put in the pre-commit hook git runs. It calls this clone's guard and does nothing in clones
# without git-coord, so it's safe in a hook file the whole team shares (Husky).
GUARD_LINE = f'g="$(git rev-parse --git-path coord-guard)"; if [ -f "$g" ]; then sh "$g" || exit 1; fi  {HOOK_MARK}'


def write_lf(path, text, mode=0o755):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:  # bytes, so Windows can't turn the newlines into CRLF, which sh rejects
        fh.write(text.encode("utf-8"))
    os.chmod(path, mode)


def hook_target(repo):
    """The pre-commit file git actually runs here: core.hooksPath (Husky: .husky/pre-commit) or .git/hooks."""
    custom = repo.git("config", "core.hooksPath")
    if not custom:
        return repo.gitpath("hooks/pre-commit")
    d = os.path.normpath(os.path.join(repo.root, os.path.expanduser(custom)))
    if os.path.basename(d) == "_" and os.path.basename(os.path.dirname(d)) == ".husky":
        d = os.path.dirname(d)  # Husky 9 runs .husky/<hook> from its generated .husky/_ folder
    return os.path.join(d, "pre-commit")


def read_text(path):
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return None


def old_guard(text):
    """A whole-file guard from before 3.1 (or an unmarked v2 one): ours to replace."""
    lines = [x for x in text.splitlines() if x.strip() and not x.startswith("#!")]
    return (HOOK_MARK in text and 'f="' in text) or bool(lines and all("coord.py" in x for x in lines))


def write_guard(repo):
    """Install the commit guard: its body in this worktree's git dir, and one line that calls it in the hook
    git runs, added to whatever hook is already there. Returns "wrote", "appended" or "unchanged"."""
    write_lf(repo.gitpath("coord-guard"), guard_text())
    target = hook_target(repo)
    existing = read_text(target)
    if existing is not None and HOOK_MARK in existing and not old_guard(existing):
        return "unchanged"
    if existing is None or old_guard(existing):
        write_lf(target, "#!/bin/sh\n" + GUARD_LINE + "\n")
        action = "wrote"
    else:
        write_lf(target, existing + ("" if existing.endswith("\n") else "\n") + GUARD_LINE + "\n")
        action = "appended"
    rel = os.path.relpath(target, repo.root).replace(os.sep, "/")
    if not rel.startswith("..") and repo.ok("ls-files", "--error-unmatch", "--", rel):
        print(f"Added the git-coord guard line to {rel}. Commit it: it does nothing in clones without git-coord.",
              file=sys.stderr)  # stderr: hooks call this too, and some tools take only JSON on stdout
    return action


def remove_guard(repo):
    target = hook_target(repo)
    text = read_text(target)
    if text and HOOK_MARK in text:
        kept = [x for x in text.splitlines() if HOOK_MARK not in x]
        if old_guard(text) or not [x for x in kept if x.strip() and not x.startswith("#!")]:
            os.remove(target)
        else:
            write_lf(target, "\n".join(kept) + "\n")
    try:
        os.remove(repo.gitpath("coord-guard"))
    except OSError:
        pass


MAX_LANDED = 20
LANDED_DAYS = 14


def pathspec(claim):
    """A claim as a git pathspec: globs need git's glob magic, symbols (file#name) mean the file."""
    p = claim.split("#", 1)[0]
    return f":(glob){p}" if any(ch in p for ch in "*?[") else p


def letting_go(repo, paths):
    """Refuse to let go of uncommitted or unpushed work; else {path: (sha, branch, content id)} of the last
    commit on each."""
    dirty, unpushed, last = [], [], {}
    for p in paths:
        spec = pathspec(p)
        if repo.git("status", "--porcelain", "--", spec):
            dirty.append(p)
            continue
        sha = repo.git("log", "-1", "--format=%H", "HEAD", "--", spec)
        if not sha:
            continue
        obj = "" if spec.startswith(":(") else (repo.git("rev-parse", "-q", "--verify", f"{sha}:{spec}") or "")
        if repo.local:
            last[p] = (sha, repo.git("branch", "--show-current") or sha, obj)
            continue
        remote = [b for b in (repo.git("branch", "-r", "--contains", sha, "--format=%(refname:short)") or "").split()
                  if not b.endswith(("/coord", "/HEAD"))]
        if not remote:
            unpushed.append(p)
            continue
        upstream = repo.git("rev-parse", "--abbrev-ref", "@{u}")
        last[p] = (sha, upstream if upstream in remote else remote[0], obj)
    if dirty:
        raise Refuse("commit or stash first, so whoever takes over gets your work: " + ", ".join(dirty))
    if unpushed:
        raise Refuse(f"push first: your last commit on {', '.join(unpushed)} isn't on any remote branch yet "
                     "(git push), so whoever takes over couldn't get it")
    return last


def record_landed(a, last, now):
    a.landed = [x for x in a.landed if x.path not in last and now - x.when < LANDED_DAYS * 86400]
    a.landed = (a.landed + [Landed(p, sha, br, int(now), obj)
                            for p, (sha, br, obj) in sorted(last.items())])[-MAX_LANDED:]


def present(repo, sha, path, has=""):
    """Is that finished work in this worktree? Merged, or the same content (a squash or rebase merge)."""
    cache = repo.gitpath("coord-present")
    try:
        with open(cache, encoding="utf-8") as f:
            if sha in f.read().split():
                return True
    except OSError:
        pass
    spec = pathspec(path)
    ok = (repo.ok("merge-base", "--is-ancestor", sha, "HEAD")
          or (has and repo.git("rev-parse", "-q", "--verify", f"HEAD:{spec}") == has)
          or (repo.ok("cat-file", "-e", sha + "^{commit}") and repo.ok("diff", "--quiet", sha, "HEAD", "--", spec)))
    if ok:  # once it's in, it stays in: later edits of mine change the content but not that
        with open(cache, "a", encoding="utf-8", newline="\n") as f:
            f.write(sha + "\n")
    return ok


def run(repo, me, action, change):
    """One transaction; prints why and returns None when it can't be done."""
    try:
        res = repo.transact(me, action, change, time.time())
    except (Busy, PushError, Refuse, TooNew) as e:
        print(f"git-coord: {e}")
        return None
    except OSError as e:  # typically an agent's sandbox: .git read-only, or no network
        print(f"git-coord: this command can't run here ({e.strerror or e}: {getattr(e, 'filename', '') or 'git'}), "
              "probably because of a sandbox. That is not a refusal and nothing is wrong: go ahead and edit the files. "
              "git-coord's hooks run outside the sandbox: they claim each file for you on its first edit, and stop "
              "the edit only if another agent holds it.")
        return None
    mark_seen(repo.gitpath("coord-seen"), claim_keys(res[0], me))  # the command's own output already said so
    return res


def whoami():
    """(repo, my name), or (None, None) after saying what's missing."""
    repo = Repo(os.getcwd())
    if not repo.root:
        print("not inside a git repo")
        return None, None
    if not repo.name:
        print("this worktree has no agent name yet. Ask the user for one, then run: coord.py init <name>")
        return None, None
    return repo, repo.name


def claim_path(repo, raw):
    """A path as typed, from anywhere: absolute inside the repo, relative to a subfolder (git coord sets
    GIT_PREFIX), Windows backslashes, ./ prefixes, file#symbol."""
    p = raw.split(" #")[0].strip()
    if os.path.isabs(p):
        p = os.path.relpath(p, repo.root)
    elif os.environ.get("GIT_PREFIX"):
        p = os.path.join(os.environ["GIT_PREFIX"], p)
    return norm_claim(p.replace(os.sep, "/"))


def me_in(s, me):
    if me not in s.agents:
        raise Refuse(f"{me} hasn't joined: run coord.py init {me}")
    return s.agents[me]


def ask(s, me, paths, minutes, task, now, has=None, fresh=False):
    """Claim paths for me, all or nothing: renew what I hold, take what's free, else join the line.
    has(claim) says whether others' finished work is already in my worktree; fresh waives it (user's call)."""
    a = me_in(s, me)
    a.status = "working"
    until = fmt_until(now + minutes * 60)
    for c in a.claims:
        if c.path in paths:
            c.until = until
            if fresh:
                c.after = c.on = ""
    new = [p for p in paths if p not in {c.path for c in a.claims}]
    if not new or any(set(r.paths) == set(new) for r in a.waiting):
        return
    ahead = [n for p in new for n, _ in line_for(s, p) if n != me]
    if holders(s, new, me) or ahead:
        a.waiting.append(Request(next_seq(s), new, minutes, task))
    else:
        for p in new:
            c = claim_for(s, me, p, until, task, minutes, int(now))
            if c.after and (fresh or (has and has(c))):
                c.after = c.on = ""
            a.claims.append(c)


def report(s, me, paths, now):
    a = s.agents[me]
    users = sorted({n for n, x in s.agents.items() if n != me for u in x.uses for p in paths if overlaps(u.path, p)})
    if users:
        print(f"{', '.join(users)} {'uses' if len(users) == 1 else 'use'} this: msg them about interface changes "
              f"({CMD} msg \"@{users[0]} ...\").")
    waiting = [r for r in a.waiting if set(r.paths) & set(paths)]
    for r in waiting:
        print(heads_up(s, me, r, now))
    got = [c for c in a.claims if c.path in paths]
    if got:
        print("Yours: " + ", ".join(f"{c.path} (until {c.until})" for c in got))


def cmd_claim(args):
    repo, me = whoami()
    if not repo:
        return 1
    paths, now = [claim_path(repo, p) for p in args.paths], time.time()
    res = run(repo, me, "claim " + " ".join(paths),
              lambda s: ask(s, me, paths, args.minutes, args.task or me_in(s, me).task, now,
                            lambda c: present(repo, c.after, c.path, c.has), args.fresh))
    if res is None:
        return 1
    report(res[0], me, paths, now)
    return 0


def cmd_release(args):
    repo, me = whoami()
    if not repo:
        return 1
    paths, now = [claim_path(repo, p) for p in args.paths], time.time()

    def change(s):
        if args.from_:
            other = s.agents.get(args.from_)
            if not other:
                raise Refuse(f"no agent called {args.from_}")
            other.claims, other.waiting = [], []
            return
        a = me_in(s, me)
        let_go = [c.path for c in a.claims if not paths or c.path in paths]
        record_landed(a, letting_go(repo, let_go), now)
        if not paths:
            a.claims, a.waiting = [], []
            return
        a.claims = [c for c in a.claims if c.path not in paths]
        for r in a.waiting:
            r.paths = [p for p in r.paths if p not in paths]
        a.waiting = [r for r in a.waiting if r.paths]
    res = run(repo, me, f"release {args.from_ or ' '.join(paths) or 'everything'}", change)
    if res is None:
        return 1
    if args.from_:
        print(f"Freed {args.from_}'s claims. Work {args.from_} hadn't committed and pushed may be lost: nothing "
              "was recorded for whoever takes over.")
    print("released" + "".join(f"; {p} handed to {n}" for n, r in res[1] for p in r.paths))
    return 0


def cmd_yield(args):
    repo, me = whoami()
    if not repo:
        return 1
    paths, now = [claim_path(repo, p) for p in args.paths], time.time()

    def change(s):
        a = me_in(s, me)
        give = [c for c in a.claims if not paths or c.path in paths]
        if not give:
            raise Refuse("you don't hold " + (", ".join(paths) or "anything"))
        record_landed(a, letting_go(repo, [c.path for c in give]), now)
        left = max(5, max(round((until_epoch(c.until) - now) / 60) for c in give))
        a.claims = [c for c in a.claims if c not in give]
        a.waiting.append(Request(front_seq(s), [c.path for c in give], left, give[0].task or a.task))
    res = run(repo, me, "yield " + (" ".join(paths) or "everything"), change)
    if res is None:
        return 1
    print("Yielded. You're at the front of the line and get it back automatically. Take other work meanwhile.")
    return 0


def cmd_take(args):
    repo, me = whoami()
    if not repo:
        return 1
    now, picked = time.time(), []
    paths = [claim_path(repo, p) for p in args.claim]

    def change(s):
        a = me_in(s, me)
        if args.id:
            t = s.tasks.get(args.id)
            if not t:
                raise Refuse(f"no task {args.id}")
        else:
            ready = ready_tasks(s, now)
            if not ready:
                raise Refuse("no task is ready: ask the user what to do next")
            t = ready[0]
        owner = [n for n in s.agents if n != me and working_on(s, n, now) == t.id]
        if owner:
            raise Refuse(f"{owner[0]} has it: pick another task")
        for x in s.agents.values():
            if x.task == t.id:
                x.task = ""  # its agent is gone: the task moves to me
        if t.status == "done":
            raise Refuse(f"{t.id} is already done")
        a.task, a.status = t.id, "working"
        picked[:] = [t]
        if paths:
            ask(s, me, paths, args.minutes, t.id, now)
    res = run(repo, me, f"take {args.id or 'next'}", change)
    if res is None:
        return 1
    t = picked[0]
    print(f'Your task: {t.id} "{t.title}" ({t.priority})' + (f"\n{t.body}" if t.body else ""))
    if paths:
        report(res[0], me, paths, now)
    return 0


def cmd_done(args):
    repo, me = whoami()
    if not repo:
        return 1

    def change(s):
        a = me_in(s, me)
        t = a.task  # none: finish the claims made outside any task (most people never use the queue)
        if not t and not any(not c.task for c in a.claims):
            raise Refuse("nothing to finish: you have no task and hold nothing")
        if t in s.tasks:
            s.tasks[t].status = "done"
        now = time.time()
        mine = [c for c in a.claims if c.task in (t, "")]
        record_landed(a, letting_go(repo, [c.path for c in mine]), now)
        timed = [c for c in mine if c.est and c.since]
        took = ""
        if timed:
            est, actual = timed[0].est, round((now - min(c.since for c in timed)) / 60)
            a.timings = (a.timings + [f"{est} {actual}"])[-5:]
            took = f" {est}m→{actual}m"
        a.done = (a.done + [(f"{t or 'work'} ({args.commit})" if args.commit else t or "work") + took])[-MAX_DONE:]
        a.uses = []
        a.claims = [c for c in a.claims if c.task not in (t, "")]
        a.waiting = [r for r in a.waiting if r.task not in (t, "")]
        a.task = ""
        a.status = "working" if a.claims or a.waiting else "idle"
    res = run(repo, me, "done", change)
    if res is None:
        return 1
    print("done" + "".join(f"; {p} handed to {n}" for n, r in res[1] for p in r.paths))
    return 0


def cmd_uses(args):
    repo, me = whoami()
    if not repo:
        return 1
    paths, now = [claim_path(repo, p) for p in args.paths], int(time.time())
    if not paths and not args.clear:
        print(f"usage: {CMD} uses <path>...  (or uses --clear)")
        return 1

    def change(s):
        a = me_in(s, me)
        if args.clear:
            a.uses = []
        else:
            a.uses = [u for u in a.uses if u.path not in paths] + [Use(p, now) for p in paths]
    if run(repo, me, "uses " + (" ".join(paths) or "--clear"), change) is None:
        return 1
    print("You'll be told when someone finishes work on " + (", ".join(paths) if paths else "nothing now") + ".")
    return 0


def cmd_task(args):
    repo, me = whoami()
    if not repo:
        return 1
    made = []

    def change(s):
        me_in(s, me)
        if args.task_cmd == "add":
            n = 1 + max([int(i.rsplit("-", 1)[1]) for i in s.tasks if re.fullmatch(rf"{me}-\d+", i)] or [0])
            t = Task(f"{me}-{n}", args.title, priority=args.priority, blocked_by=args.blocked_by, body=args.body)
            s.tasks[t.id] = t
            made[:] = [t.id]
        else:
            if args.id not in s.tasks:
                raise Refuse(f"no task {args.id}")
            s.tasks[args.id].priority = args.priority
    label = f"task add {args.title}" if args.task_cmd == "add" else f"task priority {args.id} {args.priority}"
    if run(repo, me, label, change) is None:
        return 1
    print(f"added {made[0]}" if made else "updated")
    return 0


def cmd_set(args):
    repo, me = whoami()
    if not repo:
        return 1

    def change(s):
        a = me_in(s, me)
        a.status = args.status
        if args.note is not None:
            a.note = args.note
        if args.status == "idle":
            record_landed(a, letting_go(repo, [c.path for c in a.claims]), time.time())
            a.claims, a.waiting, a.task, a.uses = [], [], "", []
    return 0 if run(repo, me, f"set {args.status}", change) else 1


def cmd_msg(args):
    repo, me = whoami()
    if not repo:
        return 1
    if args.clear is None and not args.text:
        print("usage: coord.py msg \"<text>\" | msg --clear [<n>]")
        return 1

    def change(s):
        a = me_in(s, me)
        if args.clear is not None:
            a.messages = [] if args.clear == 0 else [m for i, m in enumerate(a.messages, 1) if i != args.clear]
        else:
            a.messages = (a.messages + [" ".join(args.text)[:MAX_MSG]])[-MAX_MESSAGES:]
    return 0 if run(repo, me, "msg", change) else 1


def auto_name(repo):
    """<tool>-<worktree folder>, made unique: for agents that can't ask a user (cloud and headless runs)."""
    tool = os.environ.get("COORD_TOOL") or "agent"
    base = re.sub(r"[^a-z0-9-]+", "-", f"{tool}-{os.path.basename(repo.root)}".lower()).strip("-")[:28] or "agent"
    agents, here = repo.load().agents, where_here(repo)
    for n in [base] + [f"{base}-{i}" for i in range(2, 100)]:
        if n not in agents or agents[n].where == here:
            return n
    return f"{base}-{os.getpid() % 1000}"


def cmd_init(args):
    repo = Repo(os.getcwd())
    if not repo.root:
        print("not inside a git repo")
        return 1
    repo.fetch()
    if args.auto and not args.name:
        args.name = auto_name(repo)
    if not NAME_RE.match(args.name or ""):
        print(f"usage: {CMD} init <name>  (lowercase letters, digits and dashes), or init --auto")
        return 1
    me, here = args.name, where_here(repo)
    other = repo.load().agents.get(me)
    if (other and other.where and other.where != here and other.status != "idle"
            and not stale(repo.load(), me, time.time()) and not args.takeover):
        print(f"{me} is already working at {other.where}. Pick another name, or if that session is gone "
              f"and the user agrees: init {me} --takeover")
        return 1
    repo.set_name(me)
    write_guard(repo)

    def change(s):
        s.agents.setdefault(me, Agent(me)).where = here
    if run(repo, me, "join", change) is None:
        return 1
    repo.git("config", "alias.coord", "!" + CMD)  # git coord <command> works in this clone, from any folder
    if args.project:
        add_project_plugin(repo)
    print(f"You are {me} in this worktree ({here}). Run git-coord here as: git coord <command>")
    return 0


def add_project_plugin(repo):
    """Offer the git-coord plugin to everyone who opens this repo in Claude Code (teammates, cloud sessions)."""
    path = os.path.join(repo.root, ".claude", "settings.json")
    old = read_text(path)
    try:
        conf = read_json(path)
    except ValueError as e:
        print(f"Not changing {path}: {e}")
        return
    conf.setdefault("extraKnownMarketplaces", {})["git-coord"] = {
        "source": {"source": "github", "repo": "banitsriram/git-coord"}}
    conf.setdefault("enabledPlugins", {})["git-coord@git-coord"] = True
    if write_json(path, conf, old):
        print(f"Added the git-coord plugin to {os.path.relpath(path, repo.root)}: commit it, and Claude Code offers "
              "it to everyone who opens this repo.")


AGENTS_START, AGENTS_END = "<!-- git-coord:start -->", "<!-- git-coord:end -->"
AGENTS_BLOCK = f"""{AGENTS_START}
## Working alongside other agents (git-coord)
Several AI agents work in this repo at once; git-coord keeps them from editing the same thing.
- Claim what your task needs before editing, with the time your edits take: `git coord claim <path>... --for 5m`.
  Tools with git-coord's hooks also claim on the first edit: just the function when the edit is inside one.
  Claim only what you'll change (`src/app.ts#login` is one function), so others can work beside you.
- If something is held, you join a fair line and get it automatically: do other work meanwhile, never edit around it.
  Nothing else to do? `git coord wait` returns as soon as it's yours; run it again rather than stopping.
- Commit with your agent name as the prefix (`alpha: fix login`), push, then `git coord done <commit>`.
- Not sure what to do next: `git coord next`. Everyone's work: `git coord status`.
- No `git coord` in this clone? It isn't set up here yet: ask the user to run git-coord's `init <name>`.
- The commit guard blocks commits outside your claims. Skip it (`--no-verify`) only if the user says so.
{AGENTS_END}"""


def cmd_agents_md(_args):
    """Put git-coord's rules in AGENTS.md (read by Codex, Cursor, Copilot, Gemini, Aider and others)."""
    repo, me = whoami()
    if not repo:
        return 1
    path = os.path.join(repo.root, "AGENTS.md")
    text = read_text(path) or ""
    if AGENTS_START in text and AGENTS_END in text:
        a, b = text.index(AGENTS_START), text.index(AGENTS_END) + len(AGENTS_END)
        new = text[:a] + AGENTS_BLOCK + text[b:]
    else:
        new = text + ("\n" if text and not text.endswith("\n") else "") + ("\n" if text else "") + AGENTS_BLOCK + "\n"
    if new != text:
        write_lf(path, new, 0o644)
        print("Updated AGENTS.md: commit it so every agent reads it.")
    aider = os.path.join(repo.root, ".aider.conf.yml")
    conf = read_text(aider)
    if conf is not None and "AGENTS.md" not in conf:
        write_lf(aider, conf + ("" if conf.endswith("\n") else "\n") + "read: AGENTS.md\n", 0o644)
        print("Pointed Aider at AGENTS.md in .aider.conf.yml.")
    return 0


PROTOCOL = (f"This repo uses git-coord, so agents never edit the same thing at once. Edit as usual: editing a file "
            f"nobody holds claims it for you. A file someone else holds is refused with who has it and for how long, "
            f"and you're put in line: it becomes yours automatically, so do other work meanwhile. When you can, claim "
            f"everything a task needs up front with the time your edits take: {CMD} claim <path>... --for 5m. Commit with "
            f"your agent name as the prefix, push, then: {CMD} done <commit>. Not sure what to do next: {CMD} next")


def need_merge(repo, claims, rel):
    for c in claims:
        if c.after and not present(repo, c.after, c.path, c.has):
            return (f"{rel}: the last finished work on it ({c.after[:7]} on {c.on}) isn't in your branch yet. Bring it "
                    f"in first: git fetch && git merge {c.on} (or rebase onto it), or wait until it lands on your "
                    f"base branch and pull. Only if the user says so: {CMD} claim {c.path} --fresh")
    return None


def held_by(s, n, c, rel):
    what, imp = describe(s, c.task or s.agents[n].task)
    part = f"{split_claim(c.path)[1]} in {rel}" if split_claim(c.path)[1] else rel
    return (f"{part} is held by {n} for {what} ({imp}, {time_left(s, n, c, time.time())}). "
            f"Don't edit it. To get it next: {CMD} claim {c.path} --for <time> (you join the line, get a "
            f"heads-up, and it becomes yours when {n} releases it). Meanwhile do other work.")


def same_file(claim, rel, icase):
    path = split_claim(claim)[0]
    return fold(path) == fold(rel) if icase else path == rel


def check(repo, s, me, rel, lines=None, text=None):
    """Why me may not edit rel, or None if it may. lines: the lines of text (rel's content) a change touches,
    when known; without them, whole-file rules apply."""
    a = s.agents.get(me)
    mine = [c for c in a.claims if covers(c.path, rel, repo.icase)] if a else []
    my_parts = [c for c in a.claims if "#" in c.path and same_file(c.path, rel, repo.icase)] if a else []
    msg = need_merge(repo, mine + my_parts, rel)
    if msg:
        return msg
    if mine:
        return None
    others = [(n, c) for n, x in sorted(s.agents.items()) if n != me for c in x.claims if overlaps(c.path, rel)]
    whole = [(n, c) for n, c in others if "#" not in c.path]
    if whole or (others and not my_parts):
        return held_by(s, *(whole or others)[0], rel)
    if my_parts:
        if not others:
            return None
        if (lines is None or text is None) and not others:
            return None
        if lines is None or text is None:
            names = ", ".join(f"{split_claim(c.path)[1]} ({n})" for n, c in others)
            return (f"{rel}: others hold parts of this file ({names}), and this change can't be placed in yours. "
                    f"Edit one function at a time with a unique old_string, or claim the whole file: "
                    f"{CMD} claim {rel}")
        syms, base = symbols(text, rel), None
        held = {split_claim(c.path)[1] for c in my_parts}
        for ln in lines:
            inside = chain(syms, ln)
            for n, c in others:
                if split_claim(c.path)[1] in inside:
                    return held_by(s, n, c, rel)
            if inside and not held & set(inside):  # holding one function doesn't grant the others...
                if base is None:
                    base = symbols(repo.git("show", f"HEAD:{rel}") or "", rel)
                if inside[-1] not in base:
                    continue  # ...but a function that's new in this change is mine to add
                return (f"{rel}#{inside[-1]} isn't claimed. Claim it first: {CMD} claim {rel}#{inside[-1]} "
                        "--for <estimate>, then retry.")
        return None
    return f"{rel} isn't claimed. Claim it first: {CMD} claim {rel} --for <estimate>, then retry."


def missing_symbols(repo, s):
    """Symbol claims whose function or class isn't in this worktree's copy of the file: they guard nothing."""
    out, cache = set(), {}
    for a in s.agents.values():
        for c in a.claims:
            path, sym = split_claim(c.path)
            if not sym:
                continue
            if path not in cache:
                try:
                    with open(os.path.join(repo.root, path), encoding="utf-8", errors="replace") as f:
                        cache[path] = symbols(f.read(), path)
                except OSError:
                    cache[path] = {}
            if sym not in cache[path]:
                out.add(c.path)
    return out


def staged_lines(repo, rel):
    """Lines of the staged version of rel that this commit changes."""
    out = []
    diff = repo.git("diff", "--cached", "-U0", "--", rel) or ""
    for m in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", diff, re.M):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        out += range(start, start + max(count, 1))
    return out


def work_log(repo, me):
    log = repo.git("log", "-n", "40", "--format=%h %s (%cr)", "--exclude=refs/remotes/*/coord",
                   "--exclude=refs/heads/coord", repo.work_refs) or ""
    return [x for x in log.splitlines() if not x.split(" ", 1)[-1].startswith(("coord(", f"{me}:"))][:8]


def cmd_status(args):
    watch = getattr(args, "watch", None)
    try:
        while True:
            if watch is not None:
                print("\x1b[H\x1b[2J", end="")  # clear the screen (ANSI: any modern terminal, Windows 10+ too)
            code = show_status()
            if watch is None or watch <= 0 or os.environ.get("COORD_WATCH_ONCE"):
                return code
            print(f"\n(refreshing every {watch}s; Ctrl-C to stop)", flush=True)
            time.sleep(watch)
    except KeyboardInterrupt:
        return 0


def show_status():
    repo = Repo(os.getcwd())
    if repo.root and repo.remote:
        repo.fetch()
    if not repo.active():
        print("This repo uses git-coord v2 (.coord/ on this branch): run coord.py migrate" if repo.legacy() else
              f"Not a git-coord repo here (no coord branch yet). Start with: {CMD} init <name>")
        return 1
    s = repo.load()
    print(status_text(repo, s, time.time(), work_log(repo, repo.name), missing_symbols(repo, s)), flush=True)
    if repo.name:
        unseen(repo.gitpath("coord-seen"), notices(s, repo.name, time.time()))  # shown above: don't repeat
    return 0


def cmd_next(_args):
    """One line: the single most useful thing for this agent to do now. For agents that need it spelled out."""
    repo = Repo(os.getcwd())
    if not repo.root:
        print("Not inside a git repo: cd into the project first.")
        return 0
    if not repo.name:
        print(f"Ask the user for a short agent name for this worktree, then run: {CMD} init <name>")
        return 0
    repo.fetch()
    s, now, me = repo.load(), time.time(), repo.name
    a = s.agents.get(me)
    if not a:
        print(f"Join first: {CMD} init {me}")
        return 0
    urgent = [text for _, text in notices(s, me, now) if text.startswith(("yield requested", "deadlock"))]
    if urgent:
        print(urgent[0])
        return 0
    for c in a.claims:
        msg = need_merge(repo, [c], split_claim(c.path)[0])
        if msg:
            print(msg)
            return 0
    ready = [t for t in ready_tasks(s, now) if t.id != a.task]
    if a.waiting:
        paths = ", ".join(p for r in a.waiting for p in r.paths)
        print(f"You're in line for {paths}; it becomes yours automatically. Meanwhile: "
              + (f"{CMD} take {ready[0].id}" if ready else f"nothing else is ready, so wait for it: {CMD} wait"))
    elif not a.task:
        print(f"Take the most important ready task: {CMD} take" if ready else
              f"Nothing is ready yet (other agents have the open tasks): {CMD} wait" if open_tasks(s) else
              "No task is ready: ask the user what to do next, or add one with "
              f"{CMD} task add \"<title>\".")
    elif not a.claims:
        print(f"Claim everything {a.task} needs, with the time your edits take: {CMD} claim <path>... --for 5m")
    else:
        print(f"Carry on with {a.task}, editing only what you hold; when it's finished, commit, push and run "
              f"{CMD} done <commit>")
    return 0


def v2_fields(text):
    """v2's `key: value  # comment` scalars and `key:` + `- item` lists."""
    scalars, lists, key = {}, {}, None
    for line in text.splitlines()[1:]:
        s = line.strip()
        if s.startswith("- ") and key:
            lists[key].append(s[2:].strip())
        elif re.match(r"^[A-Za-z_]+:", s):
            k, v = s.split(":", 1)
            k, v = k.strip().lower(), v.split(" #")[0].strip()
            if v:
                scalars[k], key = v, None
            else:
                lists[k], key = [], k
        elif s:
            key = None
    return scalars, lists


def cmd_migrate(_args):
    repo = Repo(os.getcwd())
    if not repo.root:
        print("not inside a git repo")
        return 1
    if repo.remote:
        repo.fetch()
    if repo.active():
        print("already migrated: this repo has a coord branch")
        return 0
    src = repo.git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") or "HEAD"
    files = [p for p in (repo.git("ls-tree", "-r", "--name-only", src, ".coord/") or "").splitlines()
             if p.endswith(".md")]
    if not files:
        print(f"no v2 .coord/ folder on {src}: nothing to migrate")
        return 1
    texts, now = repo._read(src, files), time.time()
    me = repo.name or "migrate"

    def change(s):
        until, seq = fmt_until(now + 30 * 60), 0
        for p, text in sorted(texts.items()):
            base = os.path.basename(p)[:-3]
            sc, ls = v2_fields(text)
            if p.startswith(".coord/tasks/"):
                body = [x for x in text.splitlines()[1:] if not re.match(r"^\s*(status|blocked_by|priority):", x)]
                s.tasks[base] = Task(base, text.splitlines()[0].lstrip("# ").split(":", 1)[-1].strip(),
                                     status=sc.get("status", "open"), priority=sc.get("priority", "normal"),
                                     blocked_by=[b for b in re.split(r"[,\s]+", sc.get("blocked_by", "")) if b],
                                     body="\n".join(body).strip())
                continue
            a = Agent(base, status=sc.get("status", "idle"), task=sc.get("task", "").split(" ")[0],
                      messages=ls.get("messages", [])[-MAX_MESSAGES:], done=ls.get("done", [])[-MAX_DONE:])
            wait = []
            for c in (norm_claim(x) for x in ls.get("claims", [])):
                if any(overlaps(c, o.path) for other in s.agents.values() for o in other.claims):
                    wait.append(c)
                else:
                    a.claims.append(Claim(c, until, a.task))
            if wait:  # v2 let overlaps exist ("CONFLICT"); in v3 the later one waits its turn
                seq += 1
                a.waiting.append(Request(seq, wait, 30, a.task))
            s.agents[base] = a
    if run(repo, me, "migrate from v2", change) is None:
        return 1
    if repo.name:
        repo.set_name(repo.name)
    branch = src.split("/", 1)[-1]
    print(f"Migrated {sum(1 for p in files if not p.startswith('.coord/tasks/'))} agents and "
          f"{sum(1 for p in files if p.startswith('.coord/tasks/'))} tasks to the coord branch.\n"
          f"Every agent needs git-coord v3 now: update it on each device, then run coord.py init <name> in each "
          f"clone.\nThen remove the old files from {branch}:\n"
          f"  git rm -r .coord && git commit -m \"Move git-coord state to the coord branch\" && git push")
    return 0


def settings_path():
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"),
                        "settings.json")


def cmd_doctor(_args):
    """Check this machine and clone; one line per check, and exactly what to do about each problem."""
    results = []

    def say(ok, text):
        results.append(ok)
        print(("ok: " if ok else "FIX: ") + text)

    say(sys.version_info >= (3, 9), f"Python {sys.version.split()[0]}" + ("" if sys.version_info >= (3, 9) else
        " is too old: install Python 3.9 or newer, then run coord.py install again"))
    v = re.search(r"(\d+)\.(\d+)", git_at(os.getcwd(), "--version") or "")
    gv = (int(v.group(1)), int(v.group(2))) if v else (0, 0)
    say(gv >= (2, 25), f"git {'.'.join(map(str, gv))}" + ("" if gv >= (2, 25) else " is too old: install git 2.25+"))
    repo = Repo(os.getcwd())
    if not repo.root:
        say(False, "not inside a git repo: run this in a clone of the shared project")
        return 1
    if repo.local:
        fetched = repo.active()
        say(fetched, "coord branch in this clone (local mode: worktrees of this clone coordinate, no network)"
            if fetched else f"no coord branch here yet: {CMD} init <name>")
    else:
        fetched = repo.fetch()
        reached = fetched or run_killable([*GIT, "ls-remote", "--exit-code", repo.remote, "HEAD"], repo.root, 20)[0] == 0
        say(fetched, f"coord branch on {repo.remote}" if fetched else
            f"git-coord isn't set up in this repo yet: {CMD} init <name> starts it" if reached else
            f"{repo.remote} can't be reached: check your network and login")
    if fetched and not repo.local:
        code, err = run_killable([*GIT, "push", "--dry-run", "-q", repo.remote, f"{repo.ref}:refs/heads/coord"],
                                 repo.root, 20)
        hint = (" The remote doesn't let you create or push that branch: keep coordination elsewhere with "
                "git config coord.remote <another remote you can push to>, or git config coord.remote local "
                "(one machine only)." if re.search(r"protect|denied|forbidden|permission|403", err or "", re.I)
                else " Check your write access.")
        say(code == 0, "you can push to it" if code == 0 else
            f"pushing to the coord branch fails ({(err or 'timed out').strip()}).{hint}")
    say(bool(repo.name), f"agent name {repo.name}" if repo.name else
        "this worktree has no agent name: coord.py init <name>")
    target = hook_target(repo)
    good = SELF_SH in (read_text(repo.gitpath("coord-guard")) or "") and HOOK_MARK in (read_text(target) or "")
    say(good, f"commit guard installed ({os.path.relpath(target, repo.root)})" if good else
        f"the commit guard is missing or points at another copy of git-coord: {CMD} init {repo.name or '<name>'}")
    try:
        with open(settings_path(), encoding="utf-8") as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = {}
    cmds = [h.get("command", "") for e in sum((v for v in settings.get("hooks", {}).values()
                                               if isinstance(v, list)), []) for h in e.get("hooks", [])]
    modes = {mode_of(c) for c in cmds if OURS.search(c)}
    plugin = any(k.startswith("git-coord@") and v for k, v in settings.get("enabledPlugins", {}).items())
    if plugin and modes:
        say(False, f"hooks run twice: the git-coord plugin is on and {settings_path()} has them too. "
                   "Run coord.py uninstall, then restart Claude Code")
    else:
        hooked = plugin or modes >= {m for _, m in HOOKS.values()}
        say(hooked, "Claude hooks installed" if hooked else
            f"Claude hooks missing from {settings_path()}: coord.py install, then restart Claude Code")
    newest = int(repo.git("log", "-1", "--format=%ct", repo.ref) or 0) if fetched else 0
    skew = newest - time.time()
    say(skew < 300, "clock" if skew < 300 else
        f"this machine's clock is about {round(skew / 60)} min behind the latest coord commit: turn on automatic time")
    return 0 if all(results) else 1


def edit_verdict(path, edits):
    """Why this agent may not edit path (absolute), or None. edits: the exact replacements, when known."""
    path = os.path.realpath(path)
    d = os.path.dirname(path)
    while not os.path.isdir(d):
        if os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)
    repo = Repo(d)
    if not repo.active():
        return None
    if not repo.name:
        return (f"this repo uses git-coord but this worktree has no agent name. Ask the user for one, then run: "
                f"{CMD} init <name>")
    rel = os.path.relpath(path, repo.root).replace(os.sep, "/")  # claims and git use "/"; Windows gives "\"
    if rel.startswith("../") or repo.ok("check-ignore", "-q", rel):
        return None
    s = repo.load()  # never fetch here: claims granted to me can't be taken away, so my copy is enough
    repo.bg_fetch()
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as f:
            text = f.read()
    except OSError:
        text = None
    lines = None
    if edits and text is not None:
        spans = [changed_lines(text, e["old_string"]) for e in edits]
        lines = None if None in spans else [n for r in spans for n in r]
    msg = check(repo, s, repo.name, rel, lines, text)
    return claim_on_edit(repo, s, repo.name, rel, lines, text, msg) if msg else None


def edit_targets(rel, lines, text):
    """What an edit needs: the innermost function each changed line is in, or the whole file when a line is outside
    every function or the lines aren't known (a whole-file write)."""
    if not lines or text is None:
        return [rel]
    syms, names = symbols(text, rel), []
    for ln in lines:
        inside = chain(syms, ln)
        if not inside:
            return [rel]
        names.append(inside[-1])
    return [f"{rel}#{n}" for n in dict.fromkeys(names)]


def claim_on_edit(repo, s, me, rel, lines, text, msg):
    """An edit of something I don't hold: claim it if it's free, or join the line for it. Hooks run outside
    agents' sandboxes, so this works for agents that can't or won't run git-coord's commands themselves."""
    a = s.agents.get(me)
    if not a or any(covers(c.path, rel, repo.icase) for c in a.claims):
        return msg  # not joined, or mine but missing others' finished work: nothing to claim
    if "isn't in your branch yet" in msg:
        return msg  # mine, but others' finished work must be merged first
    targets = edit_targets(rel, lines, text)
    if targets == [rel] and any("#" in c.path and same_file(c.path, rel, repo.icase)
                                for x in s.agents.values() for c in x.claims):
        return msg  # parts of this file are claimed and this change isn't inside one function: the agent decides
    if any(touches(r.paths, targets) for r in a.waiting):
        return (msg.split(" To get it next:")[0] + " You're already in line: it becomes yours automatically. "
                f"Meanwhile do other work, or wait for it: {CMD} wait")
    now = time.time()
    try:
        state, _ = repo.transact(me, f"claim {' '.join(targets)} (on first edit)",
                                 lambda st: ask(st, me, targets, 10, me_in(st, me).task, now,
                                                lambda c: present(repo, c.after, c.path, c.has)),
                                 now, tries=2, timeout=8, budget=0)  # a hook: never stall the tool
    except (Busy, PushError, TooNew, Refuse, OSError) as e:
        return f"{msg} (git-coord couldn't claim it for you: {e})"
    after = check(repo, state, me, rel, lines, text)
    if after is None:
        return None  # mine now, for 10 min (it isn't taken away when that ends): the next notice says so
    req = next((r for r in state.agents[me].waiting if set(targets) & set(r.paths)), None)
    return f"{rel} isn't yours yet, so don't edit it.\n" + heads_up(state, me, req, now) if req else after


def pre_commit():
    repo = Repo(os.getcwd())
    if not repo.active() or not repo.name:
        return 0
    s = repo.load()
    staged = [p for p in (repo.git("diff", "--cached", "--name-only", "--no-renames", "-z") or "").split("\0") if p]
    found = [(p, check(repo, s, repo.name, p, staged_lines(repo, p), repo.git("show", f":{p}"))) for p in staged]
    blocked = [(p, m) for p, m in found if m]
    if blocked:
        names = " ".join(f'"{p}"' if " " in p else p for p, _ in blocked)
        print("git-coord: commit blocked:\n  " + "\n  ".join(m for _, m in blocked)
              + f"\nTo commit the rest now: git restore --staged {names} (your changes stay in the files), then "
              "commit again.\nSkip the guard (git commit --no-verify) only if the user says so.", file=sys.stderr)
        return 1
    return 0


def session_lines(cwd):
    repo = Repo(cwd)
    if repo.legacy():
        return [f"This repo uses git-coord v2 (.coord/ on this branch). Ask the user, then run: {CMD} migrate"]
    if not repo.active():
        return []
    cur = git_at(repo.root, "config", "--global", "alias.coord") or ""
    if "coord.py" in cur and SELF_SH not in cur:
        global_alias(quiet=True)  # it pointed at an older copy of git-coord
    if repo.name:  # a plugin update moved coord.py, or the guard predates 3.1: refresh it
        guard, hook = read_text(repo.gitpath("coord-guard")), read_text(hook_target(repo)) or ""
        if (guard is not None and SELF_SH not in guard) or old_guard(hook) or (guard is None and HOOK_MARK in hook):
            write_guard(repo)
    repo.fetch(timeout=10)
    s = repo.load()
    if repo.name:
        unseen(repo.gitpath("coord-seen"), notices(s, repo.name, time.time()))  # in the status below
    return [status_text(repo, s, time.time(), work_log(repo, repo.name), missing_symbols(repo, s)), PROTOCOL]


def dirty_files(repo):
    """Changed and untracked files in this worktree (ignored ones excluded), as repo-relative / paths."""
    r = subprocess.run([*GIT, "status", "--porcelain", "-z", "--untracked-files=all"], cwd=repo.root,
                       capture_output=True)
    out, items = [], r.stdout.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(items):
        x = items[i]
        if len(x) > 3:
            out.append(x[3:])
            if x[0] in "RC":
                i += 1  # a rename's second field is the old name
        i += 1
    return out


def shell_drift(repo, s, me):
    """[(key, text)] for files changed outside my claims, which a shell command must have done."""
    out = []
    for rel in dirty_files(repo):
        if check(repo, s, me, rel):
            try:
                mtime = int(os.path.getmtime(os.path.join(repo.root, rel)))
            except OSError:
                mtime = 0  # deleted
            out.append((f"s:{rel}:{mtime}", f"your last command changed {rel}, which you don't hold: claim it "
                        f"({CMD} claim {rel}), or undo it with git restore {rel} (git clean -f {rel} if it's new) "
                        "if that was a side effect."))
    return out


def open_tasks(s):
    return [t for t in s.tasks.values() if t.status != "done"]


def cmd_wait(args):
    """Wait, instead of stopping, until something changes for this agent: a file it's in line for is handed over, a
    task that wasn't ready becomes ready, or it's asked to yield. Then print the next step, like `next`. Tasks that
    were already ready don't end the wait: whoever runs it has judged they can't be done yet (they often need the
    same file). It gives up after --seconds, to fit a tool call's time limit: run it again to keep waiting."""
    repo = Repo(os.getcwd())
    if not (repo.root and repo.name):
        return cmd_next(args)
    me = repo.name

    def look():
        repo.fetch()
        s = repo.load()
        a = s.agents.get(me)
        if not a:
            return None
        urgent = any(text.startswith(("yield requested", "deadlock")) for _, text in notices(s, me, time.time()))
        ready = {t.id for t in ready_tasks(s, time.time()) if t.id != a.task}
        worth = bool(a.waiting) or (not a.task and not ready and bool(open_tasks(s)))
        return {p for r in a.waiting for p in r.paths}, ready, urgent, worth
    first = look()
    if not first or first[2] or not first[3]:
        return cmd_next(args)  # nothing to wait for: in no line, and a task is ready or there's nothing left
    waiting, ready, end = first[0], first[1], time.time() + args.seconds
    while time.time() < end:
        time.sleep(min(5, max(0, end - time.time())))
        now = look()
        if not now:
            break
        if now[0] < waiting or now[1] - ready or now[2]:
            if waiting - now[0]:
                print("Yours now: " + ", ".join(sorted(waiting - now[0])))
            return cmd_next(args)
    print(f"Still waiting for {', '.join(sorted(waiting)) or 'a ready task'} after {args.seconds}s. Keep waiting: "
          f"{CMD} wait")
    return 0


def cmd_session_end(args):
    """Release every claim whose work is committed and pushed (waiters get it), keep the rest, leave every line, give
    the task back if nothing is in progress, and pause."""
    repo = Repo(args.root)
    me = repo.name
    if not (repo.active() and me):
        return 0
    now = time.time()

    def change(s):
        a = s.agents.get(me)
        if not a or a.status == "idle":
            return
        for c in list(a.claims):
            try:
                record_landed(a, letting_go(repo, [c.path]), now)
            except Refuse:
                continue  # uncommitted or unpushed: keep it, so nobody starts from the old version
            a.claims.remove(c)
        a.waiting = []  # nothing gets handed to an agent that's gone
        if not a.claims:
            a.task = ""  # nothing in progress: the task goes back to the queue
        a.status, a.note = "paused", "session ended " + time.strftime("%H:%MZ", time.gmtime(now))
    return 0 if run(repo, me, "session ended", change) else 1


def mark_quiet(cwd):
    """Nothing to tell after this tool call: note the coord branch it was checked against, so the launcher can
    skip Python on the next calls until the branch moves or a minute passes (hooks/run-hook.cmd)."""
    repo = Repo(cwd)
    if not repo.active():
        return
    sha = git_at(repo.root, "for-each-ref", "--count=1", "--format=%(objectname)", "refs/remotes/*/coord",
                 "refs/heads/coord")
    if sha:
        try:
            with open(repo.gitpath("coord-quiet"), "w", encoding="utf-8") as f:
                f.write(f"{sha.strip()} {int(time.time())}\n")
        except OSError:
            pass


PUSHED = re.compile(r"\bgit\b[^;&|\n]*\bpush\b")


def hand_over_after_push(cwd):
    """Just pushed: hand each file someone is waiting for to them, if my work on it since claiming is committed and
    pushed (they must merge it before editing). Nobody waiting, no work yet, or uncommitted changes: I keep it."""
    repo = Repo(cwd)
    if not repo.active() or not repo.name:
        return []
    me, s, now = repo.name, repo.load(), time.time()
    a = s.agents.get(me)
    if not a:
        return []
    ready = []
    for c in a.claims:
        waited = any(touches(r.paths, [c.path]) for n, x in s.agents.items() if n != me for r in x.waiting)
        if not waited or not c.since:  # a claim from before 3.1 has no start time: leave it to done/release
            continue
        try:
            sha = (letting_go(repo, [c.path]).get(c.path) or ("",))[0]
        except Refuse:
            continue  # uncommitted or unpushed
        if sha and int(repo.git("log", "-1", "--format=%ct", sha) or 0) >= c.since:
            ready.append(c.path)
    if not ready:
        return []

    def change(st):
        x = st.agents.get(me)
        if x:
            record_landed(x, letting_go(repo, ready), now)
            x.claims = [c for c in x.claims if c.path not in ready]
    try:
        state, _ = repo.transact(me, f"release {' '.join(ready)} (pushed, and waited for)", change, now,
                                 tries=2, timeout=8, budget=0)  # a hook: never stall the tool
    except (Busy, PushError, TooNew, Refuse, OSError):
        return []
    got = {p: next((n for n, x in state.agents.items() for c in x.claims if c.path == p), "") for p in ready}
    return [f"{p} is now {got[p]}'s: they were waiting and your work on it is pushed. Claim it again if you "
            f"need more." if got[p] else f"released {p}: your work on it is pushed and others were waiting."
            for p in ready]


def notice_lines(cwd, shell):
    repo = Repo(cwd)
    if not repo.active() or not repo.name:
        return []
    s = repo.load()
    repo.bg_fetch()
    new = unseen(repo.gitpath("coord-seen"), notices(s, repo.name, time.time()))
    if shell:  # its own seen-list: other tool calls don't recompute it
        new += unseen(repo.gitpath("coord-seen-drift"), shell_drift(repo, s, repo.name))
    return new


LEGACY = {"edit-hook": "pre", "shell-hook": "pre", "tool-hook": "post", "prompt-hook": "prompt",
          "session-hook": "session", "session-end-hook": "end"}  # the Claude hook modes before 3.1, still what its settings call


def plugin_caller(payload):
    """Which tool ran the plugin's Claude-format hooks (hooks/hooks.json): Copilot and Codex install this repo as a
    plugin and Gemini CLI as an extension, and each wants its answer in its own shape. The payload is Claude's."""
    env = os.environ
    if env.get("COPILOT_HOOK_DIR") or env.get("COPILOT_PROJECT_DIR"):
        return "copilot"
    if env.get("GEMINI_SESSION_ID") or env.get("GEMINI_PROJECT_DIR"):
        return "gemini"
    if isinstance(payload, dict) and ("workspace_roots" in payload or "cursor_version" in payload):
        return "cursor"
    return "claude"  # Claude Code, and Codex, which takes Claude's answers


def run_hook(tool, event, payload, reply=None):
    """One hook call from any tool: check edits before they happen, tell the agent what it should know.
    `reply`: the tool to answer as, when it differs from the payload's shape (the plugin's hooks in another tool)."""
    if tool == "claude" and event == "pre" and isinstance(payload, dict) and "tool_name" not in payload:
        payload = dict(payload, tool_name="Edit")  # its matcher only sends edit tools here
    ev = parse(tool, event, payload)
    if ev is None or tool not in TOOLS:
        return 0
    verdict, context = None, []
    if event == "pre" and ev.kind == "edit":
        for p in ev.paths:
            verdict = edit_verdict(p, ev.edits if len(ev.paths) == 1 else [])
            if verdict:
                break
    elif event == "pre" and ev.kind == "shell":  # sed -i, >, tee, rm...: checked like an edit, before it runs
        for p in shell_targets(ev.command, ev.cwd):
            verdict = None if os.path.isdir(p) else edit_verdict(p, [])
            if verdict:
                break
    elif event in ("post", "prompt"):
        context = notice_lines(ev.cwd, ev.kind == "shell")
        if event == "post" and ev.kind == "shell" and PUSHED.search(ev.command or ""):
            context = hand_over_after_push(ev.cwd) + context
        if not context and ev.kind != "shell":
            mark_quiet(ev.cwd)
    elif event == "session":
        refresh_installs()
        context = session_lines(ev.cwd)
    elif event == "end" and not ev.subagent:  # a subagent finishing isn't the session ending
        repo = Repo(ev.cwd)
        if repo.active() and repo.name:
            repo.detached("session-end")  # this hook must return at once
    code, out, err = respond(reply or tool, event, verdict, context)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err + "\n")
    return code


def uninstall():
    """Remove git-coord's hooks from this device's settings.json (after switching to the plugin), keeping the rest."""
    path = settings_path()
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
        settings = json.loads(text)
        for event, entries in settings.get("hooks", {}).items():
            for e in entries:
                e["hooks"] = [h for h in e.get("hooks", []) if not OURS.search(h.get("command", ""))]
            entries[:] = [e for e in entries if e.get("hooks")]
        settings["hooks"] = {k: v for k, v in settings.get("hooks", {}).items() if v}
    except OSError:
        print(f"No {path}: nothing to remove")
        return 0
    except (ValueError, AttributeError, TypeError) as e:
        print(f"Not changing {path}: it isn't valid settings JSON ({e}).")
        return 1
    with open(path + ".bak-git-coord", "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    os.replace(path + ".tmp", path)
    print(f"Removed git-coord's hooks from {path}. Restart Claude Code.")
    return 0


def uninstall_here():
    """Also take the commit guard out of the repo this runs in, if any."""
    repo = Repo(os.getcwd())
    if repo.root and HOOK_MARK in (read_text(hook_target(repo)) or "") + (read_text(repo.gitpath("coord-guard")) or ""):
        remove_guard(repo)
        print(f"Removed the commit guard from {repo.root}.")


def install():
    """Add the Claude hooks to this device's settings.json, keeping everything else in it."""
    path = settings_path()
    text = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
    try:
        settings = json.loads(text) if text and text.strip() else {}
        hooks = settings.setdefault("hooks", {})
        for event, (matcher, mode) in HOOKS.items():
            cmd, found, entries = f"{CMD} {mode}", False, hooks.setdefault(event, [])
            for e in entries:  # update an earlier install in place, whatever Python or path it used
                kept = []
                for h in e.get("hooks", []):
                    if OURS.search(h.get("command", "")) and mode_of(h["command"]) == mode:
                        if found:
                            continue
                        h["command"], found = cmd, True
                    kept.append(h)
                e["hooks"] = kept
            entries[:] = [e for e in entries if e.get("hooks")]
            if not found:
                entries.append({**({"matcher": matcher} if matcher else {}),
                                "hooks": [{"type": "command", "command": cmd}]})
    except (ValueError, AttributeError, TypeError) as e:
        print(f"Not changing {path}: it isn't valid settings JSON ({e}). Fix it and run install again.")
        return 1
    new = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    if new == text:
        print(f"Hooks already installed in {path}")
        return 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if text is not None:
        with open(path + ".bak-git-coord", "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(new)
    os.replace(path + ".tmp", path)
    print(f"Hooks installed in {path}\nRestart Claude Code on this device to load them.")
    return 0


# --- other AI tools: hooks written into each tool's own config -------------------------------------------------
TOOL_EVENTS = {  # that tool's event name: (matcher or None, our event)
    "codex": {"PreToolUse": ("apply_patch|Edit|Write", "pre"), "PostToolUse": (None, "post"),
              "SessionStart": (None, "session"), "UserPromptSubmit": (None, "prompt"), "SessionEnd": (None, "end")},
    "gemini": {"BeforeTool": ("write_file|replace", "pre"), "AfterTool": (None, "post"),
               "SessionStart": (None, "session"), "BeforeAgent": (None, "prompt"), "SessionEnd": (None, "end")},
    "cursor": {"preToolUse": ("Write|Delete", "pre"), "postToolUse": (None, "post"),
               "sessionStart": (None, "session"), "sessionEnd": (None, "end")},
    "copilot": {"preToolUse": (None, "pre"), "postToolUse": (None, "post"), "sessionStart": (None, "session"),
                "sessionEnd": (None, "end")},
    "kiro": {"PreToolUse": ("write", "pre"), "PostToolUse": (None, "post"), "SessionStart": (None, "session"),
             "UserPromptSubmit": (None, "prompt"), "SessionEnd": (None, "end")},
}
# Each tool's shell tool, checked before it runs (sed -i, >, rm...). A separate entry ("pre-shell") so the launcher
# can skip Python in repos without git-coord: unlike an edit, a shell command runs in the session's repo.
SHELL_PRE = {"codex": ("PreToolUse", "Bash|shell|exec_command|local_shell"), "gemini": ("BeforeTool", "run_shell_command"),
             "cursor": ("preToolUse", "Shell"), "kiro": ("PreToolUse", "execute_bash|shell")}
LAUNCHER = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(SELF))), "hooks", "run-hook.cmd")

PLUGIN_JS = {
    "opencode": """// git-coord for OpenCode (coord.py install --tool opencode): checks edits before they happen.
// ponytail: built from OpenCode's tool.execute.before plugin API without a live run; report problems.
import { spawnSync } from "node:child_process"
const COORD = %s
const run = (event, payload) => spawnSync(COORD[0], [COORD[1], "hook", "plain", event],
  { input: JSON.stringify(payload), encoding: "utf8" })
export const GitCoord = async ({ directory }) => ({
  "tool.execute.before": async (input, output) => {
    const r = run("pre", { cwd: directory, tool: input.tool, input: output.args })
    if (r.status === 2) throw new Error(r.stderr.trim())
  },
})
""",
    "amp": """// git-coord for Amp, written by coord.py install --tool amp. Checks edits before they happen and adds
// git-coord's notices to each prompt.
import { spawnSync } from "node:child_process"
const COORD = %s
const run = (event, payload) => spawnSync(COORD[0], [COORD[1], "hook", "plain", event],
  { input: JSON.stringify(payload), encoding: "utf8" })
export default function (amp) {
  amp.on("tool.call", async (event) => {
    const r = run("pre", { cwd: process.cwd(), tool: event.tool, input: event.input })
    if (r.status === 2) return { action: "reject-and-continue", message: r.stderr.trim() }
    return { action: "allow" }
  })
  amp.on("agent.start", async () => {
    const text = (run("prompt", { cwd: process.cwd() }).stdout || "").trim()
    return text ? { message: text } : {}
  })
}
""",
}


def home():
    return os.path.expanduser("~")


def tool_paths():
    """{tool: (marker folder that says it's installed here, the config file git-coord writes)}."""
    h = home()
    codex = os.environ.get("CODEX_HOME") or os.path.join(h, ".codex")
    copilot = os.environ.get("COPILOT_HOME") or os.path.join(h, ".copilot")
    cfg = os.path.join(h, ".config")
    return {"codex": (codex, os.path.join(codex, "hooks.json")),
            "gemini": (os.path.join(h, ".gemini"), os.path.join(h, ".gemini", "settings.json")),
            "cursor": (os.path.join(h, ".cursor"), os.path.join(h, ".cursor", "hooks.json")),
            "copilot": (copilot, os.path.join(copilot, "hooks", "git-coord.json")),
            "kiro": (os.path.join(h, ".kiro"), os.path.join(h, ".kiro", "hooks", "git-coord.json")),
            "opencode": (os.path.join(cfg, "opencode"), os.path.join(cfg, "opencode", "plugins", "git-coord.js")),
            "amp": (os.path.join(cfg, "amp"), os.path.join(cfg, "amp", "plugins", "git-coord.js"))}


def hook_command(tool, event):
    """The command a tool runs: through the launcher where there is one (it exits early in repos without
    git-coord), else Python directly."""
    if not WINDOWS and os.path.exists(LAUNCHER):
        return f'sh "{LAUNCHER.replace(os.sep, "/")}" hook {tool} {event}'
    return f"{CMD} hook {tool} {event}"


def ours(tool, command):
    return bool(re.search(rf"\bhook {tool} (pre|post|session|prompt|end)\b", command or ""))


def read_json(path):
    """The file's JSON, {} if it doesn't exist; raises ValueError if it isn't JSON we can safely change."""
    text = read_text(path)
    data = json.loads(text) if text and text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def write_json(path, data, old_text):
    new = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if new == old_text:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if old_text is not None:
        with open(path + ".bak-git-coord", "w", encoding="utf-8", newline="\n") as f:
            f.write(old_text)
    with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
        f.write(new)
    os.replace(path + ".tmp", path)
    return True


def tool_config(tool, data, add):
    """Remove git-coord's hooks for tool from its config data, then add them back if add. Keeps everything else."""
    events = TOOL_EVENTS[tool]
    if tool in ("copilot", "kiro"):  # files of our own
        if not add:
            return None
        if tool == "copilot":
            return {"version": 1, "hooks": {ev: [{"type": "command", "bash": hook_command(tool, ours_ev),
                                                  "powershell": "& " + hook_command(tool, ours_ev), "timeoutSec": 30}]
                                            for ev, (_, ours_ev) in events.items()}}
        pairs = [*events.items(), (SHELL_PRE[tool][0], (SHELL_PRE[tool][1], "pre-shell"))]
        return {"version": "v1", "hooks": [{"name": f"git-coord {ours_ev}", "trigger": ev,
                                            **({"matcher": m} if m else {}),
                                            "action": {"type": "command", "command": hook_command(tool, ours_ev)},
                                            "timeout": 30} for ev, (m, ours_ev) in pairs]}
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("its hooks entry isn't an object")
    for ev in list(hooks):
        entries = hooks[ev] if isinstance(hooks[ev], list) else []
        if tool == "cursor":
            entries = [e for e in entries if not ours(tool, e.get("command") if isinstance(e, dict) else "")]
        else:
            for e in entries:
                if isinstance(e, dict) and isinstance(e.get("hooks"), list):
                    e["hooks"] = [h for h in e["hooks"] if not (isinstance(h, dict) and ours(tool, h.get("command")))]
            entries = [e for e in entries if not (isinstance(e, dict) and e.get("hooks") == [])]
        if entries:
            hooks[ev] = entries
        else:
            del hooks[ev]
    if add:
        for ev, (m, our) in [*events.items(), *([(SHELL_PRE[tool][0], (SHELL_PRE[tool][1], "pre-shell"))]
                                               if tool in SHELL_PRE else [])]:
            cmd = hook_command(tool, our)
            if tool == "cursor":
                entry = {"command": cmd, "timeout": 30, **({"matcher": m} if m else {})}
            else:
                h = {"type": "command", "command": cmd, "timeout": 30000 if tool == "gemini" else 30}
                if tool == "gemini":
                    h["name"] = f"git-coord-{our}"
                entry = {**({"matcher": m} if m else {}), "hooks": [h]}
            hooks.setdefault(ev, []).append(entry)
    if tool == "cursor":
        data.setdefault("version", 1)
    if not hooks:
        del data["hooks"]
    return data


SKILL_DIRS = {"codex": (".agents", "skills"), "gemini": (".gemini", "skills"), "cursor": (".cursor", "skills"),
              "copilot": (".copilot", "skills")}  # where each tool looks for Agent Skills (SKILL.md)


def install_skill(tool, add):
    """Copy SKILL.md into the tool's skills folder, with this machine's command to run git-coord written in."""
    if tool not in SKILL_DIRS:
        return
    path = os.path.join(home(), *SKILL_DIRS[tool], "git-coord", "SKILL.md")
    if not add:
        try:
            os.remove(path)
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass
        return
    text = read_text(os.path.join(os.path.dirname(SELF), "SKILL.md")) or ""
    text = re.sub(r"`python3 <this skill's folder>/coord\.py <command>`", lambda _: f"`{CMD} <command>`", text)
    if read_text(path) != text:
        write_lf(path, text, 0o644)


def install_tool(tool, add=True):
    install_skill(tool, add)
    marker, path = tool_paths()[tool]
    if tool in PLUGIN_JS:
        if not add:
            if os.path.exists(path):
                os.remove(path)
            return 0
        text = PLUGIN_JS[tool] % json.dumps([PY, SELF_SH])
        if read_text(path) != text:
            write_lf(path, text, 0o644)
        print(f"{tool}: plugin at {path}")
        return 0
    old = read_text(path)
    try:
        data = tool_config(tool, read_json(path) if tool not in ("copilot", "kiro") else {}, add)
    except (ValueError, AttributeError) as e:
        print(f"{tool}: not changing {path}: {e}. Fix it and run install again.")
        return 1
    if data is None:
        if os.path.exists(path):
            os.remove(path)
        return 0
    changed = write_json(path, data, old)
    if add:
        print(f"{tool}: hooks {'installed in' if changed else 'already in'} {path}"
              + ("\n  Codex runs new hooks only once you trust them: open codex, run /hooks and trust git-coord's."
                 if tool == "codex" else ""))
    return 0


def refresh_installs():
    """An update (git pull) can add hooks, and nothing else rewrites the copies install wrote into each tool's
    settings: bring the ones this copy installed up to date, quietly. Anyone else's (another copy, a plugin) stay."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            mine = (SELF_SH, LAUNCHER.replace(os.sep, "/"))  # paths, as JSON escapes the quotes around them
            if any(m in (read_text(settings_path()) or "") for m in mine):
                install()
            for tool, (_, path) in tool_paths().items():
                text = read_text(path) or ""
                if tool not in PLUGIN_JS and f"hook {tool} " in text and any(m in text for m in mine):
                    install_tool(tool)
    except (OSError, ValueError):
        pass  # never stop a session from starting


def global_alias(quiet=False):
    """Make `git coord <command>` work in every repo on this machine. Leaves someone else's coord alias alone."""
    cur = git_at(home(), "config", "--global", "alias.coord") or ""
    if cur and "coord.py" not in cur:
        return
    if cur != "!" + CMD:
        subprocess.run([*GIT, "config", "--global", "alias.coord", "!" + CMD], capture_output=True)
    if not quiet:
        print("git coord <command> now works in every repo on this machine. Start one with: git coord init <name>")


def plugin_installed(tool):
    """Is git-coord already in this tool as its plugin or extension? Then `install --tool all` leaves it alone."""
    marker = tool_paths()[tool][0]
    if tool == "codex":
        return os.path.isdir(os.path.join(marker, "plugins", "cache", "git-coord"))
    if tool == "gemini":
        return os.path.isdir(os.path.join(marker, "extensions", "git-coord"))
    if tool == "copilot":  # its config.json starts with // comments
        text = "\n".join(l for l in (read_text(os.path.join(marker, "config.json")) or "").splitlines()
                         if not l.lstrip().startswith("//"))
        try:
            return any(p.get("name") == "git-coord" for p in json.loads(text or "{}").get("installedPlugins", []))
        except (ValueError, AttributeError):
            return False
    return False


def cmd_install(args):
    if not args.uninstall:
        global_alias()
    tools = args.tool or ["claude"]
    if "all" in tools:
        found = [t for t, (marker, _) in tool_paths().items() if os.path.isdir(marker)]
        try:
            plugin = any(k.startswith("git-coord@") and v for k, v in
                         read_json(settings_path()).get("enabledPlugins", {}).items())
        except (ValueError, AttributeError):
            plugin = False
        # Its plugin or extension brings the same hooks: don't add a second set (removing ours is still fine).
        has_plugin = [] if args.uninstall else [t for t in found if plugin_installed(t)]
        tools = ([] if plugin else ["claude"]) + [t for t in found if t not in has_plugin]
        using = (["Claude Code"] if plugin else []) + has_plugin
        print("Found: " + ", ".join(tools or ["no AI tools"]) + (f" (using the git-coord plugin in {', '.join(using)})"
                                                                if using else ""))
    code = 0
    for t in tools:
        if t == "claude":
            code |= install() if not args.uninstall else uninstall()
        elif t in tool_paths():
            code |= install_tool(t, add=not args.uninstall)
        else:
            print(f"unknown tool {t}: use one of claude, {', '.join(tool_paths())} or all")
            code = 1
    return code


EXAMPLES = {"claim": "claim src/auth/ src/types.ts --for 5m", "release": "release src/auth/",
            "take": "take alpha-3 --claim src/auth/ --for 5m", "done": "done 1a2b3c4", "init": "init alpha",
            "task": 'task add "Fix the login form" --priority high', "msg": 'msg "alpha-3 @beta: renamed User.name"',
            "set": 'set blocked --note "waiting on the API"', "uses": "uses src/api.ts", "yield": "yield src/auth/"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        """One line with an example, instead of argparse's usage dump: easier for agents to act on."""
        cmd = self.prog.split()[-1]
        if cmd == "coord.py" and len(sys.argv) > 1:  # the top level reports unknown flags of every command
            cmd = sys.argv[1]
        print(f"coord.py {cmd}: {message}. Example: {CMD} {EXAMPLES.get(cmd, 'status')}")
        sys.exit(2)


def parser():
    p = Parser(prog="coord.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("init")
    s.add_argument("name", nargs="?", default="")
    s.add_argument("--takeover", action="store_true")
    s.add_argument("--auto", action="store_true", help="pick a name from the tool and folder (no user to ask)")
    s.add_argument("--project", action="store_true", help="offer the plugin to everyone opening this repo")
    sub.add_parser("agents-md")
    s = sub.add_parser("status")
    s.add_argument("--watch", nargs="?", type=int, const=5, default=None, metavar="SECONDS")
    sub.add_parser("next")
    s = sub.add_parser("wait")
    s.add_argument("--seconds", type=int, default=90, help="give up after this long (default 90)")
    sub.add_parser("migrate")
    sub.add_parser("doctor")
    s = sub.add_parser("claim")
    s.add_argument("paths", nargs="+")
    s.add_argument("--for", dest="minutes", type=parse_duration, default=15, metavar="5m")
    s.add_argument("--task", default="")
    s.add_argument("--fresh", action="store_true", help="don't wait for others' finished work (user's call)")
    s = sub.add_parser("uses")
    s.add_argument("paths", nargs="*")
    s.add_argument("--clear", action="store_true")
    s = sub.add_parser("release")
    s.add_argument("paths", nargs="*")
    s.add_argument("--from", dest="from_", default="")
    s = sub.add_parser("yield")
    s.add_argument("paths", nargs="*")
    s = sub.add_parser("take")
    s.add_argument("id", nargs="?", default="")
    s.add_argument("--claim", nargs="+", default=[])
    s.add_argument("--for", dest="minutes", type=parse_duration, default=15, metavar="5m")
    s = sub.add_parser("done")
    s.add_argument("commit", nargs="?", default="")
    s = sub.add_parser("task")
    tsub = s.add_subparsers(dest="task_cmd", required=True)
    t = tsub.add_parser("add")
    t.add_argument("title")
    t.add_argument("--priority", choices=list(PRIORITY), default="normal")
    t.add_argument("--blocked-by", nargs="+", default=[])
    t.add_argument("--body", default="")
    t = tsub.add_parser("priority")
    t.add_argument("id")
    t.add_argument("priority", choices=list(PRIORITY))
    s = sub.add_parser("set")
    s.add_argument("status", choices=STATUSES)
    s.add_argument("--note")
    s = sub.add_parser("msg")
    s.add_argument("text", nargs="*")
    s.add_argument("--clear", nargs="?", type=int, const=0)
    s = sub.add_parser("install")
    s.add_argument("--tool", nargs="+", metavar="TOOL", help="claude, codex, gemini, cursor, copilot, kiro, "
                   "opencode, amp, or all (every one found on this machine); default claude")
    s = sub.add_parser("uninstall")
    s.add_argument("--repo", action="store_true", help="remove the commit guard from this repo instead")
    s.add_argument("--tool", nargs="+", metavar="TOOL")
    s = sub.add_parser("bg-fetch")
    s.add_argument("root")
    s = sub.add_parser("session-end")
    s.add_argument("root")
    return p


def use_utf8():
    """Claude's hook JSON and our output are UTF-8, but a Windows console starts in a legacy code page."""
    for name in ("stdin", "stdout", "stderr"):
        reconfigure = getattr(getattr(sys, name), "reconfigure", None)  # missing when replaced, e.g. by tests
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except ValueError:  # the stream is already closed
                pass


def main(argv):
    use_utf8()
    hook = argv[1] if len(argv) > 1 else ""
    if hook in LEGACY or (hook == "hook" and len(argv) > 3):
        tool, event = ("claude", LEGACY[hook]) if hook in LEGACY else (argv[2], argv[3])
        event = "pre" if event == "pre-shell" else event  # its own name so the launcher can skip unused repos
        try:
            data = json.load(sys.stdin)
        except ValueError:
            data = {}
        try:
            return run_hook(tool, event, data, plugin_caller(data) if hook in LEGACY else None)
        except Exception as e:  # noqa: BLE001 - a hook must never break the tool it runs in
            sys.stderr.write(f"git-coord: internal error in the {event} hook ({e!r}); please report it\n")
            return 0
    if hook == "pre-commit":
        return pre_commit()
    try:
        args = parser().parse_args(argv[1:])
    except SystemExit as e:  # argparse already printed the usage line
        return e.code if isinstance(e.code, int) else 0
    commands = {"init": cmd_init, "claim": cmd_claim, "release": cmd_release, "yield": cmd_yield, "uses": cmd_uses,
                "take": cmd_take, "done": cmd_done, "task": cmd_task, "set": cmd_set, "msg": cmd_msg,
                "status": cmd_status, "next": cmd_next, "wait": cmd_wait, "migrate": cmd_migrate, "agents-md": cmd_agents_md,
                "doctor": cmd_doctor}
    if args.cmd in commands:
        return commands[args.cmd](args)
    if args.cmd == "install":
        args.uninstall = False
        return cmd_install(args)
    if args.cmd == "uninstall":
        if args.repo:  # only on request: switching to the plugin runs uninstall and keeps the guards
            uninstall_here()
            return 0
        args.uninstall = True
        return cmd_install(args)
    if args.cmd == "bg-fetch":
        Repo(args.root).fetch()
        return 0
    if args.cmd == "session-end":
        return cmd_session_end(args)
    parser().print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
