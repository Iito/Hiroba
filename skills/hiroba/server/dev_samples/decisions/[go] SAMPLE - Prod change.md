Destination: https://github.com/example/repo/pull/414

**Dev sample. Nothing happens on any click: a dev hub answers no agent.**

Go line: "kubectl rollout restart deploy/readers -n sample-prod"

**Go = restart the readers deployment in the sample prod namespace. Nothing else is touched.**

## Decision

The readers pick up the new cache flag on restart. Traffic is low until 18:00. The restart takes about a minute, one pod at a time.
