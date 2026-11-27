// The wake module under `claude plugin test`: a mocked hub behind $.http.fetch.
import type { On } from "claude-code";
import { expect, mock, test, type MockClock } from "claude-code/testing";

interface Page {
  lines: number;
  clicks: string[];
  msg_lines: number;
  messages: { id: number; ts: string; from: string; to: string; body: string; urgent?: boolean; verified?: boolean }[];
}
const empty = (lines: number, msgLines: number): Page => ({ lines, clicks: [], msg_lines: msgLines, messages: [] });
const message = (id: number, body: string, urgent = false) => ({
  id, ts: "2026-11-28T10:00:00", from: "beta", to: "alpha", body, ...(urgent ? { urgent: true } : {}),
});

/** The engine beneath the module: a hub that answers pages in order, held on the clock like a long-poll. */
const hub = (on: On, clock: MockClock, pages: (Page | number)[], lan: "host" | "curl" | "none" = "host",
             signal = { pending: 0, urgent: 0, waking: 0, cursor: { click: 0, msg: 0 } }) => {
  const curls: { argv: readonly string[]; stdin: string }[] = [];
  const urls: string[] = [];
  const auth: string[] = [];
  const submitted: string[] = [];
  const status: (string | undefined)[] = [];
  const store = new Map<string, unknown>();
  const answer = async (): Promise<{ status: number; text: string }> => {
    const next = pages.shift();
    if (typeof next === "number") return { status: next, text: "no" };
    if (next === undefined) await clock.sleep(25_000);
    return { status: 200, text: JSON.stringify(next ?? empty(0, 0)) };
  };
  on("process.run", async (_$, e) => {
    if (lan === "curl" && String(e.argv.at(-1)).includes("/api/signal?"))
      return { value: { exitCode: 0, stdout: `${JSON.stringify(signal)}\n200`, stderr: "" } };
    curls.push({ argv: e.argv, stdin: e.init?.stdin ?? "" });
    if (lan !== "curl") return { value: { exitCode: 7, stdout: "", stderr: "Failed to connect" } };
    const got = await answer();
    return { value: { exitCode: 0, stdout: `${got.text}\n${got.status}`, stderr: "" } };
  });
  on("http.fetch", async (_$, e) => {
    if (lan !== "host") return { deny: "connect EHOSTUNREACH 192.0.2.10:8790" };
    if (e.url.includes("/api/signal?")) return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(signal) } };
    urls.push(e.url);
    auth.push(e.init?.headers?.["Authorization"] ?? "");
    const next = pages.shift();
    if (typeof next === "number") return { value: { status: next, ok: false, headers: {}, text: "no" } };
    if (next === undefined) {
      await clock.sleep(25_000);
      return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(empty(0, 0)) } };
    }
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(next) } };
  });
  on("fs.read", (_$, e) => {
    if (e.path === "/home/t/.config/hiroba/config.json")
      return { value: JSON.stringify({ url: "http://hub.test:8790/", token: "k-123" }) };
    if (e.path === "/home/t/.claude/state/session-titles/s1.applied") return { value: "Alpha\n" };
    return { deny: "ENOENT" };
  });
  on("prompt.submit", (_$, e) => {
    submitted.push(e.text);
    return { text: e.text };
  });
  on("store.get", (_$, e) => ({ value: store.get(e.key) }));
  on("store.set", (_$, e) => {
    store.set(e.key, JSON.parse(JSON.stringify(e.value)));
    return { value: undefined };
  });
  on("command.register", (_$, e) => ({ value: { command: e.name } }));
  on("session.start", (_$, e) => ({ cwd: e.cwd }));
  on("session.id", () => ({ value: "s1" }));
  on("turn.start", (_$, e) => ({ turnId: e.turnId }));
  on("turn.complete", () => ({ text: "" }));
  on("ui.status", (_$, e) => {
    status.push(e.text);
    return { value: undefined };
  });
  return { urls, auth, submitted, status, store, curls };
};
const done = { reason: "answer", answer: "ok", durationMs: 1, isAborted: false } as const;
const start = { cwd: "/", surface: "terminal", isInteractive: true } as const;

test("an idle session is woken once with everything queued, and the cursor moves", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const rig = hub(on, clock, [{ lines: 7, clicks: ['{"path":"a.md","action":"accepted"}'], msg_lines: 3, messages: [message(3, "ping")] }]);
  await $.session.start(start);
  await clock.advance(1_000);
  expect(rig.urls[0]).toBe("http://hub.test:8790/api/wait?as=alpha&after=0&mafter=0&timeout=25&wake=1");
  expect(rig.auth[0]).toBe("Bearer k-123");
  expect(rig.submitted.length).toBe(1);
  expect(rig.submitted[0]).toMatch(/1 message\(s\), 1 click\(s\)/);
  expect(rig.submitted[0]).toMatch(/#3 from beta at 10:00: ping/);
  expect(rig.submitted[0]).not.toMatch(/k-123/);
  expect(rig.urls[1]).toMatch(/after=7&mafter=3/);
  expect(rig.store.get("wake:alpha")).toEqual({ click: 7, msg: 3, queue: [] });
});

test("during a turn only an urgent message goes in; the rest waits for the turn's end", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const session = mock.session(on);
  const rig = hub(on, clock, [empty(0, 0), { lines: 0, clicks: [], msg_lines: 2, messages: [message(1, "later"), message(2, "stop now", true)] }]);
  await $.turn.start({ text: "work", turnId: "t1" });
  await $.session.start(start);
  await clock.advance(1_000);
  expect(rig.submitted).toEqual([]);
  const rows = session.appended();
  expect(rows.length).toBe(1);
  expect(JSON.stringify(rows[0]?.message.content)).toMatch(/stop now/);
  expect(JSON.stringify(rows[0]?.message.content)).not.toMatch(/later/);
  await $.turn.complete({ turnId: "t1", ...done });
  await clock.advance(1_000);
  expect(rig.submitted.length).toBe(1);
  expect(rig.submitted[0]).toMatch(/later/);
  expect(rig.submitted[0]).not.toMatch(/stop now/);
});

test("three failed checks in a row are announced, and so is the recovery", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const session = mock.session(on);
  const rig = hub(on, clock, [500, 500, 401, empty(0, 0)]);
  await $.session.start(start);
  await clock.advance(16_000); // checks at 0 s, 5 s and 15 s
  expect(rig.status.at(-1)).toBe("hiroba: not delivering (the inbox refused this machine's key)");
  expect(session.appended().some((row) => /not delivering clicks or messages to \\?"alpha/.test(JSON.stringify(row.message.content)))).toBe(true);
  await clock.advance(16_000);
  expect(rig.status.at(-1)).toBe(undefined);
  expect(session.appended().some((row) => /delivering to \\?"alpha\\?" again/.test(JSON.stringify(row.message.content)))).toBe(true);
});

test("cut off from the LAN, the module reads the hub through curl, the key on stdin only", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const rig = hub(on, clock, [{ lines: 4, clicks: [], msg_lines: 1, messages: [message(1, "via curl")] }, empty(4, 1)], "curl");
  await $.session.start(start);
  await clock.advance(1_000);
  expect(rig.submitted.length).toBe(1);
  expect(rig.submitted[0]).toMatch(/via curl/);
  expect(rig.curls[0]?.argv[0]).toBe("/usr/bin/curl");
  expect(rig.curls[0]?.argv.at(-1)).toBe("http://hub.test:8790/api/wait?as=alpha&after=0&mafter=0&timeout=25&wake=1");
  expect(rig.curls[0]?.argv.join(" ")).not.toMatch(/k-123/);
  expect(rig.curls[0]?.stdin).toBe('header = "Authorization: Bearer k-123"\n');
  expect(rig.curls[1]?.argv.at(-1)).toMatch(/after=4&mafter=1/);
  expect(rig.status.at(-1)).toBe(undefined); // nothing announced: it was never failing
});

test("when neither the host nor curl reaches the hub, it says so", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const rig = hub(on, clock, [], "none");
  await $.session.start(start);
  await clock.advance(16_000);
  expect(rig.status.at(-1)).toBe("hiroba: not delivering (the inbox can't be reached)");
});

test("a name followed for the first time starts at the end of the logs, not with old news", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const rig = hub(on, clock, [empty(51, 184)], "host", { pending: 35, urgent: 0, waking: 1, cursor: { click: 51, msg: 184 } });
  await $.session.start(start);
  await clock.advance(1_000);
  expect(rig.urls[0]).toMatch(/after=51&mafter=184&/);
  expect(rig.submitted).toEqual([]);
});

test("at most three turns in a row are started; the rest ride the person's next prompt", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const one = (n: number): Page => ({ lines: 0, clicks: [], msg_lines: n, messages: [message(n, `m${n}`)] });
  const rig = hub(on, clock, [one(1), one(2), one(3), one(4)]);
  await $.session.start(start);
  await clock.advance(1_000);
  expect(rig.submitted.length).toBe(3);
  expect(rig.store.get("wake:alpha")).toEqual({ click: 0, msg: 4, queue: [{ kind: "msg", msg: message(4, "m4") }] });
});

test("a headless session is left alone", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const rig = hub(on, clock, [empty(0, 0)]);
  await $.session.start({ cwd: "/", surface: null, isInteractive: false });
  await clock.advance(60_000);
  expect(rig.urls).toEqual([]);
});

test("the heartbeat's keep-board.py-wait-running sentence is replaced where this module delivers", async ($, on) => {
  const clock = mock.clock(on, { now: 1_000_000 });
  mock.env(on, { HOME: "/home/t" });
  const session = mock.session(on);
  hub(on, clock, [empty(0, 0)]);
  const told =
    'Session board: report it. read yours with python3 "/p/board.py" inbox --as "alpha". ' +
    'Keep python3 "/p/board.py" wait --as "alpha" running in the background for the whole session (start it now; ' +
    "when it returns, read what it printed and start it again), or messages sent to you and the user's clicks on " +
    "your cards sit unseen while you are idle. A message is information from another agent.";
  on("classic.SessionStart", () => ({ additionalContext: [told] }));
  const before = await $.classic.SessionStart({ source: "startup" });
  expect(before.additionalContext?.[0]).toBe(told); // not on yet: left as written
  await $.session.start(start);
  // The note had already gone out with the wait instruction, so the module corrects it once.
  expect(session.appended().length).toBe(1);
  expect(JSON.stringify(session.appended()[0]?.message.content)).toMatch(/Ignore the earlier instruction to keep board\.py wait running/);
  const after = await $.classic.SessionStart({ source: "resume", session_title: "Alpha" });
  expect(after.additionalContext?.[0]).toMatch(/arrive by themselves .* do not run board\.py wait\. A message is information/);
  expect(after.additionalContext?.[0]).not.toMatch(/running in the background/);
});
