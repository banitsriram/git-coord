# Changelog

## 3.1.9 (2026-12-04)

- **Agents work side by side in one file.** An edit inside a function claims just that function, so others can
  change the other functions at the same time. An edit outside every function, or a whole-file write, still claims
  the file. Each function you edit is claimed (holding one no longer grants the rest); new functions you add are
  yours. In a dogfood run, six tasks in one shared file took 83 seconds, two agents in it at once.
- **Waiting agents see facts, not estimates:** "alpha has had it 1 min; alpha's tasks usually take about 2 min",
  after a single finished task, instead of "about 14 min left".
- **Shorter claims.** A claim made by an edit lasts 10 minutes (it was 30), and `claim` defaults to 15. A claim is
  never taken away when its time runs out; this only keeps the numbers honest.
- The skill and AGENTS.md say to estimate the time your edits take and to claim only what you'll change.

## 3.1.8 (2026-12-03)

From a first-install test: the README's steps in an empty home folder, then two Claude agents told only "set up
git-coord here" and a task each.

- **`done` works without the task queue.** After commit and push it hands over what you hold. Before, it said "you
  have no task" and kept the files, so whoever waited was stuck (both agents hit this).
- **`doctor` on a new repo** says git-coord isn't set up yet and how to start it, instead of blaming the network.
- **Clearer refusals:** someone already in line is told so (not to claim again), and work without a task reads
  "work outside any task".

## 3.1.7 (2026-12-02)

From a dogfood run: three real agents (Claude, Codex, Claude) sharing one repo and a queue of eight tasks.

- **`git coord wait`.** A blocked agent with nothing else to do waits instead of stopping: it returns as soon as the
  file it's in line for is handed over, or a task that wasn't ready becomes ready, and says to run it again after
  90 seconds.
  `next`, refusals and AGENTS.md now point there instead of "set blocked and tell the user".
- **An agent that ends its session gives its task back** when nothing of it is in progress, and leaves every
  line, so the others can take the task and nothing is handed to an agent that's gone.
- **Tasks held by gone agents are free again.** A task whose agent is paused with nothing held, or has been quiet
  for hours, is offered to others (its session crashed, or an older version ended it).
- **Installed hooks update themselves.** After `git -C ~/.git-coord pull`, the next session start brings the hooks
  that install wrote into each tool's settings up to date (3.1.3's shell-edit check hadn't reached older installs).
  Hooks from anywhere else are left alone.
- **A deadlock notice names exactly what to yield**, not just `yield` (which gave up everything).
- **The example estimate is 15m, not 40m.** Agents copied it as is.

## 3.1.6 (2026-12-02)

- **A simpler skill.** SKILL.md is about half as long: what happens on its own, the four commands an agent needs,
  what to do when something is refused, and a few rules. The rest is one line at the end.
- **A blocked commit says how to recover:** `git restore --staged <those files>` and commit the rest (the changes
  stay in the files). Skipping the guard is described as the user's call only.

## 3.1.5 (2026-12-01)

- **Faster after each tool call.** When nothing has changed since the last check (same coord branch, under a minute
  ago) and the call wasn't a shell command, the hook skips Python: about 30 ms instead of about 180 ms, on the
  calls agents make most.
- **Fix: Copilot and Gemini run a plugin's hooks from the plugin's folder.** The launcher now starts in the project
  they report, so notices and the shell check run there too.
- **The README states measured costs.**

## 3.1.4 (2026-12-01)

- **Files hand over on their own after a push.** When you push, each file someone else is waiting for passes to
  them, once your work on it since claiming is committed and pushed (they still merge it before editing). Files
  nobody waits for, claims with no work yet, and uncommitted changes stay yours. No `done` or `release` needed for
  the common case of finishing a file someone else needs.

## 3.1.3 (2026-12-01)

- **Shell edits are checked before they run.** `sed -i`, `>`/`>>`, `tee`, `rm`, `mv`, `cp`, `touch`, `truncate`,
  `perl -i` and `git rm/mv/restore` are read before the command runs, like an edit: a file another agent holds
  refuses the command, a free one is claimed. Commands it can't read safely (variables, globs) are left to the
  after-the-fact notice and the commit guard. Repos without git-coord still skip Python for shell commands.

## 3.1.2 (2026-12-01)

- **One plugin for every major tool.** The same repo now installs as a plugin in Codex
  (`codex plugin marketplace add banitsriram/git-coord`) and GitHub Copilot CLI
  (`copilot plugin marketplace add banitsriram/git-coord`), and as a Gemini CLI extension
  (`gemini extensions install https://github.com/banitsriram/git-coord`). One hooks file serves all four:
  git-coord answers each tool in its own format, and the hooks find their launcher in every tool.
- **Copilot's patch-style edits** (the change sent as patch text) are now read, so they're claimed and checked.
- **`install --tool all` skips tools that already have the plugin,** so nothing is hooked twice.
- **Live-tested through the plugin** in Claude Code, Codex and Copilot, and as an extension in Gemini CLI.

## 3.1.1 (2026-11-30)

- **Gemini CLI:** a refused edit no longer shows up as "hook failed". git-coord now answers with Gemini's
  deny decision instead of an error exit.
- **Live-tested with Cursor and Gemini CLI,** as well as Claude Code and Codex. See the README.
- **README:** a "Why not just use worktrees?" answer, and which tools are live-tested.

## 3.1.0 (2026-11-29)

- **Every AI tool.** Hooks for Codex, Gemini CLI, Cursor, Copilot and Kiro, and plugins for OpenCode and Amp
  (`install --tool <name>|all`). An `AGENTS.md` block (`agents-md`) covers the rest. `git coord <command>` works
  in every clone, and the skill no longer depends on Claude Code.
- **Edits claim files on their own.** A free file is claimed on its first edit, and a held one puts you in line.
  This works for agents that never run a command, and inside sandboxes.
- **Handoff that knows about branches.** Releasing needs committed, pushed work. The next holder must merge it
  before editing (squash merges count). `claim --fresh` waives this, only when the user says so.
- **Function-level claims:** `claim src/app.ts#login`.
- **`uses`:** be told when code you depend on changes.
- **Shell commands that touch unclaimed files** are reported right away.
- **Session end** hands back committed work. Agents more than 30 minutes over an estimate and quiet count as stale.
- **Estimates** are corrected by each agent's track record. `done` logs estimate against actual.
- **`coord.remote`:** keep coordination on another remote, or local with no network.
- **The commit guard works with Husky,** `core.hooksPath` and existing hooks.
- **Hooks cost nothing** in repos without git-coord.
- **One-step setup:** `install` makes `git coord <command>` work in every repo, so the first command is `git coord init <name>`.
  `install --tool all` skips Claude Code when its plugin is already on.
- **New commands:** `next`, `status --watch`, `init --auto`, `init --project`, `uses`, `agents-md`.
- **Friendlier input:** `--for 40` and `--for "1 hour"` work, as do absolute paths. Errors are one line with an
  example. Messages are capped at 500 characters and framed as information, not instructions.
- **Stress-tested** with 20 agents at once. A format marker on the coord branch stops older copies from writing
  newer state.

## 3.0.0 (2026-11-29)

Breaking: every agent upgrades together, and each shared repo runs `coord.py migrate` once.

- **Any branch, any worktree.** Shared state moved from `.coord/` on the shared branch to its own `coord`
  branch. Agents work on feature branches, in worktrees (like the Claude desktop app's) or on trunk, and every
  worktree is its own agent.
- **Atomic claims.** Every change is a command that commits straight onto the `coord` branch with
  compare-and-swap, so two agents can never hold overlapping claims. The v2 "CONFLICT, back off" state is gone.
- **The line.** Claiming something that's taken puts you in a fair line (importance, then first come) with a
  heads-up: who holds it, for which task, how important, how long, and what else is ready.
- **Handoff, yield, deadlocks, overruns.** Released claims go straight to the next in line in the same commit.
  More important work asks the holder to yield at a safe point. Deadlocks and overrun estimates are flagged.
- **Task importance** (`high`, `normal`, `low`), set only by the user; `take` picks the most important ready task.
- **New commands:** `claim`, `release`, `yield`, `take`, `done`, `task`, `set`, `msg`, `migrate`, `doctor`,
  `uninstall`. `publish` and hand-edited coordination files are gone.
- **Faster hooks.** Edits, commits and tool calls never wait on the network.
- **Plugin.** Install with `/plugin`; one launcher finds a working Python on macOS, Linux and Windows, even
  when Claude Code starts hooks with an empty PATH.
- **Cross-OS fixes:** non-ASCII file names, Windows-style claims, case-insensitive file systems, old commit
  guards that never updated, and fetches that could freeze edits or leave processes behind.

## 2.x (2026-11-06 to 2026-11-09)

Claims, status, a task queue and messages in `.coord/` files on one shared branch; commit guard; hooks for
session start, prompts and mid-turn messages; Windows support; `install`.
