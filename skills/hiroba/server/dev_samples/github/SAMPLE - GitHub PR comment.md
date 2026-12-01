Destination: https://github.com/example/repo/pull/42

> Dev sample. Nothing happens on any click: a dev hub answers no agent, and nothing is ever sent.

## Draft (markdown)

Thanks for the PR. Two things before merge.

> [!WARNING]
> This changes the retry backoff for every caller, not only the importer.

```suggestion
delay = min(base * 2 ** attempt, 60)
```

- [x] Tests pass locally
- [ ] Changelog entry
- [ ] Docs for the new `max_delay` option

## GitHub (markdown)

Same text as above.
