"""The coord branch in git: fetch it, read it, and change it with compare-and-swap commits.

Nothing here touches the user's working tree, index or current branch."""
import copy
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time

from .line import schedule
from .model import Agent, State, parse_agent, parse_task, render_agent, render_task

WINDOWS = os.name == "nt"
BRANCH = "coord"
FETCH_EVERY = 30  # seconds: hooks start a background fetch when their copy is older than this
TRIES = 10
RETRY_FOR = 300  # seconds a command keeps retrying when others keep publishing first (slow git: Windows)
FORMAT = 2  # of the files on the coord branch; a client refuses to write a newer one
COORD_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "coord.py")
TEXT = dict(text=True, encoding="utf-8", errors="replace")  # git speaks UTF-8; Windows' default codepage doesn't
# No terminal in hooks: a password or credential-manager prompt would wait forever, so fail fast instead.
QUIET = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
GIT = ["git", "-c", "core.quotePath=false"]  # print non-ASCII paths as-is, not as "caf\303\251"
# Own process group, no console window: a background fetch can outlive us and a stuck one can be killed whole.
DETACH = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
          if WINDOWS else {"start_new_session": True})
REJECTED = re.compile(r"rejected|non-fast-forward|fetch first|stale info|cannot lock ref|failed to update ref")


class Busy(Exception):
    """Others kept pushing first."""


class TooNew(Exception):
    """The coord branch was written by a newer git-coord: writing would lose what it knows."""


class PushError(Exception):
    """The remote refused the push for a reason other than a race."""


def run_killable(cmd, cwd, timeout, env=QUIET):
    """Run cmd; past the timeout kill it with all its children (git-remote-https, ssh). (code, stderr) or (None, '')."""
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE, env=env, **DETACH)
    try:
        _, err = p.communicate(timeout=timeout)
        return p.returncode, err.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:  # left alive they linger and, on Windows, lock the repo folder
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return None, ""


def git_at(cwd, *args, input=None, env=None):
    try:
        r = subprocess.run([*GIT, *args], cwd=cwd, capture_output=True, input=input, env=env, **TEXT)
    except FileNotFoundError:  # no git on PATH: behave as "not a git-coord repo" rather than crash every hook
        return None
    return r.stdout.strip() if r.returncode == 0 else None


class Repo:
    def __init__(self, cwd):
        self.root = self.remote = None
        top = git_at(cwd, "rev-parse", "--show-toplevel") if cwd and os.path.isdir(cwd) else None
        if not top:
            return
        self.root = os.path.realpath(top)
        branch = self.git("branch", "--show-current")
        remotes = (self.git("remote") or "").split()
        self.code_remote = ((branch and self.git("config", f"branch.{branch}.remote"))
                            or ("origin" if "origin" in remotes else (remotes[0] if remotes else None)))
        # coord.remote puts coordination on another remote (private, or one you can push to), or keeps it in
        # this clone ("local", the default with no remotes): worktrees of one clone share its branches.
        self.remote = self.git("config", "coord.remote") or self.code_remote or "local"
        self.local = self.remote == "local"
        self.icase = self.git("config", "--bool", "core.ignorecase") == "true"  # Mac and Windows default

    @property
    def ref(self):
        return f"refs/heads/{BRANCH}" if self.local else f"refs/remotes/{self.remote}/{BRANCH}"

    @property
    def work_refs(self):
        """Where other agents' work commits are: remote branches, or this clone's branches in local mode."""
        return "--branches" if self.local else "--remotes"

    def git(self, *args, **kw):
        return git_at(self.root, *args, **kw)

    def ok(self, *args):
        return subprocess.run([*GIT, *args], cwd=self.root, capture_output=True).returncode == 0

    def gitpath(self, name):
        """A file in this worktree's own git dir (names like coord-agent are per worktree)."""
        return os.path.join(self.root, self.git("rev-parse", "--git-path", name) or os.path.join(".git", name))

    # --- who am I ---
    @property
    def name(self):
        if os.environ.get("COORD_AGENT"):
            return os.environ["COORD_AGENT"]
        try:
            with open(self.gitpath("coord-agent"), encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return self.git("config", "coord.agent")  # v2 kept it in the shared config

    def set_name(self, name):
        with open(self.gitpath("coord-agent"), "w", encoding="utf-8", newline="\n") as f:
            f.write(name + "\n")

    # --- state ---
    def active(self):
        return bool(self.root and self.remote and self.ok("rev-parse", "-q", "--verify", self.ref))

    def legacy(self):
        """A v2 repo: .coord/ on HEAD and no coord branch."""
        return bool(self.root) and not self.active() and bool(self.git("ls-tree", "--name-only", "HEAD", ".coord/"))

    def _stamp(self):
        return self.gitpath("coord-fetched")

    def copy_age(self):
        try:
            return time.time() - os.path.getmtime(self._stamp())
        except OSError:
            return float("inf")

    def fetch(self, timeout=20):
        if self.local:
            return bool(self.root)  # nothing to fetch: every worktree reads the same branch
        if not (self.root and self.remote):
            return False
        open(self._stamp(), "w").close()
        code, _ = run_killable([*GIT, "fetch", "-q", self.remote, f"+refs/heads/{BRANCH}:{self.ref}"],
                               self.root, timeout)
        return code == 0

    def bg_fetch(self):
        """Refresh the local copy in the background, at most every FETCH_EVERY seconds. Never waits."""
        if self.root and not self.local and self.copy_age() > FETCH_EVERY:
            open(self._stamp(), "w").close()
            self.detached("bg-fetch")

    def detached(self, command):
        """Run coord.py <command> <root> in the background, outliving this process; never waits for it."""
        subprocess.Popen([sys.executable, COORD_PY, command, self.root], cwd=self.root, env=QUIET,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **DETACH)

    def _read(self, ref, paths):
        """{path: text} for paths at ref, in one git process."""
        if not paths:
            return {}
        r = subprocess.run([*GIT, "cat-file", "--batch"], cwd=self.root, capture_output=True,
                           input="".join(f"{ref}:{p}\n" for p in paths).encode())
        out, data, i = {}, r.stdout, 0
        for p in paths:
            nl = data.index(b"\n", i)
            head = data[i:nl].split()
            i = nl + 1
            if len(head) == 3 and head[1] == b"blob":
                size = int(head[2])
                out[p] = data[i:i + size].decode("utf-8", "replace")
                i += size + 1
        return out

    def load(self, ref=None):
        ref = ref or self.ref
        s = State()
        if not self.ok("rev-parse", "-q", "--verify", ref):
            return s
        paths = [p for p in (self.git("ls-tree", "-r", "--name-only", ref) or "").splitlines()
                 if p.endswith(".md") and p.count("/") == 1 and p.split("/")[0] in ("agents", "tasks")]
        for p, text in self._read(ref, paths).items():
            kind, base = p.split("/")[0], p.split("/")[1][:-3]
            if kind == "agents":
                s.agents[base] = parse_agent(base, text)
            else:
                s.tasks[base] = parse_task(base, text)
        for args, pat in ((["log", "-n", "200", "--format=%ct %s", ref], r"coord\(([a-z0-9-]+)\):"),
                          (["log", "-n", "200", "--format=%ct %s", self.work_refs], r"([a-z0-9][a-z0-9-]*): ")):
            for line in (self.git(*args) or "").splitlines():
                ct, _, subject = line.partition(" ")
                m = re.match(pat, subject)
                if m and m.group(1) in s.agents:
                    s.activity[m.group(1)] = max(s.activity.get(m.group(1), 0), int(ct))
        return s

    # --- change ---
    def transact(self, me, action, change, now, tries=TRIES, timeout=20, budget=RETRY_FOR):
        """Fetch, apply change(state) and the scheduler, commit onto the tip, push without force; retry on a race,
        at least tries times and for up to budget seconds (slow machines in a burst need time, not attempts).

        Returns (committed state, grants). Raises Busy or PushError."""
        started, attempt, told = time.monotonic(), -1, False
        while True:
            attempt += 1
            waited = time.monotonic() - started
            if attempt >= tries and waited > budget:
                break
            if budget and waited > 10 and not told:
                sys.stderr.write("git-coord: other agents are publishing at the same moment; still trying...\n")
                told = True
            self.fetch(timeout)
            tip = self.git("rev-parse", "-q", "--verify", self.ref)
            fmt = (self._read(tip, ["format"]).get("format", "1") if tip else "1").strip()
            if fmt.isdigit() and int(fmt) > FORMAT:
                raise TooNew(f"update git-coord: this coord branch uses format {fmt}, and this copy knows {FORMAT}")
            before = self.load(tip) if tip else State()
            state = copy.deepcopy(before)
            state.activity[me] = now  # I'm active right now
            change(state)
            grants = schedule(state, now)
            files = _render(state)
            old = _render(before)
            if fmt != str(FORMAT):
                old.pop("format")  # so the first write from this version adds the marker
            changed = {p: t for p, t in files.items() if old.get(p) != t}
            removed = [p for p in old if p not in files]
            if not changed and not removed:
                return state, grants
            commit = self._commit(tip, changed, removed, f"coord({me}): {action}")
            if self.local:  # compare-and-swap on the shared branch: fails if anyone moved it since tip
                if self.ok("update-ref", self.ref, commit, tip or "0" * 40):
                    return state, grants
            else:
                code, err = run_killable([*GIT, "push", "-q", self.remote, f"{commit}:refs/heads/{BRANCH}"],
                                         self.root, timeout + 10)
                if code == 0:
                    self.git("update-ref", self.ref, commit)
                    return state, grants
                if code is not None and not REJECTED.search(err):
                    raise PushError(err.strip() or f"git push exited with {code}")
            time.sleep(min(3.0, 0.1 * 2 ** attempt) * random.uniform(0.5, 1.5))
        raise Busy("others kept publishing first: run the command again")

    def _commit(self, tip, changed, removed, message):
        # A private index per transaction: two commands in one worktree may be writing at the same moment.
        index = self.gitpath(f"coord-index-{os.getpid()}-{threading.get_ident()}")
        env = dict(QUIET, GIT_INDEX_FILE=index)
        try:
            self.git("read-tree", tip, env=env) if tip else self.git("read-tree", "--empty", env=env)
            for p, text in changed.items():
                sha = self.git("hash-object", "-w", "--stdin", input=text, env=env)
                if not sha:
                    raise OSError(13, "git can't write to its object store (read-only .git?)", self.root)
                self.git("update-index", "--add", "--cacheinfo", f"100644,{sha},{p}", env=env)
            for p in removed:
                self.git("update-index", "--force-remove", p, env=env)
            tree = self.git("write-tree", env=env)
            commit = tree and self.git("commit-tree", tree, *(["-p", tip] if tip else []), "-m", message, env=env)
            if not commit:
                raise OSError(13, "git can't write to its object store (read-only .git?)", self.root)
            return commit
        finally:
            try:
                os.remove(index)
            except OSError:
                pass


def _render(state):
    out = {"format": f"{FORMAT}\n"}
    out.update({f"agents/{n}.md": render_agent(a) for n, a in state.agents.items()})
    out.update({f"tasks/{i}.md": render_task(t) for i, t in state.tasks.items()})
    return out
