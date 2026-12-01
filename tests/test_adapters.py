"""Every tool's hook payload in, and the exact answer it expects out. Payload shapes follow each tool's docs
(Codex: learn.chatgpt.com/docs/hooks; Gemini CLI: geminicli.com/docs/hooks/reference; Cursor: cursor.com/docs/hooks;
Copilot: docs.github.com/en/copilot/reference/hooks-reference; Kiro: kiro.dev/docs/hooks), read 2026-11-29."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "git-coord"))
from gitcoord.adapters import TOOLS, parse, respond, shell_targets  # noqa: E402

CWD = os.path.abspath(os.sep + "repo")
F = os.path.join(CWD, "src", "a.py")
PATCH = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n*** Add File: docs/new.md\n+hi\n*** End Patch\n"

EDITS = {
    "claude": {"cwd": CWD, "tool_name": "Edit", "tool_input": {"file_path": F, "old_string": "x", "new_string": "y"}},
    "codex": {"cwd": CWD, "hook_event_name": "PreToolUse", "tool_name": "apply_patch", "tool_input": {"command": PATCH}},
    "gemini": {"cwd": CWD, "hook_event_name": "BeforeTool", "tool_name": "replace",
               "tool_input": {"file_path": "src/a.py", "old_string": "x", "new_string": "y"}},
    "cursor": {"cwd": CWD, "workspace_roots": [CWD], "hook_event_name": "preToolUse", "tool_name": "Write",
               "tool_input": {"file_path": F}},
    "copilot": {"cwd": CWD, "toolName": "edit", "toolArgs": json.dumps({"path": F, "old_str": "x", "new_str": "y"})},
    "kiro": {"cwd": CWD, "hook_event_name": "PreToolUse", "tool_name": "fs_write", "tool_input": {"path": "src/a.py"}},
    "plain": {"cwd": CWD, "tool": "edit", "input": {"filePath": F}},
}
SHELLS = {
    "claude": {"cwd": CWD, "tool_name": "Bash", "tool_input": {"command": "make"}},
    "codex": {"cwd": CWD, "tool_name": "Bash", "tool_input": {"command": "make"}},
    "gemini": {"cwd": CWD, "tool_name": "run_shell_command", "tool_input": {"command": "make"}},
    "cursor": {"cwd": CWD, "tool_name": "Shell", "tool_input": {"command": "make", "working_directory": CWD}},
    "copilot": {"cwd": CWD, "toolName": "bash", "toolArgs": json.dumps({"command": "make"})},
    "kiro": {"cwd": CWD, "tool_name": "execute_bash", "tool_input": {"command": "make"}},
    "plain": {"cwd": CWD, "tool": "bash", "input": {"command": "make"}},
}


class Adapters(unittest.TestCase):
    def test_every_tool_is_covered(self):
        self.assertEqual(set(EDITS), set(TOOLS))

    def test_shell_targets(self):
        """Files a shell command would write, so it can be checked before it runs. Conservative: anything unsure
        (variables, globs, interpreters' own code) is left to the after-the-fact check and the commit guard."""
        t = lambda cmd: [os.path.relpath(p, CWD).replace(os.sep, "/") for p in shell_targets(cmd, CWD)]
        self.assertEqual(t("echo hi > a.txt"), ["a.txt"])
        self.assertEqual(t("echo hi >> logs/x.log 2>/dev/null && cat x"), ["logs/x.log"])
        self.assertEqual(t("echo '>' not-a-file; echo \"a>b\" 2>&1"), [])
        self.assertEqual(t("sed -i '' 's/a/b/' src/a.py"), ["src/a.py"])
        self.assertEqual(t("sed -i.bak -e s/a/b/ f1 f2"), ["f1", "f2"])
        self.assertEqual(t("sed -n 1p f && grep x f"), [])
        self.assertEqual(t("cat a | tee -a b c"), ["b", "c"])
        self.assertEqual(t("rm -f old.txt dir/x 2>/dev/null"), ["old.txt", "dir/x"])
        self.assertEqual(t("mv a.txt b.txt; cp a b; touch new.py"), ["a.txt", "b.txt", "b", "new.py"])
        self.assertEqual(t("git rm -q f && git mv g h && git restore i"), ["f", "g", "h", "i"])
        self.assertEqual(t("perl -pi -e 's/x/y/' f"), ["f"])
        self.assertEqual(t("cd src && echo x > y.py"), ["src/y.py"])
        self.assertEqual(t("cat > f.md <<'EOF'\n> quoted > lines\nEOF\necho z > g"), ["f.md", "g"])
        self.assertEqual(t('echo x > "$OUT"; rm *.pyc; ls -la; git status; npm test'), [])
        self.assertEqual(t("echo x > /dev/null; FOO=1 make > build.log"), ["build.log"])
        self.assertEqual(t("echo 'unclosed"), [])
        # Recorded from Codex: a quoted sed script with line breaks in it, then a second command on its own line.
        self.assertEqual(t("sed -i '' '1i\\\n# hi\n' f.txt\necho a > b"), ["f.txt", "b"])
        self.assertEqual(t("cat <<< 'x' > here.txt"), ["here.txt"])

    def test_patch_sent_as_plain_text(self):
        # Copilot running the plugin's Claude-format hooks: its Edit tool's input is the patch itself (recorded live).
        payload = {"hook_event_name": "PreToolUse", "cwd": CWD, "tool_name": "Edit", "tool_input": PATCH}
        ev = parse("claude", "pre", payload)
        self.assertEqual((ev.kind, ev.paths, ev.whole), ("edit", [F, os.path.join(CWD, "docs", "new.md")], True))

    def test_edit_payloads(self):
        for tool, payload in EDITS.items():
            ev = parse(tool, "pre", payload)
            self.assertEqual(ev.kind, "edit", tool)
            self.assertEqual(ev.cwd, CWD, tool)
            self.assertIn(F, ev.paths, tool)
        self.assertEqual(parse("codex", "pre", EDITS["codex"]).paths, [F, os.path.join(CWD, "docs", "new.md")])
        self.assertEqual(parse("claude", "pre", EDITS["claude"]).edits, [{"old_string": "x"}])
        self.assertEqual(parse("copilot", "pre", EDITS["copilot"]).edits, [{"old_string": "x"}])

    def test_recorded_codex_payload(self):
        """Captured from codex-cli 0.172 on 2026-11-29: patch headers carry absolute paths."""
        payload = {"session_id": "01a2", "turn_id": "01a3", "transcript_path": "/x.jsonl", "cwd": "/w/repo",
                   "hook_event_name": "PreToolUse", "model": "gpt-5.6-terra", "permission_mode": "bypassPermissions",
                   "tool_name": "apply_patch", "tool_use_id": "call_1",
                   "tool_input": {"command": "*** Begin Patch\n*** Add File: /w/repo/notes/hello.txt\n+hi\n*** End Patch"}}
        ev = parse("codex", "pre", payload)
        self.assertEqual((ev.kind, ev.paths), ("edit", [os.path.normpath("/w/repo/notes/hello.txt")]))

    def test_shell_payloads(self):
        for tool, payload in SHELLS.items():
            ev = parse(tool, "post", payload)
            self.assertEqual((ev.kind, ev.command), ("shell", "make"), tool)

    def test_garbage_is_ignored(self):
        for tool in TOOLS:
            for junk in ({}, {"tool_name": 5}, {"toolArgs": "{not json"}, []):
                ev = parse(tool, "pre", junk)
                self.assertTrue(ev is None or ev.kind == "other", (tool, junk))

    def test_subagent_flag(self):
        self.assertTrue(parse("claude", "end", {"cwd": CWD, "agent_id": "s1"}).subagent)
        self.assertFalse(parse("claude", "end", {"cwd": CWD}).subagent)

    def test_deny(self):
        why = "a.py is held by beta"
        self.assertEqual(respond("claude", "pre", why, []), (2, "", "git-coord: " + why))
        code, out, _ = respond("codex", "pre", why, [])
        self.assertEqual((code, json.loads(out)), (0, {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "git-coord: " + why}}))
        code, out, _ = respond("gemini", "pre", why, [])  # exit 2 works but Gemini shows it as "hook failed"
        self.assertEqual((code, json.loads(out)), (0, {"decision": "deny", "reason": "git-coord: " + why}))
        code, out, _ = respond("cursor", "pre", why, [])
        self.assertEqual(json.loads(out)["permission"], "deny")
        self.assertIn(why, json.loads(out)["agent_message"])
        code, out, _ = respond("copilot", "pre", why, [])
        self.assertEqual(json.loads(out), {"permissionDecision": "deny", "permissionDecisionReason": "git-coord: " + why})
        self.assertEqual(respond("kiro", "pre", why, [])[0], 2)
        self.assertEqual(respond("plain", "pre", why, [])[0], 2)

    def test_allow_is_silent(self):
        for tool in TOOLS:
            self.assertEqual(respond(tool, "pre", None, []), (0, "", ""), tool)
            self.assertEqual(respond(tool, "post", None, []), (0, "", ""), tool)

    def test_context(self):
        lines = ["a.py is now yours"]
        self.assertEqual(respond("claude", "prompt", None, lines)[1].strip(), "git-coord:\n  a.py is now yours")
        out = json.loads(respond("claude", "post", None, lines)[1])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        for event, name in (("session", "SessionStart"), ("prompt", "UserPromptSubmit"), ("post", "PostToolUse")):
            out = json.loads(respond("codex", event, None, lines)[1])["hookSpecificOutput"]
            self.assertEqual(out["hookEventName"], name)
            self.assertIn("a.py is now yours", out["additionalContext"])
        for event in ("session", "prompt", "post"):
            out = json.loads(respond("gemini", event, None, lines)[1])
            self.assertIn("a.py is now yours", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("a.py", json.loads(respond("cursor", "session", None, lines)[1])["additional_context"])
        self.assertIn("a.py", json.loads(respond("cursor", "post", None, lines)[1])["additional_context"])
        self.assertIn("a.py", json.loads(respond("copilot", "session", None, lines)[1])["additionalContext"])
        self.assertIn("a.py", respond("kiro", "session", None, lines)[1])


if __name__ == "__main__":
    unittest.main()
