import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "git-coord"))
from gitcoord.line import pace  # noqa: E402
from gitcoord.model import Agent, Claim, Request, State, fmt_until  # noqa: E402
from gitcoord.notices import heads_up, notices, unseen  # noqa: E402

NOW = 1_800_000_000


class Pace(unittest.TestCase):
    def test_pace_median(self):
        self.assertIsNone(pace(Agent("a", timings=["40 60"])), "one task isn't a track record")
        self.assertEqual(pace(Agent("a", timings=["40 60", "10 20", "30 30"])), 1.5)

    def test_heads_up_scaled(self):
        s = State()
        s.agents["alpha"] = Agent("alpha", status="working", timings=["20 40", "30 60"],
                                  claims=[Claim("a.txt", fmt_until(NOW + 600), est=20, since=NOW - 600)])
        s.agents["beta"] = Agent("beta", status="working", waiting=[Request(1, ["a.txt"], 30)])
        s.activity = {"alpha": NOW, "beta": NOW}
        text = heads_up(s, "beta", s.agents["beta"].waiting[0], NOW)
        self.assertIn("alpha has had it 10 min", text)  # facts, not the estimate
        self.assertIn("alpha's tasks usually take about 50 min", text)  # median of 40 and 60
        self.assertNotIn("min left", text)

    def test_heads_up_one_task_is_enough(self):
        s = State()
        s.agents["alpha"] = Agent("alpha", status="working", timings=["15 2"],
                                  claims=[Claim("a.txt", fmt_until(NOW + 900), est=15, since=NOW - 60)])
        s.agents["beta"] = Agent("beta", status="working", waiting=[Request(1, ["a.txt"], 30)])
        s.activity = {"alpha": NOW, "beta": NOW}
        text = heads_up(s, "beta", s.agents["beta"].waiting[0], NOW)
        self.assertIn("alpha has had it 1 min; alpha's tasks usually take about 2 min", text)

    def test_deadlock_names_what_to_yield(self):
        s = State()
        s.agents["alpha"] = Agent("alpha", status="working", claims=[Claim("a.txt", fmt_until(NOW + 600))],
                                  waiting=[Request(1, ["b.txt"], 30)])
        s.agents["beta"] = Agent("beta", status="working", claims=[Claim("b.txt", fmt_until(NOW + 600)),
                                                                     Claim("c.txt", fmt_until(NOW + 600))],
                                 waiting=[Request(2, ["a.txt"], 30)])
        s.activity = {"alpha": NOW, "beta": NOW}
        text = next(x for _, x in notices(s, "beta", NOW) if x.startswith("deadlock"))
        self.assertTrue(text.endswith("coord.py yield b.txt"), "only what alpha needs, not c.txt too: " + text)

    def test_overrun_notice_once_per_extension(self):
        s = State()
        s.agents["alpha"] = Agent("alpha", status="working", claims=[Claim("a.txt", fmt_until(NOW - 1200))])
        s.activity = {"alpha": NOW}
        with tempfile.TemporaryDirectory() as t:
            seen = os.path.join(t, "seen")
            self.assertEqual(len([x for x in unseen(seen, notices(s, "alpha", NOW)) if "estimate" in x]), 1)
            self.assertEqual([x for x in unseen(seen, notices(s, "alpha", NOW)) if "estimate" in x], [])
            s.agents["alpha"].claims[0].until = fmt_until(NOW - 700)  # extended, and past again
            self.assertEqual(len([x for x in unseen(seen, notices(s, "alpha", NOW)) if "estimate" in x]), 1)


if __name__ == "__main__":
    unittest.main()
