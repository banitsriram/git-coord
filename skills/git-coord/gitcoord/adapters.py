"""Each AI tool's hook payloads in, and the answers it expects out, so one set of checks serves them all. Pure.

Our events: pre (before a tool runs), post (after), session (start), prompt (user sent a prompt), end (session
ends). Shapes follow each tool's hooks docs as of 2026-11-29; see tests/test_adapters.py for the sources."""
import json
import os
import re
from dataclasses import dataclass, field
from typing import List

TOOLS = ("claude", "codex", "gemini", "cursor", "copilot", "kiro", "plain")  # plain: our OpenCode/Amp plugins

EDIT_TOOLS = {"edit", "write", "multiedit", "notebookedit", "apply_patch", "replace", "write_file", "create",
              "fs_write", "fswrite", "edit_file", "create_file", "patch", "str_replace", "delete"}
SHELL_TOOLS = {"bash", "shell", "run_shell_command", "execute_bash", "execute_cmd", "powershell", "shell_command",
               "exec"}
PATH_KEYS = ("file_path", "filePath", "path", "notebook_path", "target_file", "file")
PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)
WHOLE = {"write", "write_file", "create", "create_file", "fs_write", "fswrite", "delete"}  # rewrites whole files


@dataclass
class Event:
    kind: str  # edit | shell | other (tool events), or session | prompt | end
    cwd: str
    tool: str = ""
    paths: List[str] = field(default_factory=list)  # absolute
    edits: List[dict] = field(default_factory=list)  # [{"old_string": ...}] when the change is known exactly
    whole: bool = False  # rewrites whole files: symbol claims can't place it
    command: str = ""
    subagent: bool = False


def _tool_and_input(tool, payload):
    if tool == "copilot":
        name, args = payload.get("toolName"), payload.get("toolArgs")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = None
        return name, args
    if tool == "plain":
        return payload.get("tool"), payload.get("input")
    return payload.get("tool_name"), payload.get("tool_input")


def _cwd(payload):
    roots = payload.get("workspace_roots")
    cwd = payload.get("cwd") or (roots[0] if isinstance(roots, list) and roots and isinstance(roots[0], str) else "")
    return cwd if isinstance(cwd, str) else ""


def parse(tool, event, payload):
    """An Event, or None when the payload isn't something we understand (the hook then does nothing)."""
    if not isinstance(payload, dict):
        return None
    cwd = _cwd(payload) or os.getcwd()
    sub = bool(payload.get("agent_id") or payload.get("parentAgentId"))
    if event != "pre" and event != "post":
        return Event(event, cwd, subagent=sub)
    name, args = _tool_and_input(tool, payload)
    text_patch = isinstance(args, str) and "*** Begin Patch" in args  # Copilot's Edit: the patch as plain text
    if text_patch:
        args = {"command": args}
    if not isinstance(name, str) or not isinstance(args, dict):
        # nothing to check before an unknown tool; after any tool call, notices are still worth delivering
        return Event("other", cwd, subagent=sub) if event == "post" or isinstance(name, str) else None
    low = name.lower()
    if low in SHELL_TOOLS:
        cmd = args.get("command") or args.get("cmd") or args.get("command_line") or ""
        return Event("shell", cwd, name, command=cmd if isinstance(cmd, str) else "", subagent=sub)
    if low not in EDIT_TOOLS:
        return Event("other", cwd, name, subagent=sub)
    rels = []
    patch = args.get("command") if low in ("apply_patch", "patch") or text_patch else None
    if isinstance(patch, str):
        rels = [(m.group(1) or m.group(2)).strip() for m in PATCH_FILE.finditer(patch)]
    rels += [args[k] for k in PATH_KEYS if isinstance(args.get(k), str)][:1]
    edits = []
    many = args.get("edits")
    for e in (many if isinstance(many, list) else [args]):
        old = e.get("old_string", e.get("old_str")) if isinstance(e, dict) else None
        if isinstance(old, str) and not e.get("replace_all") and not e.get("allow_multiple"):
            edits.append({"old_string": old})
        else:
            edits = []
            break
    whole = low in WHOLE or bool(patch) or not edits
    paths = [os.path.normpath(os.path.join(cwd, p)) for p in rels]
    return Event("edit", cwd, name, paths, [] if whole else edits, whole, subagent=sub)


def _text(lines):
    return "git-coord:\n" + "\n".join(x if "\n" in x else f"  {x}" for x in lines)  # status is already laid out


HOOK_NAMES = {"codex": {"session": "SessionStart", "prompt": "UserPromptSubmit", "post": "PostToolUse"},
              "gemini": {"session": "SessionStart", "prompt": "BeforeAgent", "post": "AfterTool"}}


def respond(tool, event, verdict, context):
    """(exit code, stdout, stderr) for this tool: a deny when verdict is set, else context lines for the model."""
    if event == "pre" and verdict:
        why = "git-coord: " + verdict
        if tool == "codex":
            return 0, json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                         "permissionDecisionReason": why}}), ""
        if tool == "cursor":
            return 0, json.dumps({"continue": True, "permission": "deny", "user_message": why, "agent_message": why}), ""
        if tool == "copilot":
            return 0, json.dumps({"permissionDecision": "deny", "permissionDecisionReason": why}), ""
        if tool == "gemini":  # exit 2 also blocks, but Gemini then reports the hook as failed
            return 0, json.dumps({"decision": "deny", "reason": why}), ""
        return 2, "", why  # claude, kiro, plain: exit 2 and the reason on stderr
    if not context:
        return 0, "", ""
    text = _text(context)
    if tool in HOOK_NAMES:
        return 0, json.dumps({"hookSpecificOutput": {"hookEventName": HOOK_NAMES[tool].get(event, "PostToolUse"),
                                                     "additionalContext": text}}), ""
    if tool == "claude" and event == "post":
        return 0, json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}), ""
    if tool == "cursor":
        return (0, json.dumps({"additional_context": text}), "") if event in ("session", "post") else (0, "", "")
    if tool == "copilot":
        return (0, json.dumps({"additionalContext": text}), "") if event in ("session", "post") else (0, "", "")
    return 0, text + "\n", ""  # claude session/prompt, kiro, plain: plain stdout becomes context
