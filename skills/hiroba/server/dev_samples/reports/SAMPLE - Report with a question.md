Destination: hiroba roadmap

**TL;DR:** Dev sample. Teams doubles the auth surface; one question below. Nothing happens on any click.

## Analysis

Long reading, so the page has something to scroll. Teams support needs a new OAuth app, a new webhook receiver, and a second format for previews. Each adds a place where a token can leak.

For illustration, this is what an option looks like in a decision card (it is only an example here, not a question):

- **(a) Looks like an option.** But it is prose in the analysis, so it must stay plain text.

More paragraphs follow so that the Questions heading is far below the top of the page. The numbers: three weeks of work, two reviewers, one extra secret to rotate. Cost per month is small, risk is not.

Another paragraph about alternatives: a bridge bot, a shared inbox, or doing nothing. The bridge bot moves the risk elsewhere; the shared inbox does not fit the review flow.

```mermaid
graph LR
  A[Agent drafts] --> B[Hub holds it]
  B --> C{You decide}
  C -->|Accept| D[Agent sends]
  C -->|Reject| E[Dropped]
```

## Questions

**1. Drop Teams from the roadmap.**

- **(a) Drop.** Close the issue.
- **(b) Keep as a note.** Revisit at 1.0.

**Recommendation: (a).** The cost is high for the number of users.
