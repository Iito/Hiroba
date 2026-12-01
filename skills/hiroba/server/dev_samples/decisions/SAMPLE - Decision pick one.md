Destination: https://github.com/example/repo/pull/412

**Dev sample. Nothing happens on any click: a dev hub answers no agent.**

**Go = the chosen path starts; nothing else changes (this sample does nothing).**

## Decision

The cache layer is the last thing blocking the 3.0 release. Context lives in [the design doc](https://example.com/design) and #412. Readers still hit the old store on every request, so the choices below differ mostly in how much risk they carry across the release week. Last month's numbers show p99 latency at 480 ms with the old layer and 210 ms with the new one in staging, with the same traffic replayed. The old layer costs about two engineer-days a month to keep alive, and the new one has not yet seen a full billing cycle.

Options:

- **(a) Keep the old cache layer for one more release and migrate the readers behind a flag first, then drop it once the dashboards stay green for a week without any manual restarts or hotfixes.** The safest route. Readers move one service at a time, see [the rollout plan](https://example.com/plan) for the order, and the old layer stays as a fallback until the flag is deleted in 3.1.
- **(b) Cut over now.** One deploy, one rollback point. Faster, but a bad hour in release week means the whole fleet falls back together.
- **(c) Do nothing yet.** Ship 3.0 with the old layer and revisit after the holidays. No work now, but the debt keeps growing.

**Recommendation: (a).** It costs one extra release but never puts the whole fleet at risk.

## Context

Related cards: none in this sample. The rollout flag is `cache.readers.v2`.
