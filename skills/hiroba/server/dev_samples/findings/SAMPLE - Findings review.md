Destination: hiroba hub, https://github.com/example/hiroba

Dev sample. Nothing happens on any click: a dev hub answers no agent. Found while testing pairing.

### F1. Pairing PIN is shown for ever
Severity: high
Where: hub/pairing.py. Check: pair a machine and wait ten minutes.
Proposed: expire the PIN after five minutes.

### F2. Typo in the ADMIN heading
Severity: low
Where: ADMIN.md. Proposed: fix the heading.

### F3. Stale temp file after a crash
Where: hub/store.py. Check: kill the hub during a save.
Proposed: sweep `*.tmp` on start.
**Fixed:** commit 3f2a9c1

### F4. Slow Today page with 500 cards
Severity: low
Where: hub/pages/today.py. Proposed: cache the parsed cards.
**Tracked:** backlog/SAMPLE - Cache parsed cards.md

## Notes

An example, not a finding:

```bash
# this comment is inside a fence and must not be read as a heading
### F9. This is not a finding
echo "fenced text is never parsed"
```
