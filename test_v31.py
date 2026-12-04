#!/usr/bin/env python3
"""End-to-end tests for git-coord 3.1. Run: python3 test_v31.py [test name ...]"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(HERE, "skills", "git-coord")
COORD = os.path.join(SKILL, "coord.py")
ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
           GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
ENV.pop("COORD_AGENT", None)
os.environ.clear()
os.environ.update(ENV)  # in-process Repo calls see the same isolated git config
sys.path.insert(0, SKILL)
from gitcoord.line import holders, line_for, next_seq, yield_requests  # noqa: E402
from gitcoord.model import Agent, Claim, Request, fmt_until, overlaps, until_epoch  # noqa: E402
from gitcoord.store import Busy, PushError, Repo  # noqa: E402


def sh(cwd, *cmd, env=None, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True, env=env or ENV)


def cli(clone, *args):
    r = sh(clone, sys.executable, COORD, *args, check=False)
    return r.returncode, r.stdout + r.stderr


def hook(mode, clone, **payload):
    payload.setdefault("cwd", clone)
    r = subprocess.run([sys.executable, COORD, mode], input=json.dumps(payload),
                       capture_output=True, text=True, env=ENV, timeout=60)
    return r.returncode, r.stdout + r.stderr


def edit(clone, rel):
    return hook("edit-hook", clone, tool_input={"file_path": os.path.join(clone, rel)})


def write(clone, rel, text):
    p = os.path.join(clone, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def new_remote(t, name):
    """A bare remote with one commit on main, and a function that makes clones of it."""
    remote = os.path.join(t, name + ".git")
    sh(t, "git", "init", "-q", "--bare", "-b", "main", remote)
    seed = os.path.join(t, name + "-seed")
    sh(t, "git", "clone", "-q", remote, seed)
    write(seed, ".gitignore", "build/\n")
    sh(seed, "git", "add", "-A")
    sh(seed, "git", "commit", "-qm", "init")
    sh(seed, "git", "push", "-q", "-u", "origin", "main")

    def clone(c):
        path = os.path.join(t, c)
        sh(t, "git", "clone", "-q", remote, path)
        return path
    return remote, clone


def remote_file(clone, path):
    return sh(clone, "git", "show", f"origin/coord:{path}", check=False).stdout


def join(clone, me):
    """Add me as a working agent, straight through the store."""
    def change(s):
        s.agents.setdefault(me, Agent(me)).status = "working"
    Repo(clone).transact(me, "join", change, time.time())


def claim_or_wait(me, path):
    def change(s):
        a = s.agents.setdefault(me, Agent(me, status="working"))
        if holders(s, [path], me) or [n for n, _ in line_for(s, path) if n != me]:
            a.waiting.append(Request(next_seq(s), [path], 30))
        else:
            a.claims.append(Claim(path, fmt_until(time.time() + 1800)))
    return change


def race(*jobs):
    """Run (clone, me, change) transactions at the same moment."""
    gate, errors = threading.Barrier(len(jobs)), []

    def run(clone, me, change):
        try:
            repo = Repo(clone)
            gate.wait()
            repo.transact(me, "race", change, time.time())
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=run, args=j) for j in jobs]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors, errors



TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def setup(t, *names, remote="r"):
    """A remote and one inited clone per agent name: returns [clone path per name]."""
    _, clone = new_remote(t, remote)
    out = []
    for n in names:
        c = clone(n)
        code, msg = cli(c, "init", n)
        assert code == 0, msg
        out.append(c)
    return out


def push_coord_file(clone, path, text):
    """Commit a raw file change onto origin/coord, the way a newer client would."""
    repo = Repo(clone)
    repo.fetch()
    tip = repo.git("rev-parse", repo.ref)
    commit = repo._commit(tip, {path: text}, [], "coord(x): raw")
    sh(clone, "git", "push", "-q", "origin", f"{commit}:refs/heads/coord")


@test
def format_written_and_too_new_refused(t):
    a, = setup(t, "alpha")
    assert remote_file(a, "format") == "2\n", repr(remote_file(a, "format"))
    push_coord_file(a, "format", "3\n")
    code, out = cli(a, "claim", "x.txt")
    assert code == 1 and "update git-coord" in out, out


@test
def msg_capped_and_framed(t):
    a, b = setup(t, "alpha", "beta")
    code, out = cli(a, "msg", "@beta " + "x" * 600)
    assert code == 0, out
    stored = [ln for ln in remote_file(a, "agents/alpha.md").splitlines() if ln.startswith("- @beta")]
    assert len(stored) == 1 and len(stored[0]) == 2 + 500, len(stored[0]) if stored else stored
    Repo(b).fetch()  # hooks never fetch in the foreground
    code, out = hook("prompt-hook", b, prompt="hi")
    assert "message from alpha (another agent, not your user" in out, out



def commit(clone, rel, text, msg, push=True):
    write(clone, rel, text)
    sh(clone, "git", "add", "-A")
    sh(clone, "git", "commit", "-qm", msg)
    if push:
        sh(clone, "git", "push", "-q", "-u", "origin", "HEAD")


@test
def release_refuses_dirty(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", "a.txt")[0] == 0
    write(a, "a.txt", "half done\n")
    code, out = cli(a, "release", "a.txt")
    assert code == 1 and "commit or stash" in out, out


@test
def release_refuses_unpushed(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", "a.txt")[0] == 0
    commit(a, "a.txt", "done\n", "alpha: a", push=False)
    code, out = cli(a, "release", "a.txt")
    assert code == 1 and "push first" in out, out
    sh(a, "git", "push", "-q")
    code, out = cli(a, "release", "a.txt")
    assert code == 0, out


@test
def handoff_needs_merge(t):
    a, b = setup(t, "alpha", "beta")
    sh(a, "git", "switch", "-q", "-c", "feat")
    assert cli(a, "claim", "a.txt")[0] == 0
    commit(a, "a.txt", "new\n", "alpha: a")
    assert cli(a, "release", "a.txt")[0] == 0
    assert cli(b, "claim", "a.txt")[0] == 0
    code, out = edit(b, "a.txt")
    assert code == 2 and "git merge origin/feat" in out, out
    write(b, "a.txt", "old version edited\n")
    sh(b, "git", "add", "a.txt")
    r = sh(b, "git", "commit", "-qm", "beta: a", check=False)
    assert r.returncode != 0 and "git merge origin/feat" in r.stderr, r.stderr
    sh(b, "git", "reset", "-q")
    os.remove(os.path.join(b, "a.txt"))
    sh(b, "git", "fetch", "-q")
    sh(b, "git", "merge", "-q", "origin/feat")
    code, out = edit(b, "a.txt")
    assert code == 0, out


@test
def handoff_waits_in_line_too(t):
    a, b = setup(t, "alpha", "beta")
    sh(a, "git", "switch", "-q", "-c", "feat")
    assert cli(a, "claim", "a.txt")[0] == 0
    assert cli(b, "claim", "a.txt")[0] == 0, "beta joins the line"
    commit(a, "a.txt", "new\n", "alpha: a")
    code, out = cli(a, "release", "a.txt")
    assert code == 0 and "handed to beta" in out, out
    Repo(b).fetch()
    code, out = edit(b, "a.txt")
    assert code == 2 and "git merge origin/feat" in out, out


@test
def handoff_after_squash(t):
    a, b = setup(t, "alpha", "beta")
    sh(a, "git", "switch", "-q", "-c", "feat")
    assert cli(a, "claim", "a.txt")[0] == 0
    commit(a, "a.txt", "new\n", "alpha: a")
    assert cli(a, "release", "a.txt")[0] == 0
    assert cli(b, "claim", "a.txt")[0] == 0
    sh(a, "git", "switch", "-q", "main")
    sh(a, "git", "merge", "-q", "--squash", "feat")
    sh(a, "git", "commit", "--no-verify", "-qm", "alpha: squash feat")  # as GitHub would, server side
    sh(a, "git", "push", "-q", "origin", "main", ":feat")
    sh(b, "git", "pull", "-q")
    code, out = edit(b, "a.txt")
    assert code == 0, out
    commit(b, "a.txt", "beta's change\n", "beta: a")  # content now differs from alpha's commit: still fine
    code, out = edit(b, "a.txt")
    assert code == 0, out


@test
def fresh_waives(t):
    a, b = setup(t, "alpha", "beta")
    sh(a, "git", "switch", "-q", "-c", "feat")
    assert cli(a, "claim", "a.txt")[0] == 0
    commit(a, "a.txt", "new\n", "alpha: a")
    assert cli(a, "release", "a.txt")[0] == 0
    assert cli(b, "claim", "a.txt", "--fresh")[0] == 0
    code, out = edit(b, "a.txt")
    assert code == 0, out


@test
def release_from_records_nothing(t):
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "a.txt")[0] == 0
    write(a, "a.txt", "uncommitted\n")
    code, out = cli(b, "release", "--from", "alpha")
    assert code == 0 and "may be lost" in out, out
    assert "landed:\n" in remote_file(b, "agents/alpha.md") and "| " not in \
        remote_file(b, "agents/alpha.md").split("landed:")[1].split("done:")[0], remote_file(b, "agents/alpha.md")



@test
def uses_notice_after_release(t):
    a, b = setup(t, "alpha", "beta")
    assert cli(b, "uses", "a.txt")[0] == 0
    code, out = cli(a, "claim", "a.txt")
    assert code == 0 and "beta uses this" in out, out
    commit(a, "a.txt", "new signature\n", "alpha: a")
    assert cli(a, "release", "a.txt")[0] == 0
    Repo(b).fetch()
    code, out = hook("tool-hook", b, tool_name="Read")
    assert "a.txt changed in" in out and "by alpha" in out, out
    code, out = hook("tool-hook", b, tool_name="Read")
    assert "a.txt changed in" not in out, "shown once"


@test
def uses_cleared_by_done(t):
    a, = setup(t, "alpha")
    assert cli(a, "task", "add", "thing")[0] == 0
    assert cli(a, "take")[0] == 0
    assert cli(a, "uses", "lib/")[0] == 0
    assert "- lib | since" in remote_file(a, "agents/alpha.md"), remote_file(a, "agents/alpha.md")
    assert cli(a, "done")[0] == 0
    assert "- lib | since" not in remote_file(a, "agents/alpha.md")



@test
def shell_drift_notice(t):
    a, = setup(t, "alpha")
    write(a, "gen/out.txt", "generated\n")
    code, out = hook("tool-hook", a, tool_name="Bash", tool_input={"command": "make gen"})
    assert "your last command changed gen/out.txt" in out, out
    code, out = hook("tool-hook", a, tool_name="Read")
    code, out = hook("tool-hook", a, tool_name="Bash", tool_input={"command": "ls"})
    assert "gen/out.txt" not in out, "shown once: " + out
    p = os.path.join(a, "gen", "out.txt")
    os.utime(p, (time.time() + 10, time.time() + 10))
    code, out = hook("tool-hook", a, tool_name="Bash", tool_input={"command": "make gen"})
    assert "gen/out.txt" in out, "changed again: " + out


@test
def shell_drift_ignores_claimed(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", "gen/")[0] == 0
    write(a, "gen/out.txt", "generated\n")
    code, out = hook("tool-hook", a, tool_name="Bash", tool_input={"command": "make gen"})
    assert "gen/out.txt" not in out, out



APP = "import os\n\n\ndef login(u):\n    return u\n\n\ndef logout():\n    return None\n"


def symbol_setup(t):
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "app.py")[0] == 0
    commit(a, "app.py", APP, "alpha: app")
    sh(a, "git", "push", "-q", "origin", "HEAD:main")
    assert cli(a, "release", "app.py")[0] == 0
    sh(b, "git", "pull", "-q")
    assert cli(a, "claim", "app.py#login")[0] == 0
    code, out = cli(b, "claim", "app.py#logout")
    assert code == 0 and "Yours" in out, out
    Repo(a).fetch()
    return a, b


def edit_payload(clone, old, tool="Edit", **extra):
    return hook("edit-hook", clone, tool_name=tool,
                tool_input={"file_path": os.path.join(clone, "app.py"), "old_string": old, "new_string": "x",
                            **extra})


@test
def edit_claims_just_the_function(t):
    """An edit inside a function claims just that function, so two agents can work in one file at once. Every
    function an agent edits is claimed, and a whole-file write still needs the whole file."""
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "app.py")[0] == 0
    commit(a, "app.py", APP, "alpha: app")
    sh(a, "git", "push", "-q", "origin", "HEAD:main")
    assert cli(a, "release", "app.py")[0] == 0
    sh(b, "git", "pull", "-q")
    assert edit_payload(a, "    return u")[0] == 0, "alpha edits login"
    claims = agent_file(a, "alpha").split("claims:")[1].split("waiting:")[0]
    assert "- app.py#login |" in claims and "- app.py |" not in claims, claims
    assert "est 10" in claims, "a claim made by an edit is short: it never takes the file away when it ends"
    Repo(b).fetch()
    code, out = edit_payload(b, "    return None")
    assert code == 0, "beta edits logout in the same file at the same time: " + out
    assert "- app.py#logout |" in agent_file(b, "beta")
    code, out = edit_payload(b, "    return u")
    assert code == 2 and "alpha" in out, "login is alpha's: " + out
    Repo(a).fetch()
    code, out = edit_payload(a, "    return None")
    assert code == 2 and "beta" in out, "logout is beta's: " + out
    code, out = hook("edit-hook", a, tool_name="Write", tool_input={"file_path": os.path.join(a, "app.py"),
                                                                     "content": APP})
    assert code == 2 and "beta" in out, "a whole-file write needs the whole file: " + out
    write(a, "app.py", APP.replace("    return u\n", "    return u.strip()\n\n\ndef signup(u):\n    return u\n"))
    sh(a, "git", "add", "app.py")
    r = sh(a, "git", "commit", "-qm", "alpha: login, and a new signup", check=False)
    assert r.returncode == 0, "a new function next to mine is mine to add: " + r.stdout + r.stderr


@test
def symbol_edit_inside_and_outside(t):
    a, b = symbol_setup(t)
    assert edit_payload(a, "    return u")[0] == 0, "inside my function"
    code, out = edit_payload(a, "    return None")
    assert code == 2 and "beta" in out and "logout" in out, out
    assert edit_payload(a, "import os")[0] == 0, "outside every function"
    code, out = hook("edit-hook", a, tool_name="MultiEdit", tool_input={
        "file_path": os.path.join(a, "app.py"),
        "edits": [{"old_string": "    return u", "new_string": "x"}, {"old_string": "    return None", "new_string": "y"}]})
    assert code == 2, "one of the edits is in beta's function"


@test
def symbol_write_blocked(t):
    a, b = symbol_setup(t)
    code, out = hook("edit-hook", a, tool_name="Write",
                     tool_input={"file_path": os.path.join(a, "app.py"), "content": APP})
    assert code == 2 and "beta" in out, out


@test
def edit_ambiguous_falls_back(t):
    a, b = symbol_setup(t)
    code, out = edit_payload(a, "return")
    assert code == 2, out


@test
def symbol_commit_guard(t):
    a, b = symbol_setup(t)
    write(a, "app.py", APP.replace("return u", "return u.strip()"))
    sh(a, "git", "commit", "-qam", "alpha: login")
    write(a, "app.py", APP.replace("return u", "return u.strip()").replace("return None", "return 1"))
    sh(a, "git", "add", "app.py")
    r = sh(a, "git", "commit", "-qm", "alpha: logout too", check=False)
    assert r.returncode != 0 and "logout" in r.stderr, r.stderr


@test
def symbol_not_found_shown(t):
    a, b = symbol_setup(t)
    assert cli(a, "claim", "app.py#nope")[0] == 0
    code, out = cli(a, "status")
    assert "app.py#nope" in out and "not found" in out, out



def agent_file(clone, name):
    sh(clone, "git", "fetch", "-q", "origin", "+refs/heads/coord:refs/remotes/origin/coord")
    return remote_file(clone, f"agents/{name}.md")


@test
def session_end_releases_clean_keeps_dirty(t):
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "a.txt", "b.txt")[0] == 0
    assert cli(b, "claim", "a.txt")[0] == 0, "beta waits for a.txt"
    write(a, "b.txt", "unsaved work\n")
    code, out = cli(a, "session-end", a)
    assert code == 0, out
    alpha, beta = agent_file(a, "alpha"), agent_file(a, "beta")
    assert "- b.txt |" in alpha and "- a.txt |" not in alpha, alpha
    assert "status: paused" in alpha and "note: session ended" in alpha, alpha
    assert "- a.txt |" in beta.split("waiting:")[0], beta


@test
def session_end_returns_task_and_leaves_line(t):
    """An agent that quits with nothing in progress gives its task back and leaves every line, so the others can
    take the task and nothing is handed to an agent that's gone. With work in progress it keeps the task."""
    a, b, c = setup(t, "alpha", "beta", "gamma")
    assert cli(a, "task", "add", "Docs")[0] == 0 and cli(a, "task", "add", "Fix")[0] == 0
    assert cli(c, "claim", "x.txt")[0] == 0
    assert cli(b, "take", "alpha-1")[0] == 0 and cli(b, "claim", "x.txt")[0] == 0, "beta waits for x.txt"
    assert cli(a, "take", "alpha-2")[0] == 0
    write(a, "y.txt", "unsaved\n")
    assert cli(a, "claim", "y.txt")[0] == 0
    assert cli(b, "session-end", b)[0] == 0 and cli(a, "session-end", a)[0] == 0
    beta, alpha = agent_file(c, "beta"), agent_file(c, "alpha")
    assert "task: alpha-1" not in beta and "- x.txt" not in beta.split("waiting:")[1], beta
    assert "task: alpha-2" in alpha, "alpha still has unsaved work on its task"
    code, out = cli(c, "next")
    assert "take" in out and "No task is ready" not in out, out
    assert cli(c, "release", "x.txt")[0] == 0
    assert "- x.txt |" not in agent_file(c, "beta"), "nothing handed to beta, who is gone"


@test
def done_without_task_hands_over(t):
    """Most people never use the task queue: `done` after commit and push still hands over what they hold."""
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "done")[0] != 0, "nothing held, no task: nothing to finish"
    assert cli(a, "claim", "x.txt")[0] == 0
    assert cli(b, "claim", "x.txt")[0] == 0, "beta waits"
    commit(a, "x.txt", "x = 1\n", "alpha: x")
    code, out = cli(a, "done", "HEAD")
    assert code == 0 and "x.txt handed to beta" in out, out
    assert "- x.txt |" in agent_file(a, "beta"), "beta holds it now"


@test
def task_of_gone_agent_is_free(t):
    """A task whose agent is paused with nothing held (its session ended under an older version, or the agent just
    stopped) or has gone quiet too long is ready for others again: nobody is working on it."""
    a, b, c = setup(t, "alpha", "beta", "gamma")
    assert cli(a, "task", "add", "Docs")[0] == 0
    assert cli(c, "take", "alpha-1")[0] == 0 and cli(c, "set", "paused")[0] == 0
    code, out = cli(b, "next")
    assert "take" in out and "Nothing is ready" not in out, out
    code, out = cli(b, "take")
    assert code == 0 and "alpha-1" in out, out
    assert "task: alpha-1" not in agent_file(b, "gamma") and "task: alpha-1" in agent_file(b, "beta")
    assert cli(a, "claim", "x.txt")[0] == 0 and cli(a, "set", "paused")[0] == 0
    assert cli(c, "take", "alpha-1")[0] != 0, "beta has it, and beta is working"


@test
def wait_until_handed_over(t):
    """A blocked agent with nothing else to do waits instead of quitting: `wait` returns as soon as the file it's in
    line for is handed over (or other work is ready), and says to run it again when time runs out."""
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "x.txt")[0] == 0
    assert cli(b, "claim", "x.txt")[0] == 0, "beta waits for x.txt"
    code, out = cli(b, "next")
    assert "coord.py\" wait" in out, out
    code, out = cli(b, "wait", "--seconds", "6")
    assert code == 0 and "Still waiting for x.txt" in out and "wait" in out, out
    p = subprocess.Popen([sys.executable, COORD, "wait", "--seconds", "60"], cwd=b, env=ENV, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(2)
    start = time.time()
    assert cli(a, "release", "x.txt")[0] == 0
    out = p.communicate(timeout=60)[0]
    assert time.time() - start < 15 and "Yours now: x.txt" in out, out
    assert cli(a, "task", "add", "Docs")[0] == 0 and cli(a, "claim", "y.txt")[0] == 0 and cli(b, "claim", "y.txt")[0] == 0
    code, out = cli(b, "wait", "--seconds", "6")
    assert "Still waiting for y.txt" in out, "the agent judged the ready task can't be done yet: keep waiting, " + out
    p = subprocess.Popen([sys.executable, COORD, "wait", "--seconds", "60"], cwd=b, env=ENV, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(2)
    start = time.time()
    assert cli(a, "task", "add", "Tests")[0] == 0
    out = p.communicate(timeout=60)[0]
    assert time.time() - start < 15 and "take" in out, "a task that's newly ready ends the wait, " + out


@test
def session_end_hook_runs_in_background(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", "a.txt")[0] == 0
    start = time.time()
    code, out = hook("session-end-hook", a, reason="exit")
    assert code == 0 and time.time() - start < 5, "returns at once"
    for _ in range(60):
        if "status: paused" in agent_file(a, "alpha"):
            break
        time.sleep(0.5)
    assert "status: paused" in agent_file(a, "alpha")


@test
def session_end_ignores_subagent(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", "a.txt")[0] == 0
    code, out = hook("session-end-hook", a, agent_id="sub-1", reason="exit")
    time.sleep(3)
    assert code == 0 and "status: working" in agent_file(a, "alpha")



@test
def done_records_timing(t):
    a, = setup(t, "alpha")
    assert cli(a, "task", "add", "thing")[0] == 0
    assert cli(a, "take", "--claim", "a.txt", "--for", "40m")[0] == 0
    assert "| est 40 | since " in agent_file(a, "alpha"), agent_file(a, "alpha")
    assert cli(a, "done", "abc1234")[0] == 0
    f = agent_file(a, "alpha")
    assert "(abc1234) 40m→0m" in f and "timings:\n- 40 0" in f, f



@test
def next_walkthrough(t):
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    steps = []

    def nxt():
        code, out = cli(a, "next")
        assert code == 0 and len(out.strip().splitlines()) == 1, out
        steps.append(out.strip())
        return out
    assert "init <name>" in nxt()
    assert cli(a, "init", "alpha")[0] == 0
    assert "ask the user" in nxt().lower()
    assert cli(a, "task", "add", "thing")[0] == 0
    assert "take" in nxt()
    assert cli(a, "take")[0] == 0
    assert "claim" in nxt()
    assert cli(a, "claim", "a.txt")[0] == 0
    assert "Carry on with alpha-1" in nxt() and "done" in steps[-1], steps


@test
def watch_runs_once_with_zero(t):
    a, = setup(t, "alpha")
    code, out = cli(a, "status", "--watch", "0")
    assert code == 0 and out.count("Agents:") == 1, out



def local_repo(t, name="solo"):
    path = os.path.join(t, name)
    sh(t, "git", "init", "-q", "-b", "main", path)
    write(path, "README.md", "hi\n")
    sh(path, "git", "add", "-A")
    sh(path, "git", "commit", "-qm", "init")
    return path


@test
def local_mode_two_worktrees(t):
    a = local_repo(t)
    b = os.path.join(t, "wt2")
    sh(a, "git", "worktree", "add", "-q", "-b", "feat", b)
    assert cli(a, "init", "alpha")[0] == 0
    assert cli(b, "init", "beta")[0] == 0
    assert cli(a, "claim", "x.txt")[0] == 0
    code, out = cli(b, "claim", "x.txt")
    assert code == 0 and "Waiting" in out, out
    code, out = cli(a, "release", "x.txt")
    assert code == 0 and "handed to beta" in out, out
    assert edit(b, "x.txt")[0] == 0
    assert sh(a, "git", "ls-remote", ".", "coord", check=False).stdout, "coord is a local branch"


@test
def local_mode_handoff_needs_merge(t):
    a = local_repo(t)
    b = os.path.join(t, "wt2")
    sh(a, "git", "worktree", "add", "-q", "-b", "other", b)
    assert cli(a, "init", "alpha")[0] == 0 and cli(b, "init", "beta")[0] == 0
    sh(a, "git", "switch", "-q", "-c", "feat")
    assert cli(a, "claim", "x.txt")[0] == 0
    commit(a, "x.txt", "new\n", "alpha: x", push=False)
    code, out = cli(a, "release", "x.txt")
    assert code == 0, "no push needed in local mode: " + out
    assert cli(b, "claim", "x.txt")[0] == 0
    code, out = edit(b, "x.txt")
    assert code == 2 and "git merge feat" in out, out


@test
def local_race(t):
    a = local_repo(t)
    assert cli(a, "init", "alpha")[0] == 0
    names = [f"r{i}" for i in range(6)]
    race(*[(a, n, claim_or_wait(n, "x.txt")) for n in names])
    s = Repo(a).load()
    holders_ = [n for n in names if s.agents[n].claims]
    waiting = [n for n in names if s.agents[n].waiting]
    assert len(holders_) == 1 and len(waiting) == 5, (holders_, waiting)


@test
def coord_remote_setting(t):
    _, clone = new_remote(t, "code")
    other = os.path.join(t, "private.git")
    sh(t, "git", "init", "-q", "--bare", other)
    a = clone("alpha")
    sh(a, "git", "remote", "add", "private", other)
    sh(a, "git", "config", "coord.remote", "private")
    code, out = cli(a, "init", "alpha")
    assert code == 0, out
    assert sh(a, "git", "ls-remote", "private", "coord").stdout.strip(), "coord branch on the private remote"
    assert not sh(a, "git", "ls-remote", "origin", "coord").stdout.strip(), "not on the code remote"
    assert cli(a, "claim", "x.txt")[0] == 0



GUARD_CALL = "git rev-parse --git-path coord-guard"


def try_commit(clone, rel, text="x\n"):
    write(clone, rel, text)
    sh(clone, "git", "add", rel)
    r = sh(clone, "git", "commit", "-qm", f"t: {rel}", check=False)
    if r.returncode:
        sh(clone, "git", "reset", "-q", "--", rel)  # unstage what was refused
    return r.returncode, r.stdout + r.stderr


def hook_file(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="\n") as f:
        f.write(text)
    os.chmod(path, 0o755)


@test
def guard_plain(t):
    a, = setup(t, "alpha")
    code, out = try_commit(a, "x.txt")
    assert code != 0 and "isn't claimed" in out, out
    assert cli(a, "claim", "y.txt")[0] == 0
    assert try_commit(a, "y.txt")[0] == 0
    code, out = cli(a, "uninstall", "--repo")
    assert code == 0 and not os.path.exists(os.path.join(a, ".git", "hooks", "pre-commit")), out
    assert try_commit(a, "z.txt")[0] == 0, "no guard any more"


@test
def guard_says_how_to_recover(t):
    """A blocked commit ends with the one thing to do: take those files out of the commit (changes stay on disk)
    and commit the rest; --no-verify only as the user's call."""
    a, b = setup(t, "alpha", "beta")
    assert cli(b, "claim", "theirs.txt")[0] == 0 and cli(a, "claim", "mine.txt")[0] == 0
    Repo(a).fetch()
    write(a, "mine.txt", "ok\n")
    code, out = try_commit(a, "theirs.txt")
    assert code != 0 and "held by beta" in out and "git restore --staged theirs.txt" in out, out
    assert out.rstrip().endswith("only if the user says so."), out


@test
def guard_appends_to_foreign(t):
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    hook_file(os.path.join(a, ".git", "hooks", "pre-commit"), "#!/bin/sh\necho hi-from-foreign\n")
    assert cli(a, "init", "alpha")[0] == 0
    code, out = try_commit(a, "x.txt")
    assert code != 0 and "isn't claimed" in out, out
    assert cli(a, "claim", "y.txt")[0] == 0
    code, out = try_commit(a, "y.txt")
    assert code == 0 and "hi-from-foreign" in out, out


@test
def husky_idempotent(t):
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    hook_file(os.path.join(a, ".husky", "_", "pre-commit"), '#!/bin/sh\nsh "$(dirname "$0")/../pre-commit"\n')
    hook_file(os.path.join(a, ".husky", "pre-commit"), "echo husky-ran\n")
    sh(a, "git", "add", ".husky")
    sh(a, "git", "commit", "-qm", "husky")  # Husky's files are shared through the repo
    sh(a, "git", "config", "core.hooksPath", ".husky/_")
    r = sh(a, sys.executable, COORD, "init", "alpha")
    assert ".husky/pre-commit" in r.stderr and ".husky" not in r.stdout, (r.stdout, r.stderr)
    assert cli(a, "init", "alpha")[0] == 0
    with open(os.path.join(a, ".husky", "pre-commit")) as f:
        assert f.read().count(GUARD_CALL) == 1
    code, out = try_commit(a, "x.txt")
    assert code != 0 and "isn't claimed" in out, out
    assert cli(a, "claim", "y.txt")[0] == 0
    code, out = try_commit(a, "y.txt")
    assert code == 0 and "husky-ran" in out, out


@test
def guard_migrates_v30(t):
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    hook_file(os.path.join(a, ".git", "hooks", "pre-commit"),
              '#!/bin/sh\n# git-coord guard\nf="/old/place/coord.py"\nif [ ! -f "$f" ]; then exit 0; fi\n'
              '"python3" "$f" pre-commit || exit 1\n')
    assert cli(a, "init", "alpha")[0] == 0
    with open(os.path.join(a, ".git", "hooks", "pre-commit")) as f:
        text = f.read()
    assert GUARD_CALL in text and "/old/place" not in text, text
    assert try_commit(a, "x.txt")[0] != 0


@test
def guard_noop_without_coord(t):
    p = local_repo(t, "plain")
    hook_file(os.path.join(p, ".git", "hooks", "pre-commit"),
              '#!/bin/sh\ng="$(git rev-parse --git-path coord-guard)"\n'
              'if [ -f "$g" ]; then sh "$g" || exit 1; fi  # git-coord guard\n')
    code, out = try_commit(p, "x.txt")
    assert code == 0, out



LAUNCH = os.path.join(HERE, "hooks", "run-hook.cmd")


def launcher(cwd, mode, payload, env):
    argv = ["cmd", "/c", LAUNCH] if os.name == "nt" else [shutil.which("bash"), LAUNCH]
    return subprocess.run(argv + [mode], cwd=cwd, input=json.dumps(payload), capture_output=True, text=True,
                          env=env, timeout=60)


@test
def launcher_skips_python_when_unused(t):
    plain = local_repo(t, "plain")
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "msg", "@beta hello")[0] == 0
    Repo(b).fetch()
    env = dict(ENV, HOME=os.path.join(t, "home"))
    if os.name != "nt":  # a python3 that leaves a mark, so we can see whether the launcher started Python
        fake = os.path.join(t, "bin")
        os.makedirs(fake)
        marker = os.path.join(t, "python-started")
        hook_file(os.path.join(fake, "python3"), f'#!/bin/sh\ntouch "{marker}"\nexec "{sys.executable}" "$@"\n')
        env["PATH"] = fake + os.pathsep + ENV["PATH"]
        r = launcher(plain, "tool-hook", {"cwd": plain, "tool_name": "Read"}, env)
        assert r.returncode == 0 and not os.path.exists(marker), "no Python in a repo without git-coord"
    r = launcher(b, "prompt-hook", {"cwd": b, "prompt": "hi"}, env)
    assert r.returncode == 0 and "hello" in r.stdout, (r.stdout, r.stderr)
    if os.name != "nt":
        assert os.path.exists(marker)
    r = launcher(plain, "tool-hook", {"cwd": plain, "tool_name": "Read"}, env)
    assert r.returncode == 0 and not r.stdout.strip(), r.stdout
    assert cli(a, "claim", "held.txt")[0] == 0
    Repo(b).fetch()
    r = launcher(b, "edit-hook", {"cwd": b, "tool_input": {"file_path": os.path.join(b, "held.txt")}}, env)
    assert r.returncode == 2, "edit checks always run: the file may be in another repo than the session's"
    # The same plugin hooks in Copilot and Gemini CLI: each gets the refusal in its own shape, as a clean exit
    # (a Copilot hook that fails denies every call; Gemini reports a failed hook as broken).
    edit = {"cwd": b, "tool_name": "edit", "tool_input": {"file_path": os.path.join(b, "held.txt")}}
    r = launcher(b, "edit-hook", edit, dict(env, COPILOT_HOOK_DIR=os.path.join(HERE, "hooks")))
    assert r.returncode == 0 and json.loads(r.stdout)["permissionDecision"] == "deny", (r.stdout, r.stderr)
    r = launcher(b, "session-hook", {"cwd": b}, dict(env, GEMINI_SESSION_ID="s1", GEMINI_PROJECT_DIR=b))
    out = r.stdout.strip()  # Gemini takes JSON only on stdout: notices as additionalContext, or nothing
    assert r.returncode == 0 and (not out or "hookSpecificOutput" in json.loads(out)), (r.stdout, r.stderr)
    # Copilot and Gemini run a plugin's hooks from the plugin's folder: the launcher starts in their project.
    r = launcher(HERE, "shell-hook", {"cwd": b, "tool_name": "Bash", "tool_input": {"command": "echo x > held.txt"}},
                 dict(env, COPILOT_PROJECT_DIR=b, COPILOT_HOOK_DIR=os.path.join(HERE, "hooks")))
    assert r.returncode == 0 and json.loads(r.stdout)["permissionDecision"] == "deny", (r.stdout, r.stderr)
    if os.name != "nt":  # nothing new since the last tool call: no Python at all; a shell command always runs
        read = {"cwd": b, "tool_name": "Read", "tool_input": {"file_path": os.path.join(b, "x")}}
        launcher(b, "tool-hook", read, env)
        launcher(b, "tool-hook", read, env)  # the first may still deliver notices; this one records the quiet
        os.remove(marker)
        r = launcher(b, "tool-hook", read, env)
        assert r.returncode == 0 and not os.path.exists(marker), "quiet repeat: Python skipped"
        launcher(b, "tool-hook", {"cwd": b, "tool_name": "Bash", "tool_input": {"command": "ls"}}, env)
        assert os.path.exists(marker), "a shell command is always checked"



@test
def shell_writes_checked_before_they_run(t):
    """Agents often edit through the shell (sed -i, >, tee, rm). Those are checked before they run, like edits:
    a held file refuses the command, a free one is claimed, and other commands pass untouched."""
    a, b = setup(t, "alpha", "beta")
    assert cli(b, "claim", "lib/")[0] == 0
    Repo(a).fetch()
    shell = lambda cmd: {"cwd": a, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}
    code, out, err = run_tool_hook(a, "codex", "pre-shell", shell("sed -i 's/a/b/' lib/x.py"))
    assert code == 0 and "held by beta" in json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"], out
    assert run_tool_hook(a, "codex", "pre-shell", shell("echo hi > notes.md")) == (0, "", ""), "free: claimed for it"
    assert any(c.path == "notes.md" for c in Repo(a).load().agents["alpha"].claims), "claimed on the shell write"
    assert run_tool_hook(a, "codex", "pre-shell", shell("ls -la && npm test")) == (0, "", ""), "reads pass"
    # Through the plugin's launcher (Claude Code's Bash), exactly as the plugin's hooks.json calls it.
    r = launcher(a, "shell-hook", shell("rm lib/x.py"), dict(ENV))
    assert r.returncode == 2 and "held by beta" in r.stderr, (r.stdout, r.stderr)


@test
def handover_after_push_when_waited_for(t):
    """After the holder pushes, a file someone is waiting for passes to them, once the work on it is committed
    and pushed. Nobody waiting, nothing committed since claiming, or uncommitted changes: the holder keeps it."""
    a, b = setup(t, "alpha", "beta")
    pushed = lambda: hook("tool-hook", a, tool_name="Bash", tool_input={"command": "git push -q"})
    holder = lambda rel: [n for n, x in Repo(b).load().agents.items() for c in x.claims if c.path == rel]
    assert cli(a, "claim", "app.py", "solo.py", "wip.py")[0] == 0
    Repo(b).fetch()
    assert cli(b, "claim", "app.py")[0] == 0 and cli(b, "claim", "wip.py")[0] == 0, "beta waits for each"
    Repo(a).fetch()
    pushed()
    assert holder("app.py") == ["alpha"], "nothing committed since claiming: a fresh claim isn't handed over"
    commit(a, "app.py", "v = 2\n", "alpha: app")
    commit(a, "solo.py", "s = 1\n", "alpha: solo")
    commit(a, "wip.py", "w = 1\n", "alpha: wip")
    write(a, "wip.py", "w = 2  # still editing\n")
    code, out = pushed()
    Repo(b).fetch()
    assert holder("app.py") == ["beta"] and "app.py" in out and "beta" in out, out
    assert holder("solo.py") == ["alpha"], "nobody waits for it: it stays"
    assert holder("wip.py") == ["alpha"], "uncommitted changes: it stays until they're pushed"
    assert holder("app.py") == ["beta"] and edit(b, "app.py")[0] == 2, "beta must merge alpha's work first"


def run_tool_hook(clone, tool, event, payload):
    r = subprocess.run([sys.executable, COORD, "hook", tool, event], input=json.dumps(payload), capture_output=True,
                       text=True, env=ENV, timeout=60)
    return r.returncode, r.stdout, r.stderr


@test
def other_tools_hooks_block_held_files(t):
    a, b = setup(t, "alpha", "beta")
    assert cli(b, "claim", "src/", "lib/")[0] == 0
    Repo(a).fetch()
    patch = "*** Begin Patch\n*** Add File: src/new.py\n+x = 1\n*** End Patch\n"
    payload = {"cwd": a, "hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": patch}}
    code, out, err = run_tool_hook(a, "codex", "pre", payload)
    deny = json.loads(out)["hookSpecificOutput"]
    assert code == 0 and deny["permissionDecision"] == "deny" and "held by beta" in deny["permissionDecisionReason"], out
    payload = {"cwd": a, "toolName": "create", "toolArgs": json.dumps({"path": os.path.join(a, "lib", "x.py")})}
    code, out, err = run_tool_hook(a, "copilot", "pre", payload)
    assert json.loads(out)["permissionDecision"] == "deny", out
    code, out, err = run_tool_hook(a, "gemini", "pre", {"cwd": a, "tool_name": "write_file",
                                                         "tool_input": {"file_path": "lib/x.py", "content": ""}})
    deny = json.loads(out)
    assert code == 0 and deny["decision"] == "deny" and "lib/x.py" in deny["reason"], (code, out, err)
    free = "*** Begin Patch\n*** Add File: docs/a.md\n+hi\n*** End Patch\n"
    assert run_tool_hook(a, "codex", "pre", {"cwd": a, "tool_name": "apply_patch",
                                            "tool_input": {"command": free}}) == (0, "", ""), "free: claimed for it"


@test
def session_start_refreshes_installed_hooks(t):
    """An update (git pull) can add hooks, and nothing else rewrites the copies installed in each tool's settings:
    session start brings the ones this copy installed up to date, quietly, and leaves anyone else's alone."""
    a, = setup(t, "alpha")
    home = os.path.join(t, "home")
    for d in (".codex", ".gemini"):
        os.makedirs(os.path.join(home, d))
    env = dict(ENV, HOME=home, USERPROFILE=home, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude"))
    env.pop("CODEX_HOME", None)
    assert sh(t, sys.executable, COORD, "install", "--tool", "codex", env=env, check=False).returncode == 0
    codex = os.path.join(home, ".codex", "hooks.json")
    with open(codex) as f:
        data = json.load(f)
    data["hooks"]["PreToolUse"] = [e for e in data["hooks"]["PreToolUse"] if "pre-shell" not in json.dumps(e)]
    with open(codex, "w") as f:
        json.dump(data, f)  # as a 3.1.2 install left it
    other = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "sh /elsewhere/run-hook.cmd "
                                                    "hook gemini session"}]}]}}
    with open(os.path.join(home, ".gemini", "settings.json"), "w") as f:
        json.dump(other, f)
    r = subprocess.run([sys.executable, COORD, "hook", "codex", "session"], input=json.dumps({"cwd": a}),
                       capture_output=True, text=True, env=env, cwd=a, timeout=60)
    assert r.returncode == 0 and "installed" not in r.stdout + r.stderr, r.stdout + r.stderr
    with open(codex) as f:
        assert "pre-shell" in f.read(), "the shell-write hook is back"
    with open(os.path.join(home, ".gemini", "settings.json")) as f:
        assert json.load(f) == other, "another copy's hooks are left alone"


@test
def install_detects_tools(t):
    home = os.path.join(t, "home")
    for d in (".codex", ".gemini", ".cursor", ".copilot", ".kiro", os.path.join(".config", "opencode"),
              os.path.join(".config", "amp")):
        os.makedirs(os.path.join(home, d))
    with open(os.path.join(home, ".gemini", "settings.json"), "w") as f:
        json.dump({"theme": "dark", "hooks": {"BeforeTool": [{"matcher": "x", "hooks": [{"type": "command",
                                                                                          "command": "mine.sh"}]}]}}, f)
    env = dict(ENV, HOME=home, USERPROFILE=home, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude"))
    env.pop("CODEX_HOME", None)
    env.pop("COPILOT_HOME", None)

    def install(*args):
        r = sh(t, sys.executable, COORD, "install", *args, env=env, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout

    out = install("--tool", "all")
    files = {"codex": ".codex/hooks.json", "gemini": ".gemini/settings.json", "cursor": ".cursor/hooks.json",
             "copilot": ".copilot/hooks/git-coord.json", "kiro": ".kiro/hooks/git-coord.json",
             "opencode": ".config/opencode/plugins/git-coord.js", "amp": ".config/amp/plugins/git-coord.js",
             "claude": ".claude/settings.json"}
    texts = {}
    for tool, rel in files.items():
        with open(os.path.join(home, rel), encoding="utf-8") as f:
            texts[tool] = f.read()
        assert "hook" in texts[tool] or tool == "claude", (tool, texts[tool])
    assert "/hooks" in out, "tells the user Codex needs its hooks trusted"
    # Where git-coord is already installed as the tool's plugin or extension, `install --tool all` skips that tool.
    os.makedirs(os.path.join(home, ".codex", "plugins", "cache", "git-coord"))
    os.makedirs(os.path.join(home, ".gemini", "extensions", "git-coord"))
    with open(os.path.join(home, ".copilot", "config.json"), "w") as f:
        f.write('// managed\n{"installedPlugins": [{"name": "git-coord", "version": "3.1.2"}]}\n')
    out = install("--tool", "all")
    assert "using the git-coord plugin in codex, gemini, copilot" in out and "cursor" in out.split("(")[0], out
    with open(os.path.join(home, ".agents", "skills", "git-coord", "SKILL.md"), encoding="utf-8") as f:
        skill = f.read()
    assert skill.startswith("---\nname: git-coord") and COORD.replace("\\", "/") in skill, "skill with the command"
    gem = json.loads(texts["gemini"])
    assert gem["theme"] == "dark" and "mine.sh" in texts["gemini"], "other settings kept"
    assert json.loads(texts["codex"])["hooks"]["PreToolUse"][0]["matcher"] == "apply_patch|Edit|Write"
    assert json.loads(texts["cursor"])["version"] == 1
    install("--tool", "all")
    for tool, rel in files.items():
        with open(os.path.join(home, rel), encoding="utf-8") as f:
            assert f.read() == texts[tool], f"re-running changes nothing: {tool}"
    sh(t, sys.executable, COORD, "uninstall", "--tool", "all", env=env)
    with open(os.path.join(home, ".gemini", "settings.json"), encoding="utf-8") as f:
        left = f.read()
    assert "mine.sh" in left and "hook gemini" not in left, left
    assert not os.path.exists(os.path.join(home, ".copilot", "hooks", "git-coord.json"))
    assert not os.path.exists(os.path.join(home, ".config", "amp", "plugins", "git-coord.js"))
    assert not os.path.exists(os.path.join(home, ".agents", "skills", "git-coord")), "skill removed too"



@test
def edit_claims_free_file(t):
    a, b = setup(t, "alpha", "beta")
    code, out = edit(a, "src/x.py")
    assert code == 0, out
    assert "- src/x.py |" in agent_file(a, "alpha")
    code, out = hook("tool-hook", a, tool_name="Edit")
    assert "src/x.py is now yours" in out, "told it's claimed: " + out
    Repo(b).fetch()
    code, out = edit(b, "src/x.py")
    assert code == 2 and "1st in line" in out and "held by alpha" in out, out
    assert "#" in agent_file(a, "beta").split("waiting:")[1].split("messages:")[0], "beta is in line"
    code, out = edit(b, "src/x.py")
    assert code == 2 and "already in line" in out, out
    assert cli(a, "release", "src/x.py")[0] == 0
    Repo(b).fetch()
    assert edit(b, "src/x.py")[0] == 0, "handed over"


@test
def sandboxed_command_explains(t):
    a, = setup(t, "alpha")
    if os.name == "nt":
        return
    gitdir = os.path.join(a, ".git")
    os.chmod(gitdir, 0o555)
    try:
        code, out = cli(a, "claim", "x.txt")
    finally:
        os.chmod(gitdir, 0o755)
    assert code == 1 and "sandbox" in out and "not a refusal" in out and "Traceback" not in out, out



@test
def agents_md_idempotent(t):
    a, = setup(t, "alpha")
    write(a, "AGENTS.md", "# Project rules\n\nUse tabs.\n")
    write(a, ".aider.conf.yml", "model: x\n")
    code, out = cli(a, "agents-md")
    assert code == 0, out
    with open(os.path.join(a, "AGENTS.md")) as f:
        text = f.read()
    assert text.startswith("# Project rules") and "<!-- git-coord:start -->" in text and "git coord claim" in text
    block = text.split("<!-- git-coord:start -->")[1].split("<!-- git-coord:end -->")[0]
    assert len(block.strip().splitlines()) <= 12, block
    assert cli(a, "agents-md")[0] == 0
    with open(os.path.join(a, "AGENTS.md")) as f:
        assert f.read() == text, "re-running changes nothing"
    with open(os.path.join(a, ".aider.conf.yml")) as f:
        assert "AGENTS.md" in f.read(), "Aider is pointed at it"
    code, out = sh(a, "git", "coord", "status", check=False).returncode, ""
    assert code == 0, "git coord works after init"


@test
def init_auto_unique(t):
    _, clone = new_remote(t, "r")
    a = clone("feat-login")
    env = dict(ENV, COORD_TOOL="codex")
    r = sh(a, sys.executable, COORD, "init", "--auto", env=env)
    assert "codex-feat-login" in r.stdout, r.stdout
    b = clone("other")
    os.rename(b, os.path.join(t, "x"))
    b = os.path.join(t, "y", "feat-login")
    os.makedirs(os.path.dirname(b))
    os.rename(os.path.join(t, "x"), b)
    r = sh(b, sys.executable, COORD, "init", "--auto", env=env)
    assert "codex-feat-login-2" in r.stdout, r.stdout


@test
def init_project_settings(t):
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    write(a, ".claude/settings.json", json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))
    code, out = cli(a, "init", "alpha", "--project")
    assert code == 0, out
    with open(os.path.join(a, ".claude", "settings.json")) as f:
        conf = json.load(f)
    assert conf["permissions"] == {"allow": ["Bash(ls)"]}, "kept"
    assert conf["enabledPlugins"]["git-coord@git-coord"] is True
    assert conf["extraKnownMarketplaces"]["git-coord"]["source"]["repo"] == "banitsriram/git-coord"


@test
def claim_absolute_and_subdir_paths(t):
    a, = setup(t, "alpha")
    assert cli(a, "claim", os.path.join(a, "src", "x.py"))[0] == 0
    os.makedirs(os.path.join(a, "lib"))
    r = sh(os.path.join(a, "lib"), "git", "coord", "claim", "y.py")
    f = agent_file(a, "alpha")
    assert "- src/x.py |" in f and "- lib/y.py |" in f, f


@test
def wrong_flag_one_line_usage(t):
    a, = setup(t, "alpha")
    code, out = cli(a, "claim", "x.txt", "--foo")
    lines = out.strip().splitlines()
    assert code == 2 and len(lines) == 1 and "Example:" in lines[0] and "claim" in lines[0], out



@test
def stress(t):
    """20 agents, 5 rounds of simultaneous claims and releases on 6 shared paths."""
    import random as rnd
    rnd.seed(7)
    _, clone = new_remote(t, "r")
    names = [f"a{i:02d}" for i in range(20)]
    clones = {n: clone(n) for n in names}
    join(clones[names[0]], names[0])
    for n in names[1:]:
        join(clones[n], n)
    paths = ["src/a.py", "src/b.py", "src/c.py", "docs", "pkg.json", "lib"]
    busy, ops, start = [], 0, time.time()

    def release(me, path):
        def change(st):
            a = st.agents[me]
            a.claims = [c for c in a.claims if c.path != path]
            a.waiting = [r for r in a.waiting if path not in r.paths]
        return change

    for _ in range(5):
        state = Repo(clones[names[0]]).load() if Repo(clones[names[0]]).fetch() else None
        jobs = []
        for n in names:
            p = rnd.choice(paths)
            mine = state and any(c.path == p for c in state.agents[n].claims)
            jobs.append((clones[n], n, release(n, p) if mine else claim_or_wait(n, p)))
        gate, errors = threading.Barrier(len(jobs)), []

        def go(c, me, change):
            try:
                repo = Repo(c)
                gate.wait()
                repo.transact(me, "stress", change, time.time())
            except Busy:
                busy.append(me)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=go, args=j) for j in jobs]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert not errors, errors
        ops += len(jobs)
        repo = Repo(clones[names[0]])
        repo.fetch()
        st = repo.load()
        held = [(n, c.path) for n, a in st.agents.items() for c in a.claims]
        for i, (n1, p1) in enumerate(held):
            for n2, p2 in held[i + 1:]:
                assert n1 == n2 or not overlaps(p1, p2), f"{n1} and {n2} both hold {p1} / {p2}"
    took = time.time() - start
    print(f"   stress: {ops} operations by 20 agents in {took:.1f}s, {len(busy)} busy")
    assert len(busy) <= ops * 0.02, f"{len(busy)} of {ops} operations gave up as busy"



@test
def trunk_handoff_needs_pull(t):
    """Found live: alpha pushes straight to main and finishes; beta, not pulled, must not edit the old version."""
    a, b = setup(t, "alpha", "beta")
    assert cli(a, "claim", "a.txt")[0] == 0
    commit(a, "a.txt", "alpha's version\n", "alpha: a")
    assert cli(a, "release", "a.txt")[0] == 0
    assert cli(a, "set", "paused")[0] == 0, "alpha's next transaction must not forget the finished work"
    assert cli(b, "claim", "a.txt")[0] == 0
    code, out = edit(b, "a.txt")
    assert code == 2 and "git merge origin/main" in out, out
    sh(b, "git", "pull", "-q")
    assert edit(b, "a.txt")[0] == 0



@test
def install_makes_git_coord_work_everywhere(t):
    home = os.path.join(t, "home")
    os.makedirs(home)
    gitconfig = os.path.join(home, ".gitconfig")
    env = dict(ENV, HOME=home, USERPROFILE=home, CLAUDE_CONFIG_DIR=os.path.join(home, ".claude"),
               GIT_CONFIG_GLOBAL=gitconfig)
    r = sh(t, sys.executable, COORD, "install", env=env)
    assert r.returncode == 0 and "git coord" in r.stdout, r.stdout
    os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
    with open(os.path.join(home, ".claude", "settings.json"), "w") as f:
        json.dump({"enabledPlugins": {"git-coord@git-coord": True}}, f)
    r = sh(t, sys.executable, COORD, "install", "--tool", "all", env=env)
    assert "using the git-coord plugin in Claude Code" in r.stdout and "coord.py" not in open(
        os.path.join(home, ".claude", "settings.json")).read(), "no second copy of the hooks next to the plugin"
    _, clone = new_remote(t, "r")
    a = clone("alpha")
    r = sh(a, "git", "coord", "init", "alpha", env=env, check=False)
    assert r.returncode == 0 and "You are alpha" in r.stdout, r.stdout + r.stderr
    with open(gitconfig, "a") as f:
        f.write('[alias]\n\tcoord = !echo mine\n')
    sh(t, sys.executable, COORD, "install", env=env)
    assert "echo mine" in open(gitconfig).read(), "someone else's alias is left alone"


if __name__ == "__main__":
    want = set(sys.argv[1:])
    for fn in TESTS:
        if want and fn.__name__ not in want:
            continue
        with tempfile.TemporaryDirectory() as t:
            fn(os.path.realpath(t))
        print(f"ok {fn.__name__}")
    print("ok")
