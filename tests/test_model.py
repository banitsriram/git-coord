import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "git-coord"))
from gitcoord.model import (Agent, Claim, Landed, Request, Task, covers, fmt_until, norm_claim, overlaps,  # noqa: E402
                            parse_agent, parse_duration, parse_task, render_agent, render_task, until_epoch)


class Model(unittest.TestCase):
    def test_agent_round_trip(self):
        a = Agent("alpha", status="working", task="alpha-3", note="wiring the login form",
                  where="laptop:/home/dev/app", claims=[Claim("src/auth", "2026-11-29T14:30Z", "alpha-3")],
                  waiting=[Request(12, ["src/types.ts", "src/api"], 30, "alpha-3")],
                  messages=["alpha-3 @beta: renamed User.name -> displayName"], done=["alpha-2 (a1b2c3d)"])
        text = render_agent(a)
        self.assertIn("- src/auth | until 2026-11-29T14:30Z | task alpha-3\n", text)
        self.assertIn("- #12 | src/types.ts, src/api | for 30m | task alpha-3\n", text)
        self.assertTrue(text.startswith("# alpha\n"))
        self.assertEqual(parse_agent("alpha", text), a)

    def test_newlines_cannot_forge_lines(self):
        a = Agent("alpha", note="x\nclaims:\n- src/", messages=["hi\nclaims:\n- docs/"])
        back = parse_agent("alpha", render_agent(a))
        self.assertEqual(back.claims, [])
        self.assertEqual((back.note, back.messages), ("x claims: - src/", ["hi claims: - docs/"]))
        t = parse_task("a-1", render_task(Task("a-1", "two\nstatus: done")))
        self.assertEqual((t.title, t.status), ("two status: done", "open"))

    def test_landed_and_after_round_trip(self):
        a = Agent("alpha", claims=[Claim("a.txt", "2026-11-29T14:30Z", "", after="abc123", on="origin/feat")],
                  landed=[Landed("src/auth", "abc123", "origin/feat", 1800000000)])
        text = render_agent(a)
        self.assertIn("- a.txt | until 2026-11-29T14:30Z | after abc123 on origin/feat\n", text)
        self.assertIn("landed:\n- src/auth | abc123 | origin/feat | 1800000000\n", text)
        self.assertEqual(parse_agent("alpha", text), a)

    def test_agent_empty_lists(self):
        a = Agent("beta")
        self.assertEqual(parse_agent("beta", render_agent(a)), a)

    def test_task_round_trip(self):
        t = Task("alpha-4", "Add logout button", priority="high", blocked_by=["alpha-3"], body="Body.")
        self.assertEqual(parse_task("alpha-4", render_task(t)), t)
        self.assertEqual(parse_task("alpha-5", "# alpha-5: X\nstatus: open\n").priority, "normal")

    def test_durations(self):
        self.assertEqual(parse_duration("40m"), 40)
        self.assertEqual(parse_duration("2h"), 120)
        self.assertEqual(parse_duration("1h30m"), 90)
        for bad in ("abc", "0m", ""):  # a bare number is minutes since 3.1
            with self.assertRaises(ValueError):
                parse_duration(bad)
        t = time.time()
        self.assertLess(abs(until_epoch(fmt_until(t)) - t), 60)

    def test_duration_forms(self):
        for text, minutes in (("40", 40), ("40 min", 40), ("40mins", 40), ("1 hour", 60), ("1h 30m", 90),
                              ("2h", 120), ("1h30m", 90), ("90 minutes", 90), ("2 hrs", 120)):
            self.assertEqual(parse_duration(text), minutes, text)
        for bad in ("abc", "0", "", "-5"):
            with self.assertRaises(ValueError):
                parse_duration(bad)

    def test_norm_claim(self):
        self.assertEqual(norm_claim("src\\auth\\"), "src/auth")
        self.assertEqual(norm_claim("./README.md"), "README.md")
        self.assertEqual(norm_claim("/docs/x/"), "docs/x")
        self.assertEqual(norm_claim("src/ui/   # ui work"), "src/ui")

    def test_overlap(self):
        for a, b in (("src", "src/a.py"), ("src/a.py", "src"), ("src/Auth", "src/auth"),
                     ("docs/*.md", "docs/a.md"), ("docs/*.md", "docs"), ("notes/café", "notes/café/x")):
            self.assertTrue(overlaps(a, b), (a, b))
        for a, b in (("src/auth", "src/authz.py"), ("docs/*.md", "src/a.md")):
            self.assertFalse(overlaps(a, b), (a, b))

    def test_symbol_overlaps(self):
        self.assertFalse(overlaps("a.ts#f", "a.ts#g"), "different functions")
        self.assertTrue(overlaps("a.ts#f", "a.ts"), "the whole file")
        self.assertTrue(overlaps("a.ts#C", "a.ts#C.m"), "a class and its method")
        self.assertTrue(overlaps("src", "src/a.ts#f"), "the folder")
        self.assertFalse(overlaps("a.ts#C", "a.ts#Cx"), "a name that only starts the same")
        self.assertFalse(overlaps("b.ts#f", "a.ts#f"), "another file")
        self.assertFalse(covers("a.ts#f", "a.ts", False), "a symbol claim doesn't cover the whole file")

    def test_covers(self):
        self.assertTrue(covers("src", "SRC/a.py", True))
        self.assertFalse(covers("src", "SRC/a.py", False))
        self.assertTrue(covers("docs/*.md", "docs/a.md", False))


if __name__ == "__main__":
    unittest.main()
