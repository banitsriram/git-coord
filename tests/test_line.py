import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "git-coord"))
from gitcoord.line import deadlocks, overruns, ready_tasks, schedule, stale, yield_requests  # noqa: E402
from gitcoord.model import Agent, Claim, Landed, Request, State, Task, fmt_until  # noqa: E402

NOW = 1_800_000_000
LATER = fmt_until(NOW + 3600)


def state(*agents, tasks=()):
    s = State()
    for a in agents:
        s.agents[a.name] = a
        s.activity[a.name] = NOW - 60
    for t in tasks:
        s.tasks[t.id] = t
    return s


def agent(name, holds=(), waits=(), task="", status="working"):
    return Agent(name, status=status, task=task, claims=[Claim(p, LATER, task) for p in holds],
                 waiting=list(waits))


def held(s, name):
    return [c.path for c in s.agents[name].claims]


class Line(unittest.TestCase):
    def test_grant_free(self):
        s = state(agent("beta", waits=[Request(1, ["src/ui"], 30)]))
        grants = schedule(s, NOW)
        self.assertEqual([g[0] for g in grants], ["beta"])
        self.assertEqual(s.agents["beta"].claims, [Claim("src/ui", fmt_until(NOW + 30 * 60), "", est=30, since=NOW)])
        self.assertEqual(s.agents["beta"].waiting, [])

    def test_held_not_granted(self):
        s = state(agent("alpha", holds=["src/auth"]), agent("beta", waits=[Request(1, ["src/auth/login.py"], 30)]))
        self.assertEqual(schedule(s, NOW), [])
        self.assertEqual(held(s, "beta"), [])

    def test_handoff(self):
        s = state(agent("alpha", holds=["src/auth"]), agent("beta", waits=[Request(1, ["src/auth/login.py"], 30)]))
        s.agents["alpha"].claims = []
        self.assertEqual([g[0] for g in schedule(s, NOW)], ["beta"])
        self.assertEqual(held(s, "beta"), ["src/auth/login.py"])

    def test_schedule_copies_after(self):
        a = agent("a")
        a.landed = [Landed("src", "abc123", "origin/feat", NOW)]
        b = agent("b", waits=[Request(1, ["src/x.py"], 30)])
        s = state(a, b)
        schedule(s, NOW)
        self.assertEqual([(c.path, c.after, c.on) for c in s.agents["b"].claims], [("src/x.py", "abc123", "origin/feat")])

    def test_order_importance_then_seq(self):
        tasks = [Task("t-n", "n"), Task("t-h", "h", priority="high")]
        s = state(agent("alpha", holds=["x"]), agent("beta", task="t-n", waits=[Request(1, ["x"], 30, "t-n")]),
                  agent("gamma", task="t-h", waits=[Request(2, ["x"], 30, "t-h")]), tasks=tasks)
        s.agents["alpha"].claims = []
        schedule(s, NOW)
        self.assertEqual(held(s, "gamma"), ["x"])
        self.assertEqual(held(s, "beta"), [])
        self.assertEqual(len(s.agents["beta"].waiting), 1)

    def test_strict_line(self):
        s = state(agent("delta", holds=["y"]), agent("beta", waits=[Request(1, ["x", "y"], 30)]),
                  agent("gamma", waits=[Request(2, ["x"], 30)]))
        self.assertEqual(schedule(s, NOW), [])
        self.assertEqual(held(s, "gamma"), [])

    def test_skips_unavailable(self):
        for status, age in (("paused", 60), ("idle", 60), ("working", 3 * 3600)):
            s = state(agent("beta", status=status, waits=[Request(1, ["x"], 30)]),
                      agent("gamma", waits=[Request(2, ["x"], 30)]))
            s.activity["beta"] = NOW - age
            schedule(s, NOW)
            self.assertEqual(held(s, "gamma"), ["x"], status)
            self.assertEqual(held(s, "beta"), [], status)

    def test_yield_request(self):
        tasks = [Task("t-n", "n"), Task("t-h", "h", priority="high")]
        s = state(agent("alpha", holds=["x"], task="t-n"),
                  agent("gamma", task="t-h", waits=[Request(2, ["x/a.py"], 30, "t-h")]), tasks=tasks)
        (holder, claim, waiter, req), = yield_requests(s)
        self.assertEqual((holder, claim.path, waiter, req.seq), ("alpha", "x", "gamma", 2))
        tasks[1].priority = "normal"
        self.assertEqual(yield_requests(s), [])

    def test_deadlock(self):
        s = state(agent("alpha", holds=["a"], waits=[Request(5, ["b"], 30)]),
                  agent("beta", holds=["b"], waits=[Request(6, ["a"], 30)]))
        (cycle, victim), = deadlocks(s)
        self.assertEqual(sorted(cycle), ["alpha", "beta"])
        self.assertEqual(victim, "beta")

    def test_stale_after_overrun(self):
        a = Agent("a", status="working", claims=[Claim("x", fmt_until(NOW - 31 * 60))])
        s = state(a)
        s.activity["a"] = NOW - 31 * 60
        self.assertTrue(stale(s, "a", NOW), "overran by 30+ min and quiet for 30+ min")
        s.activity["a"] = NOW - 10 * 60
        self.assertFalse(stale(s, "a", NOW), "still active")

    def test_overrun(self):
        s = state(Agent("alpha", status="working", claims=[Claim("a", fmt_until(NOW - 11 * 60)),
                                                           Claim("b", fmt_until(NOW - 9 * 60))]))
        self.assertEqual([(n, c.path) for n, c in overruns(s, NOW)], [("alpha", "a")])

    def test_ready_tasks(self):
        tasks = [Task("a-1", "done", status="done"), Task("a-2", "blocked", blocked_by=["a-4"]),
                 Task("a-3", "taken"), Task("a-4", "normal"), Task("a-5", "high", priority="high"),
                 Task("a-6", "unblocked", blocked_by=["a-1"])]
        s = state(agent("beta", task="a-3"), tasks=tasks)
        s.activity["beta"] = NOW - 60
        self.assertEqual([t.id for t in ready_tasks(s, NOW)], ["a-5", "a-4", "a-6"])
        s.agents["beta"].status = "paused"
        self.assertIn("a-3", [t.id for t in ready_tasks(s, NOW)], "paused with nothing held: nobody works on it")
        s.agents["beta"].status, s.activity["beta"] = "working", NOW - 3 * 3600
        self.assertIn("a-3", [t.id for t in ready_tasks(s, NOW)], "quiet for hours: probably crashed")


if __name__ == "__main__":
    unittest.main()
