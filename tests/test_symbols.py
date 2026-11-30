import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "git-coord"))
from gitcoord.symbols import chain, changed_lines, symbols  # noqa: E402

PY = '''import os

class Auth:
    def login(self, u):
        return u

    def logout(self):
        pass


def helper(x):
    if x:
        return 1
    return 2
'''

TS = '''import { x } from "y";

export class Auth {
  async login(user: User): Promise<void> {
    if (user) { return; }
  }

  logout() {
    const s = "}";
  }
}

export function helper(a: number) {
  return a;
}

export const arrow = (a: number) => {
  return a + 1;
};
'''

GO = '''package main

type Server struct {
	port int
}

func (s *Server) Start() error {
	if s.port == 0 {
		return nil
	}
	return nil
}

func helper() {
}
'''

RUST = '''use std::io;

pub struct Conn {
    fd: i32,
}

impl Conn {
    pub fn open(&self) -> i32 {
        let s = "{";
        self.fd
    }
}

fn helper<'a>(x: &'a str) -> &'a str {
    x
}
'''

JAVA = '''package x;

public class Auth {
    public void login(String u)
    {
        if (u == null) { return; }
    }

    private int count() {
        return 1;
    }
}
'''

RUBY = '''class Auth
  def login(u)
    u
  end

  def logout
  end
end

def helper
  1
end
'''

C = '''#include <stdio.h>

static int helper(int x)
{
    return x; /* } */
}

int main(void) {
    return helper(1);
}
'''

JS_CALLS = '''describe("thing", () => {
  it("works", () => {
    expect(1).toBe(1);
  });
});

app.get("/", (req, res) => {
  res.send("ok");
});
'''


class Symbols(unittest.TestCase):
    def check(self, text, path, expected):
        got = symbols(text, path)
        for name, ranges in expected.items():
            self.assertEqual(got.get(name), ranges, f"{name} in {path}: {got}")

    def test_python(self):
        self.check(PY, "a.py", {"Auth": [(3, 8)], "Auth.login": [(4, 5)], "Auth.logout": [(7, 8)],
                                "helper": [(11, 14)]})

    def test_typescript(self):
        self.check(TS, "a.ts", {"Auth": [(3, 11)], "Auth.login": [(4, 6)], "Auth.logout": [(8, 10)],
                                "helper": [(13, 15)], "arrow": [(17, 19)]})

    def test_go(self):
        self.check(GO, "a.go", {"Server": [(3, 5)], "Server.Start": [(7, 12)], "helper": [(14, 15)]})

    def test_rust(self):
        self.check(RUST, "a.rs", {"Conn": [(3, 5), (7, 12)], "Conn.open": [(8, 11)], "helper": [(14, 16)]})

    def test_java(self):
        self.check(JAVA, "A.java", {"Auth": [(3, 12)], "Auth.login": [(4, 7)], "Auth.count": [(9, 11)]})

    def test_ruby(self):
        self.check(RUBY, "a.rb", {"Auth": [(1, 8)], "Auth.login": [(2, 4)], "Auth.logout": [(6, 7)],
                                  "helper": [(10, 12)]})

    def test_c(self):
        self.check(C, "a.c", {"helper": [(3, 6)], "main": [(8, 10)]})

    def test_calls_are_not_definitions(self):
        self.assertEqual(symbols(JS_CALLS, "a.test.js"), {})

    def test_chain_and_changed_lines(self):
        syms = symbols(PY, "a.py")
        self.assertEqual(chain(syms, 5), ["Auth", "Auth.login"])
        self.assertEqual(chain(syms, 1), [])
        self.assertEqual(list(changed_lines(PY, "        return u\n")), [5, 6])
        self.assertIsNone(changed_lines(PY, "return"), "ambiguous")
        self.assertIsNone(changed_lines(PY, "nope"), "not found")


if __name__ == "__main__":
    unittest.main()
