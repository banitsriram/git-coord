"""The line: who waits for what, in which order, and the scheduler that hands claims over. Pure."""
import re

from .model import PRIORITY, Claim, fmt_until, overlaps, until_epoch

STALE_AFTER = 2 * 3600
OVERRUN_STALE = 30 * 60  # past an estimate by this long and quiet this long: probably crashed


def importance(state, task_id):
    t = state.tasks.get(task_id)
    return PRIORITY.get(t.priority, 1) if t else PRIORITY["normal"]


def stale(state, name, now):
    a = state.agents.get(name)
    if not a or a.status == "idle":
        return False
    quiet = now - state.activity.get(name, 0)
    overran = any(c.until and now - until_epoch(c.until) > OVERRUN_STALE for c in a.claims)
    return quiet > STALE_AFTER or (overran and quiet > OVERRUN_STALE)


def available(state, name, now):
    """Will this agent use a claim if it's handed one?"""
    a = state.agents.get(name)
    return bool(a) and a.status in ("working", "blocked") and not stale(state, name, now)


def _order(state):
    reqs = [(n, r) for n, a in state.agents.items() for r in a.waiting]
    return sorted(reqs, key=lambda nr: (-importance(state, nr[1].task), nr[1].seq, nr[0]))


def touches(paths_a, paths_b):
    return any(overlaps(p, q) for p in paths_a for q in paths_b)


def holders(state, paths, me):
    return [(n, c) for n, a in sorted(state.agents.items()) if n != me
            for c in a.claims if touches([c.path], paths)]


def landed_for(state, path, me):
    """The newest finished work by someone else on path: (sha, branch, content id), or None."""
    hits = [x for n, a in state.agents.items() if n != me for x in a.landed if overlaps(x.path, path)]
    newest = max(hits, key=lambda x: x.when, default=None)
    return (newest.sha, newest.branch, newest.obj if newest.path == path else "") if newest else None


def claim_for(state, me, path, until, task, est=0, since=0):
    """A new claim, carrying whatever finished work by others it must start from."""
    after, on, has = landed_for(state, path, me) or ("", "", "")
    return Claim(path, until, task, after, on, has, est, since)


def pace(agent):
    """How long this agent's tasks take against its estimates (median ratio), or None without a track record."""
    ratios = sorted(int(b) / int(a) for a, b in (x.split() for x in agent.timings if len(x.split()) == 2)
                    if a.isdigit() and b.isdigit() and int(a) > 0)
    if len(ratios) < 2:
        return None
    mid = len(ratios) // 2
    return ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2


def line_for(state, path):
    return [(n, r) for n, r in _order(state) if touches(r.paths, [path])]


def schedule(state, now):
    """Grant every request that can be granted, strictly in line order. Mutates state; returns the grants."""
    grants = []
    while True:
        order = [(n, r) for n, r in _order(state) if available(state, n, now)]
        for i, (name, r) in enumerate(order):
            if holders(state, r.paths, name):
                continue
            if any(n2 != name and touches(r.paths, r2.paths) for n2, r2 in order[:i]):
                continue  # someone ahead in line wants part of this: no jumping the line
            a = state.agents[name]
            a.waiting.remove(r)
            until = fmt_until(now + r.minutes * 60)
            a.claims += [claim_for(state, name, p, until, r.task, r.minutes, int(now)) for p in r.paths
                         if p not in {c.path for c in a.claims}]
            grants.append((name, r))
            break
        else:
            return grants


def yield_requests(state):
    """(holder, claim, waiter, request) where the first in line for a held claim is more important."""
    out = []
    for h, a in sorted(state.agents.items()):
        for c in a.claims:
            line = [(n, r) for n, r in line_for(state, c.path) if n != h]
            if line and importance(state, line[0][1].task) > importance(state, c.task or a.task):
                out.append((h, c, line[0][0], line[0][1]))
    return out


def deadlocks(state):
    """[(cycle of agent names, victim)]: the victim's request has the least importance, then the highest seq."""
    edges = {n: {h for r in a.waiting for h, _ in holders(state, r.paths, n)} for n, a in state.agents.items()}
    cycles = []

    def walk(start, node, path):
        for nxt in sorted(edges.get(node, ())):
            if nxt == start:
                if set(path) not in [set(c) for c in cycles]:
                    cycles.append(list(path))
            elif nxt not in path:
                walk(start, nxt, path + [nxt])

    for n in sorted(edges):
        walk(n, n, [n])
    out = []
    for cyc in cycles:
        def key(name):
            reqs = [r for r in state.agents[name].waiting
                    if any(h in cyc for h, _ in holders(state, r.paths, name))]
            r = max(reqs, key=lambda r: (-importance(state, r.task), r.seq))
            return (-importance(state, r.task), r.seq)
        out.append((cyc, max(cyc, key=key)))
    return out


def overruns(state, now, grace=600):
    return [(n, c) for n, a in sorted(state.agents.items()) for c in a.claims
            if c.until and until_epoch(c.until) + grace < now]


def _natural(task_id):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", task_id)]


def working_on(state, name, now):
    """The task this agent is actually working on: none if it's paused with nothing held (its session ended, or an
    older version's did) or has gone quiet too long. Such a task is free for others."""
    a = state.agents.get(name)
    if not a or not a.task or (a.status == "paused" and not a.claims) or stale(state, name, now):
        return ""
    return a.task


def ready_tasks(state, now):
    taken = {working_on(state, n, now) for n in state.agents} - {""}
    done = {t.id for t in state.tasks.values() if t.status == "done"}
    ready = [t for t in state.tasks.values()
             if t.status != "done" and t.id not in taken and all(b in done for b in t.blocked_by)]
    return sorted(ready, key=lambda t: (-PRIORITY.get(t.priority, 1), _natural(t.id)))


def _seqs(state):
    return [r.seq for a in state.agents.values() for r in a.waiting]


def next_seq(state):
    return max(_seqs(state), default=0) + 1


def front_seq(state):
    return min(_seqs(state), default=1) - 1
