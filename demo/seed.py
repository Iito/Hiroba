#!/usr/bin/env python3
"""Populate a hiroba root with representative sample drafts and decision cards.

Spin up a throwaway demo instance (for screenshots or a look around):

    python3 demo/seed.py /tmp/inbox-demo
    HIROBA_ROOT=/tmp/inbox-demo HIROBA_HOST=127.0.0.1 HIROBA_PORT=8793 \
        python3 skills/hiroba/server/serve.py
    open http://127.0.0.1:8793

It only writes the sample files; nothing here is secret or machine-specific.
"""
import json
import sys
import time
from pathlib import Path

SAMPLES = {
    "slack/[reply] Deploy freeze during the incident.md": """\
Destination: #eng-oncall (C024AB) https://example.slack.com/archives/C024AB/p1795000000000000

Reply to the oncall thread. I confirmed the freeze is still on before drafting.

## Draft (markdown)

@Priya freeze is still on, the payments canary from 14:10 hasn't cleared. I'll lift it once the error rate is back under 0.5% for 10 min and post here. No deploys to prod meanwhile.

## Slack (mrkdwn)

```
<@U07PRIYA> freeze is still on, the payments canary from 14:10 hasn't cleared. I'll lift it once the error rate is back under 0.5% for 10 min and post here. No deploys to prod meanwhile.
```
""",
    "github/[comment] PR #412 flaky retry test.md": """\
Destination: https://github.com/example/acme-api/pull/412

The test is order-dependent, not a real regression. Comment only, no approval yet.

## Draft (markdown)

The failure is a flaky ordering assumption in `test_retry_budget`, not your change: it assumes the scheduler drains in insertion order. Pin the clock or sort before asserting and it's green. Happy to approve once that's in.

## GitHub

Same text as above.
""",
    "linear/[reply] ENG-204 retry budget rollout.md": """\
Destination: https://linear.app/example/issue/ENG-204

## Draft (markdown)

Staged rollout looks right. One ask: cap the per-tenant retry budget at 50/min so a single noisy tenant can't starve the pool. Everything else is good to ship behind the flag.

## Linear

Same text as above.
""",
    "decisions/[decision] Roll back the payments canary.md": """\
Destination: https://github.com/example/acme-api/pull/408 (canary)

**Go = I do exactly the picked option now. I do NOT touch the prod deploy or the freeze; that stays as-is.**

## Decision

The payments canary at 14:10 is at a 1.8% error rate, over the 0.5% gate, for 22 min. Traffic on it is 5%. Rolling back is a config flip, ~30s, no data migration.

Options:
- **(a) Roll the canary back now.** Error rate clears immediately. We lose today's canary signal and retry tomorrow.
- **(b) Hold 15 more min.** If it's a cold-cache blip it self-heals; if not, 15 min more of 1.8% on 5% of traffic.

**Recommendation: (a).** 22 min is past a cold-cache window, and the freeze is already costing us; take the clean signal tomorrow.

## Context

Related: the deploy freeze reply in #eng-oncall. Rolling back the canary does not lift the freeze.
""",
    "decisions/[decision] Postmortem follow-ups.md": """\
Destination: https://linear.app/example/project/incident-2026-11-24

**Go = I file exactly the follow-ups you pick, assigned to me, linked to the incident.**

## Decision

**1. What caused the miss (pick one).**

- **(a) Alert threshold too loose.** The canary gate fired late because the window was 10 min.
- **(b) Runbook gap.** The gate fired on time; oncall didn't know rollback was a flag.

**Recommendation: (b).** The timeline shows the page at 14:12, two minutes after the gate.

**2. Follow-ups to file (choose any).**

- **(a) Tighten the canary window to 5 min.** Config change, one PR.
- **(b) Add a "roll back a canary" runbook entry.** Doc only.
- **(c) Add a dashboard panel for per-tenant retry budget.** Half a day.

**Recommendation: (b) and (c).** (a) risks false rollbacks; discuss before committing to it.
""",
}


# Sessions on three machines for the board: (sid, name, host or "" for the server's own, state,
# minutes ago, cwd, branch, task, points, blocker). Hosts set = reported over HTTP from elsewhere.
SESSIONS = [
    ("a1", "payments-canary", "", "working", 1, "~/work/acme-api", "canary-408", "Watch the payments canary and roll back if asked",
     ["Error rate 1.8% vs the 0.5% gate", "Rollback card is in the inbox"], ""),
    ("b2", "auth-refactor", "laptop", "working", 3, "~/src/acme-api", "auth-split", "Split auth into token and session modules",
     ["Token module done", "Tests half handed to pi-agent"], ""),
    ("c3", "pi-agent", "pi", "waiting", 6, "~/acme-api", "auth-split", "Write tests for the session module",
     [], "Needs the fixture DB from auth-refactor"),
]


def seed_board(base: Path) -> None:
    now = int(time.time())
    sess = base / ".sessions"
    (sess / "by-name").mkdir(parents=True, exist_ok=True)
    for sid, name, host, state, ago, cwd, branch, task, points, blocker in SESSIONS:
        ts = now - ago * 60
        beat = {"sid": sid, "name": name, "state": state, "ts": ts, "cwd": cwd, "branch": branch, "detail": ""}
        if host:
            beat["host"] = host
        (sess / f"{sid}.json").write_text(json.dumps(beat))
        stat = {"name": name, "ts": ts, "task": task, "task_since": ts - 1800, "points": [{"ts": ts, "text": p} for p in points]}
        if blocker:
            stat["blocker"] = blocker
        (sess / "by-name" / f"{name}.json").write_text(json.dumps(stat))
    (base / ".claims").mkdir(exist_ok=True)
    claim = {"card": "decisions/[decision] Roll back the payments canary.md", "owner": "payments-canary",
             "since": now - 600, "expires": now + 3600, "note": "watching it"}
    (base / ".claims" / "demo.json").write_text(json.dumps(claim))
    # A short conversation for the Agent messages panel: (minutes ago, from, to, body, re).
    talk = [
        (14, "pi-agent", "auth-refactor", "Can I take the tests half of the auth split? I'm idle on the Pi.", None),
        (12, "auth-refactor", "pi-agent", "Yes, take tests/session/. Token module is done; session module lands in 10 min.", 1),
        (6, "pi-agent", "auth-refactor", "Blocked on the fixture DB. Can you push it to the auth-split branch?", None),
        (2, "payments-canary", "*", "Heads up: payments canary is over its error gate. Rollback card is in the inbox, "
                                     "please don't deploy until it's decided.", None),
    ]
    (base / ".messages").mkdir(exist_ok=True)
    with (base / ".messages" / "log.jsonl").open("w") as f:
        for i, (ago, frm, to, body, re_) in enumerate(talk, 1):
            m = {"id": i, "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - ago * 60)), "from": frm, "to": to, "body": body}
            if re_:
                m["re"] = re_
            f.write(json.dumps(m) + "\n")
    (base / "backlog").mkdir(exist_ok=True)
    (base / "backlog" / "Add a retry-budget dashboard panel.md").write_text(
        "Per-tenant retry budget usage, from the postmortem follow-ups.\n")


def main(root: str) -> None:
    base = Path(root).expanduser()
    for rel, text in SAMPLES.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        print(f"wrote {p}")
    seed_board(base)
    print(f"\n{len(SAMPLES)} sample files, {len(SESSIONS)} sessions on the board, under {base}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/inbox-demo")
