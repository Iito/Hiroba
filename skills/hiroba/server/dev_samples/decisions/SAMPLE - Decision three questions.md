Destination: https://github.com/example/repo/pull/413

**Dev sample. Nothing happens on any click: a dev hub answers no agent.**

## Decision

Three questions about the same release. Answer each, then Go.

**1. Which migration path.**

- **(a) Flag first.** Readers move behind a flag, one service at a time.
- **(b) Big bang.** One deploy for everything.

**Recommendation: (a).** Lower risk.

**2. Extras (choose any).**

- **(a) Docs.** Write the migration guide.
- **(b) Tests.** Add load tests against the flagged path.
- **(c) Alerting.** Page on the new layer's error rate.

**Recommendation: (b), with (c).** Cheap and catches regressions.

**3. When to announce.**

- **(a) Before the freeze.** Everyone has a week.
- **(b) After the deploy.** Less noise, less warning.
- **(c) Only on failure.** No announcement unless something breaks.
