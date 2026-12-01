Destination: #sample-channel (C0SAMPLE) https://example.slack.com/archives/C0SAMPLE/p1700000000000100

> Dev sample. Nothing happens on any click: a dev hub answers no agent, and nothing is ever sent.

## Draft (markdown)

@Ana the fix is in, see https://github.com/example/repo/pull/42. I ran `make test` and it passes; the retry now backs off, as agreed.

Second message: the rollout starts tomorrow at 10:00.

## Slack (mrkdwn)

```
<@U0SAMPLE1> the fix is in, see <https://github.com/example/repo/pull/42|#42>. I ran `make test` and it passes; the retry now backs off, as agreed.
> quoted line from the thread
*Bold*, _italic_, ~gone~ and :white_check_mark: done.
--- thread reply ---
Second message: the rollout starts tomorrow at 10:00. <!here> shout if that clashes with anything.
```
