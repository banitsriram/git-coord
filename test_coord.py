#!/usr/bin/env python3
"""End-to-end test for git-coord v3 on throwaway remotes. Run: python3 test_coord.py"""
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
from gitcoord.model import Agent, Claim, Request, fmt_until, until_epoch  # noqa: E402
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


with tempfile.TemporaryDirectory() as t:
    t = os.path.realpath(t)
    remote, clone = new_remote(t, "r")
    a, b = clone("a"), clone("b")

    # --- Task 3: store and transactions ---
    head, branch = sh(a, "git", "rev-parse", "HEAD").stdout, sh(a, "git", "branch", "--show-current").stdout
    assert not Repo(a).active()
    join(a, "alpha")
    assert "refs/heads/coord" in sh(a, "git", "ls-remote", remote).stdout, "first transaction creates coord"
    assert "# alpha" in remote_file(a, "agents/alpha.md")
    assert Repo(a).active(), "local copy updated after push"
    assert sh(a, "git", "status", "--porcelain").stdout == "", "working tree untouched"
    assert (sh(a, "git", "rev-parse", "HEAD").stdout, sh(a, "git", "branch", "--show-current").stdout) == (head, branch)
    rb = Repo(b)
    assert not rb.active() and rb.fetch() and rb.active(), "a clone made earlier sees coord after a fetch"
    assert "alpha" in rb.load().agents
    join(b, "beta")

    for i in range(5):  # same moment, same path: exactly one holds it, the other waits
        def reset(s):
            for n in ("alpha", "beta"):
                s.agents[n].claims, s.agents[n].waiting = [], []
        Repo(a).transact("alpha", "reset", reset, time.time())
        jobs = [(a, "alpha", claim_or_wait("alpha", "src/x")), (b, "beta", claim_or_wait("beta", "src/x"))]
        race(*(jobs if i % 2 else jobs[::-1]))
        r = Repo(a)
        r.fetch()
        s = r.load()
        holding = [n for n in ("alpha", "beta") if s.agents[n].claims]
        waiting = [n for n in ("alpha", "beta") if s.agents[n].waiting]
        assert len(holding) == 1 and len(waiting) == 1 and holding != waiting, (holding, waiting)

    remote2, clone2 = new_remote(t, "r2")  # two agents create the coord branch at the same moment
    c1, c2 = clone2("c1"), clone2("c2")
    race((c1, "one", claim_or_wait("one", "x")), (c2, "two", claim_or_wait("two", "y")))
    r = Repo(c1)
    r.fetch()
    assert set(r.load().agents) == {"one", "two"}

    sh(c1, "git", "config", "remote.origin.pushurl", os.path.join(t, "missing.git"))
    start = time.time()
    try:
        Repo(c1).transact("one", "denied", lambda s: setattr(s.agents["one"], "note", "x"), time.time())
        raise AssertionError("push to a missing remote must fail")
    except PushError:
        assert time.time() - start < 5, "a real push failure stops at once"
    except Busy:
        raise AssertionError("a real push failure is not 'busy'")

    # --- Task 4: init, names per worktree, commit guard ---
    code, out = cli(a, "init", "alpha")
    assert code == 0, out
    assert cli(b, "init", "beta")[0] == 0
    assert remote_file(a, "agents/alpha.md").split("where: ")[1].split("\n")[0].endswith(a.replace("\\", "/"))
    with open(os.path.join(a, ".git", "hooks", "pre-commit"), encoding="utf-8") as f:
        assert "# git-coord guard" in f.read()
    a2 = os.path.join(t, "a2")
    sh(a, "git", "worktree", "add", "-q", a2, "-b", "side")
    assert cli(a2, "init", "gamma")[0] == 0
    assert (Repo(a).name, Repo(a2).name) == ("alpha", "gamma"), "every worktree is its own agent"
    c = clone("c")
    Repo(a).transact("alpha", "work", lambda s: setattr(s.agents["alpha"], "status", "working"), time.time())
    code, out = cli(c, "init", "alpha")
    assert code == 1 and "--takeover" in out, out
    assert cli(c, "init", "alpha", "--takeover")[0] == 0
    assert cli(a, "init", "alpha", "--takeover")[0] == 0  # back to a for the rest of the test
    assert cli(a, "init", "Bad Name")[0] == 1
    code, out = cli(t, "init", "delta")
    assert code == 1 and "not inside a git repo" in out, out
    d = clone("d")
    sh(d, "git", "config", "coord.agent", "zeta")
    assert Repo(d).name == "zeta", "v2 name still read"
    assert cli(d, "init", "zeta")[0] == 0
    with open(Repo(d).gitpath("coord-agent"), encoding="utf-8") as f:
        assert f.read().strip() == "zeta"

    # --- Task 5: claim, release, yield, tasks, status words, messages ---
    def st():
        r = Repo(a)
        r.fetch()
        return r.load()

    def held(s, n):
        return [c.path for c in s.agents[n].claims]

    for x in (a, b):
        assert cli(x, "set", "idle")[0] == 0
    s = st()
    assert not (held(s, "alpha") or held(s, "beta") or s.agents["alpha"].waiting or s.agents["beta"].waiting)
    code, out = cli(a, "claim", "src/auth", "README.md", "--for", "40m")
    assert code == 0, out
    s = st()
    assert held(s, "alpha") == ["src/auth", "README.md"] and s.agents["alpha"].status == "working"
    assert 38 * 60 < until_epoch(s.agents["alpha"].claims[0].until) - time.time() <= 41 * 60
    code, out = cli(b, "claim", "src/auth/login.py", "--for", "20m")
    assert code == 0 and "held by alpha" in out and "1st in line" in out, out
    assert len(st().agents["beta"].waiting) == 1
    assert cli(a, "release", "src/auth")[0] == 0
    s = st()
    assert held(s, "beta") == ["src/auth/login.py"] and held(s, "alpha") == ["README.md"], "handed over"

    code, out = cli(a, "task", "add", "Login API")
    assert code == 0 and "alpha-1" in out, out
    assert cli(a, "task", "add", "Hotfix", "--priority", "high")[0] == 0
    s = st()
    assert (s.tasks["alpha-1"].priority, s.tasks["alpha-2"].priority) == ("normal", "high")
    assert cli(b, "take")[0] == 0 and st().agents["beta"].task == "alpha-2", "take = most important ready"
    code, out = cli(a, "take", "alpha-2")
    assert code == 1 and "beta has it" in out, out
    assert cli(a, "task", "priority", "alpha-1", "low")[0] == 0 and st().tasks["alpha-1"].priority == "low"
    assert cli(a, "task", "priority", "alpha-1", "normal")[0] == 0

    assert cli(a, "take", "alpha-1", "--claim", "x")[0] == 0
    assert "x" in held(st(), "alpha") and st().agents["alpha"].task == "alpha-1"
    code, out = cli(b, "claim", "x")  # beta's task is high: alpha is asked to yield
    assert code == 0 and "held by alpha" in out, out
    assert [(h, w) for h, _, w, _ in yield_requests(st())] == [("alpha", "beta")]
    assert cli(a, "yield", "x")[0] == 0
    s = st()
    assert "x" in held(s, "beta") and "x" not in held(s, "alpha")
    assert s.agents["alpha"].waiting[0].paths == ["x"]
    assert s.agents["alpha"].waiting[0].seq == min(r.seq for ag in s.agents.values() for r in ag.waiting)

    assert cli(b, "done", "abc1234")[0] == 0
    s = st()
    assert s.tasks["alpha-2"].status == "done" and s.agents["beta"].done[-1].startswith("alpha-2 (abc1234)")
    assert held(s, "beta") == [] and "x" in held(s, "alpha"), "done releases and serves the line"

    assert cli(b, "claim", "y")[0] == 0
    assert cli(b, "set", "paused", "--note", "lunch")[0] == 0
    s = st()
    assert (s.agents["beta"].status, s.agents["beta"].note, held(s, "beta")) == ("paused", "lunch", ["y"])
    assert cli(b, "set", "idle")[0] == 0 and held(st(), "beta") == []

    def fill(s):
        s.agents["beta"].messages = [f"old {i}" for i in range(25)]
        s.agents["beta"].done = [f"t-{i}" for i in range(5)]
    Repo(b).transact("beta", "fill", fill, time.time())
    assert cli(b, "msg", "alpha-1 @alpha: hi")[0] == 0
    msgs = st().agents["beta"].messages
    assert len(msgs) == 20 and msgs[-1] == "alpha-1 @alpha: hi", msgs
    assert cli(b, "msg", "--clear")[0] == 0 and st().agents["beta"].messages == []
    assert cli(b, "task", "add", "Tiny")[0] == 0 and cli(b, "take", "beta-1")[0] == 0
    assert cli(b, "done")[0] == 0
    assert len(st().agents["beta"].done) == 5 and st().agents["beta"].done[-1] == "beta-1"

    assert cli(b, "claim", "z")[0] == 0
    assert cli(a, "release", "--from", "beta")[0] == 0
    assert held(st(), "beta") == [] and st().agents["beta"].waiting == []

    tip = sh(a, "git", "ls-remote", remote, "refs/heads/coord").stdout
    for bad in (["claim"], ["claim", "q", "--for", "abc"], ["task", "priority", "alpha-1", "urgent"]):
        code, out = cli(a, *bad)
        assert code == 2 and "Example:" in out, (bad, out)  # 3.1: one line with an example
    assert sh(a, "git", "ls-remote", remote, "refs/heads/coord").stdout == tip, "bad input pushes nothing"

    # --- Task 6: hooks, notices, status ---
    for x in (a, b):
        Repo(x).fetch()
    assert held(st(), "alpha") == ["README.md", "x"]
    assert edit(a, "README.md")[0] == 0
    code, err = edit(b, "README.md")
    assert code == 2 and "held by alpha" in err and "1st in line" in err, err  # 3.1: the edit joined the line
    assert cli(b, "release", "README.md")[0] == 0, "leave the line again"
    code, err = edit(b, "src/new.py")
    assert code == 0, "3.1: a free file is claimed on its first edit"
    assert cli(b, "release", "src/new.py")[0] == 0
    assert edit(a, "build/out.js")[0] == 0, "ignored files are free"
    icase = sh(a, "git", "config", "core.ignorecase", check=False).stdout.strip()
    sh(a, "git", "config", "core.ignorecase", "true")
    assert edit(a, "X/Sub.py")[0] == 0, "case-insensitive file system"
    sh(a, "git", "config", "core.ignorecase", icase or "false")
    remote3, clone3 = new_remote(t, "r3")
    e = clone3("e")
    assert edit(e, "src/x.py") == (0, ""), "not a git-coord repo"

    srv = socket.socket()  # a remote that never answers: hooks must not wait on it
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    conns = []

    def hold():
        try:
            conns.append(srv.accept())
        except OSError:  # closed before anyone connected: the hooks never tried, which is the point
            pass
    threading.Thread(target=hold, daemon=True).start()
    url = sh(a, "git", "remote", "get-url", "origin").stdout.strip()
    sh(a, "git", "remote", "set-url", "origin", f"http://127.0.0.1:{srv.getsockname()[1]}/r.git")
    open(Repo(a).gitpath("coord-fetched"), "w").close()  # fresh copy: no background fetch either
    start = time.time()
    edit(a, "README.md")
    sh(a, sys.executable, COORD, "pre-commit", check=False)
    assert time.time() - start < 4, f"hooks waited {time.time() - start:.1f}s on the network"
    sh(a, "git", "remote", "set-url", "origin", url)
    srv.close()

    write(b, "README.md", "beta was here")
    sh(b, "git", "add", "README.md")
    r = sh(b, "git", "commit", "-qm", "beta: sneaky", check=False)
    assert r.returncode != 0 and "held by alpha" in r.stderr, r.stderr
    sh(b, "git", "rm", "-q", "--cached", "README.md")
    os.remove(os.path.join(b, "README.md"))
    assert cli(b, "claim", "src/ui")[0] == 0
    write(b, "src/ui/café.tsx", "ok")
    sh(b, "git", "add", "src/ui/café.tsx")
    r = sh(b, "git", "commit", "-qm", "beta: add café", check=False)
    assert r.returncode == 0, "own claim, non-ASCII name: " + r.stderr
    sh(b, "git", "push", "-q", "origin", "HEAD")

    assert cli(b, "claim", "x/a.py")[0] == 0  # beta joins the line for alpha's x
    Repo(a).fetch()
    code, out = hook("prompt-hook", a)
    assert "beta is waiting" in out, out
    assert hook("prompt-hook", a)[1] == "", "each notice once"
    assert cli(a, "release", "x")[0] == 0
    Repo(b).fetch()
    out = hook("tool-hook", b)[1]
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "PostToolUse" and "x/a.py is now yours" in ctx["additionalContext"], ctx
    assert cli(a, "msg", "alpha-1 @beta: renamed User.name")[0] == 0
    Repo(b).fetch()
    assert "renamed User.name" in hook("tool-hook", b)[1]

    assert cli(a, "task", "add", "Urgent", "--priority", "high")[0] == 0  # yield request seen in status
    assert cli(b, "take", "alpha-3", "--claim", "README.md")[0] == 0
    code, out = cli(a, "status")
    assert code == 0 and "alpha (you)" in out and "beta" in out and "yield requested" in out, out
    assert "README.md" in out and "Ready" in out, out
    old = dict(ENV, GIT_COMMITTER_DATE=f"@{int(time.time()) - 3 * 3600} +0000")
    f = clone("f")  # every commit by omega is 3 hours old
    assert sh(f, sys.executable, COORD, "init", "omega", env=old).returncode == 0
    assert sh(f, sys.executable, COORD, "set", "working", env=old).returncode == 0
    out = cli(a, "status")[1]
    assert [x for x in out.splitlines() if x.strip().startswith("omega:") and "STALE" in x], out
    assert cli(a, "release", "README.md")[0] == 0 and cli(b, "set", "idle")[0] == 0

    write(e, ".coord/x.md", "# x\nstatus: idle\n")
    sh(e, "git", "add", ".coord")
    sh(e, "git", "commit", "-qm", "v2 layout")
    code, out = hook("session-hook", e)
    assert "migrate" in out, out
    code, out = hook("session-hook", a)
    assert code == 0 and "Agents:" in out and "alpha (you)" in out, out

    # --- Task 7: migrate from v2 ---
    remote4, clone4 = new_remote(t, "r4")
    g = clone4("g")
    write(g, ".coord/alpha.md", "# alpha\nstatus: working        # working | idle\ntask: alpha-1 Login API\nclaims:\n"
          "- src/auth/   # login\n- docs/*.md\ndone:\n- alpha-0 setup (abc1234)\nmessages:\n- alpha-1 @beta: hi\n")
    write(g, ".coord/beta.md", "# beta\nstatus: working\ntask:\nclaims:\n- src/auth/login.py\nmessages:\n")
    write(g, ".coord/tasks/alpha-1.md", "# alpha-1: Login API\nstatus: open\nblocked_by: alpha-0\nBuild the route.\n")
    sh(g, "git", "add", ".coord")
    sh(g, "git", "commit", "-qm", "v2 state")
    sh(g, "git", "push", "-q")
    sh(g, "git", "config", "coord.agent", "alpha")
    code, out = cli(g, "migrate")
    assert code == 0 and "git rm -r .coord" in out, out
    s = Repo(g).load()
    assert [c.path for c in s.agents["alpha"].claims] == ["src/auth", "docs/*.md"], s.agents["alpha"]
    assert s.agents["alpha"].task == "alpha-1" and s.agents["alpha"].messages == ["alpha-1 @beta: hi"]
    assert s.agents["beta"].claims == [] and s.agents["beta"].waiting[0].paths == ["src/auth/login.py"], \
        "a v2 overlap becomes a place in the line"
    task = s.tasks["alpha-1"]
    assert (task.title, task.blocked_by, task.body, task.priority) == ("Login API", ["alpha-0"], "Build the route.",
                                                                       "normal"), task
    with open(Repo(g).gitpath("coord-agent"), encoding="utf-8") as fh:
        assert fh.read().strip() == "alpha"
    code, out = cli(g, "migrate")
    assert code == 0 and "already migrated" in out, out

    # --- Task 8: doctor ---
    cfg = os.path.join(t, "claude-config")
    denv = dict(ENV, CLAUDE_CONFIG_DIR=cfg)
    assert sh(a, sys.executable, COORD, "install", env=denv).returncode == 0
    r = sh(a, sys.executable, COORD, "doctor", env=denv, check=False)
    assert r.returncode == 0 and "FIX:" not in r.stdout, r.stdout
    # A stale agent's place in line must not block anyone (omega's commits are all 3 hours old).
    def omega_waits(s):
        s.agents["omega"].waiting = [Request(next_seq(s), ["q"], 30)]
    Repo(a).transact("alpha", "omega waits", omega_waits, time.time())
    code, out = cli(a, "claim", "q")
    assert code == 0 and "q" in held(st(), "alpha"), out
    assert cli(a, "release", "q")[0] == 0

    # --- Plugin: hooks through the launcher, on every OS, even with an empty PATH ---
    launch = os.path.join(HERE, "hooks", "run-hook.cmd")
    with open(os.path.join(HERE, "hooks", "hooks.json"), encoding="utf-8") as fh:
        spec = json.load(fh)["hooks"]
    assert {e: [h["command"].split()[-1] for x in spec[e] for h in x["hooks"]] for e in spec} == {
        "PreToolUse": ["edit-hook", "shell-hook"], "SessionStart": ["session-hook"], "UserPromptSubmit": ["prompt-hook"],
        "PostToolUse": ["tool-hook"], "SessionEnd": ["session-end-hook"],  # Claude Code, Codex, Copilot
        "BeforeTool": ["pre", "pre-shell"], "AfterTool": ["post"], "BeforeAgent": ["prompt"]}, spec  # Gemini CLI's own events
    assert cli(a, "claim", "plug.txt")[0] == 0
    Repo(b).fetch()
    bash = shutil.which("bash")
    ways = [([bash, launch], ENV)]
    if os.name == "nt":
        ways.append((["cmd", "/c", launch], ENV))
    else:
        ways.append(([bash, launch], dict(ENV, PATH="/nonexistent", HOME=os.path.join(t, "home"))))
    for argv, env in ways:
        for who, want in ((a, 0), (b, 2)):
            r = subprocess.run(argv + ["edit-hook"], capture_output=True, text=True, env=env, timeout=60,
                               input=json.dumps({"cwd": who, "tool_input": {"file_path": os.path.join(who, "plug.txt")}}))
            assert r.returncode == want, (argv, env.get("PATH"), who, r.returncode, r.stdout, r.stderr)
    assert cli(a, "release", "plug.txt")[0] == 0

    # The guard survives git-coord moving (a plugin update): it warns instead of blocking, and refreshes itself.
    guard = os.path.join(a, ".git", "coord-guard")  # the guard body; the hook file only calls it
    with open(guard, encoding="utf-8") as fh:
        text = fh.read()
    with open(guard, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text.replace(COORD.replace("\\", "/"), "/moved/away/coord.py"))
    write(a, "notes.txt", "x")
    sh(a, "git", "add", "notes.txt")
    r = sh(a, "git", "commit", "-qm", "alpha: notes", check=False)
    assert r.returncode == 0 and "init" in r.stderr, r.stderr
    hook("session-hook", a)
    with open(guard, encoding="utf-8") as fh:
        assert COORD.replace("\\", "/") in fh.read(), "session start refreshed the guard"

    # uninstall removes only our hooks; doctor spots hooks installed twice (plugin + settings).
    r = sh(a, sys.executable, COORD, "doctor", env=denv, check=False)
    with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as fh:
        conf = json.load(fh)
    conf["enabledPlugins"] = {"git-coord@git-coord": True}
    conf["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "echo mine"}]}]
    with open(os.path.join(cfg, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump(conf, fh)
    r = sh(a, sys.executable, COORD, "doctor", env=denv, check=False)
    assert r.returncode == 1 and "uninstall" in r.stdout, r.stdout
    assert sh(a, sys.executable, COORD, "uninstall", env=denv).returncode == 0
    with open(os.path.join(cfg, "settings.json"), encoding="utf-8") as fh:
        saved = fh.read()
    assert "coord.py" not in saved and "echo mine" in saved and "enabledPlugins" in saved, saved
    assert sh(a, sys.executable, COORD, "doctor", env=denv, check=False).returncode == 0
    assert sh(a, sys.executable, COORD, "install", env=denv).returncode == 0

    os.remove(os.path.join(a, ".git", "hooks", "pre-commit"))
    r = sh(a, sys.executable, COORD, "doctor", env=denv, check=False)
    assert r.returncode == 1 and [x for x in r.stdout.splitlines() if x.startswith("FIX:") and "init" in x], r.stdout
    assert cli(a, "init", "alpha")[0] == 0


# install: adds all four hooks, keeps other settings, upgrades old entries, is safe to re-run.
with tempfile.TemporaryDirectory() as cfg:
    env = dict(ENV, CLAUDE_CONFIG_DIR=cfg)
    path = os.path.join(cfg, "settings.json")

    def install():
        return subprocess.run([sys.executable, COORD, "install"], capture_output=True, text=True, env=env)

    def commands(event):
        with open(path, encoding="utf-8") as f:
            return [h["command"] for e in json.load(f)["hooks"].get(event, []) for h in e["hooks"]]

    assert install().returncode == 0, "no settings file yet"
    for event, mode in (("PreToolUse", "edit"), ("SessionStart", "session"),
                        ("UserPromptSubmit", "prompt"), ("PostToolUse", "tool")):
        assert len(commands(event)) == 1 and commands(event)[0].endswith(f"coord.py\" {mode}-hook"), commands(event)

    with open(path, "w", encoding="utf-8") as f:
        json.dump({"model": "opus", "hooks": {
            "PreToolUse": [{"matcher": "Edit", "hooks": [
                {"type": "command", "command": "python3 ~/.claude/skills/git-coord/check_claims.py"}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": "bash mine.sh"}]},
                             {"hooks": [{"type": "command", "command": "python3 ~/x/coord.py session-hook"}]}],
        }}, f)
    assert install().returncode == 0
    with open(path, encoding="utf-8") as f:
        saved = f.read()
    assert json.loads(saved)["model"] == "opus", "other settings kept"
    assert "check_claims" not in saved and len(commands("PreToolUse")) == 1, saved
    assert "bash mine.sh" in commands("SessionStart") and len(commands("SessionStart")) == 2, saved
    assert os.path.exists(path + ".bak-git-coord"), "backup made"
    r = install()
    assert "already installed" in r.stdout, r.stdout
    with open(path, encoding="utf-8") as f:
        assert f.read() == saved, "re-run changes nothing"

    with open(path, "w", encoding="utf-8") as f:
        f.write("{not json")
    r = install()
    with open(path, encoding="utf-8") as f:
        assert r.returncode == 1 and f.read() == "{not json", "bad settings left alone"

print("ok")
