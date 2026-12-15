// Platform previews for the inbox: Slack mrkdwn as the Slack client shows it, and WhatsApp text.
// slackRender(text, opts) -> HTML string. opts: {names: {U123: "Ana"}, sender: "Sam", time: "now"}.
// Rules follow Slack's formatting reference: <...> tokens (mentions, links, special mentions) are
// parsed before any styling, styling never applies inside code or tokens, and *bold* / _italic_ /
// ~strike~ only open after a non-word character and close before one, so snake_case and 2*3*4 stay plain.
// A line "--- thread reply ---" (or "--- next message ---") splits the text into separate messages.
(function (root) {
  "use strict";

  const EMOJI = {
    thread: "🧵", eyes: "👀", white_check_mark: "✅", heavy_check_mark: "✔️", x: "❌", warning: "⚠️",
    rotating_light: "🚨", fire: "🔥", tada: "🎉", rocket: "🚀", pray: "🙏", bow: "🙇", thumbsup: "👍",
    "+1": "👍", thumbsdown: "👎", "-1": "👎", ok_hand: "👌", raised_hands: "🙌", clap: "👏", wave: "👋",
    muscle: "💪", point_right: "👉", point_up: "☝️", smile: "😄", slightly_smiling_face: "🙂",
    sweat_smile: "😅", joy: "😂", thinking_face: "🤔", grimacing: "😬", sob: "😭", cry: "😢",
    heart: "❤️", bulb: "💡", memo: "📝", pushpin: "📌", link: "🔗", lock: "🔒", key: "🔑", mag: "🔍",
    chart_with_upwards_trend: "📈", chart_with_downwards_trend: "📉", bar_chart: "📊", calendar: "📅",
    hourglass: "⌛", hourglass_flowing_sand: "⏳", stopwatch: "⏱️", alarm_clock: "⏰", bell: "🔔",
    construction: "🚧", hammer_and_wrench: "🛠️", wrench: "🔧", gear: "⚙️", package: "📦", bug: "🐛",
    sparkles: "✨", boom: "💥", zap: "⚡", red_circle: "🔴", large_green_circle: "🟢",
    large_yellow_circle: "🟡", large_blue_circle: "🔵", white_circle: "⚪", black_circle: "⚫",
    arrow_right: "➡️", arrow_left: "⬅️", arrow_up: "⬆️", arrow_down: "⬇️", repeat: "🔁",
    question: "❓", exclamation: "❗", heavy_plus_sign: "➕", heavy_minus_sign: "➖", no_entry: "⛔",
    information_source: "ℹ️", speech_balloon: "💬", mega: "📣", loudspeaker: "📢", dart: "🎯",
    coffee: "☕", sunny: "☀️", moon: "🌙", star: "⭐", "100": "💯", ghost: "👻", skull: "💀",
    a: "🅰️", b: "🅱️", one: "1️⃣", two: "2️⃣", three: "3️⃣", four: "4️⃣", five: "5️⃣",
  };

  function esc(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  // Slack text arrives with &, < and > escaped as entities; show them as the characters.
  function unent(s) {
    return s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
  }
  function safeUrl(u) {
    return /^(https?:|mailto:)/i.test(u) ? u : "";
  }

  function token(inner, names) {
    // <@U123>, <@U123|name>, <#C123|name>, <!here>, <!subteam^S1|@team>, <!date^...|fallback>, <url|label>, <url>
    let m;
    if ((m = inner.match(/^@([UW][A-Z0-9]+)(?:\|(.+))?$/))) {
      return `<span class="sl-m">@${esc(names[m[1]] || m[2] || m[1])}</span>`;
    }
    if ((m = inner.match(/^#(C[A-Z0-9]+)(?:\|(.*))?$/))) {
      return `<span class="sl-m">#${esc(m[2] || m[1])}</span>`;
    }
    if ((m = inner.match(/^!subteam\^[A-Z0-9]+(?:\|(.+))?$/))) {
      const h = (m[1] || "group").replace(/^@/, "");
      return `<span class="sl-m">@${esc(h)}</span>`;
    }
    if ((m = inner.match(/^!(here|channel|everyone)(?:\|.*)?$/))) {
      return `<span class="sl-m sl-hi">@${m[1]}</span>`;
    }
    if ((m = inner.match(/^!date\^[^|]*\|(.+)$/))) {
      return esc(unent(m[1]));
    }
    if ((m = inner.match(/^([a-z][a-z0-9+.-]*:[^|]+)(?:\|(.+))?$/i))) {
      const url = safeUrl(unent(m[1]));
      const label = m[2] !== undefined ? m[2] : m[1].replace(/^mailto:/i, "");
      if (!url) return esc("<" + unent(inner) + ">");
      return { url, label };  // label is styled like text (Slack allows *bold* in link text)
    }
    return null;
  }

  // Inline styling for a run of plain text (no code, no tokens). Returns HTML.
  function style(t) {
    let h = esc(t);
    const B = "(^|[^\\w*_~`])";
    const E = "(?=$|[^\\w])";
    h = h.replace(new RegExp(B + "\\*(\\S(?:[^*\\n]*?\\S)?)\\*" + E, "g"), "$1<b>$2</b>");
    h = h.replace(new RegExp(B + "_(\\S(?:[^_\\n]*?\\S)?)_" + E, "g"), "$1<i>$2</i>");
    h = h.replace(new RegExp(B + "~(\\S(?:[^~\\n]*?\\S)?)~" + E, "g"), "$1<s>$2</s>");
    h = h.replace(/:([a-z0-9_+-]+):/g, (m, n) => (EMOJI[n] ? `<span class="sl-e" title=":${n}:">${EMOJI[n]}</span>` : `<span class="sl-ec">:${n}:</span>`));
    return h;
  }

  // Bare URLs Slack would auto-link.
  function autolinks(t, out) {
    const re = /\bhttps?:\/\/[^\s<>]+[^\s<>.,;:!?)\]'"]/g;
    let last = 0, m;
    while ((m = re.exec(t))) {
      if (m.index > last) out.push({ text: t.slice(last, m.index) });
      out.push({ html: `<a href="${esc(m[0])}" target="_blank" rel="noopener">${esc(m[0])}</a>` });
      last = re.lastIndex;
    }
    if (last < t.length) out.push({ text: t.slice(last) });
  }

  // One line of a message (code blocks are handled before this).
  function inline(line, names) {
    const parts = [];
    let i = 0;
    while (i < line.length) {
      const c = line[i];
      if (c === "`") {
        const j = line.indexOf("`", i + 1);
        if (j > i + 1) {
          parts.push({ html: `<code class="sl-c">${esc(unent(line.slice(i + 1, j)))}</code>` });
          i = j + 1;
          continue;
        }
      }
      if (c === "<") {
        const j = line.indexOf(">", i + 1);
        if (j > i + 1) {
          const t = token(line.slice(i + 1, j), names);
          if (t && typeof t === "object") {
            parts.push({ html: `<a href="${esc(t.url)}" target="_blank" rel="noopener">${style(unent(t.label))}</a>` });
            i = j + 1;
            continue;
          }
          if (typeof t === "string") {
            parts.push({ html: t });
            i = j + 1;
            continue;
          }
        }
      }
      // plain run up to the next ` or <
      let j = i + 1;
      while (j < line.length && line[j] !== "`" && line[j] !== "<") j++;
      autolinks(unent(line.slice(i, j)), parts);
      i = j;
    }
    // Merge adjacent text so styling can span a code-free run, then style it.
    let html = "", buf = "";
    for (const p of parts) {
      if (p.text !== undefined) buf += p.text;
      else {
        html += style(buf) + p.html;
        buf = "";
      }
    }
    return html + style(buf);
  }

  function body(text, names) {
    const out = [];
    // ```code``` blocks first: Slack keeps everything inside verbatim, including the first line.
    const chunks = text.split(/```/);
    let quoteRest = false;
    chunks.forEach((chunk, n) => {
      if (n % 2 === 1 && n < chunks.length - 1) {
        out.push(`<pre class="sl-pre">${esc(unent(chunk.replace(/^\n/, "").replace(/\n$/, "")))}</pre>`);
        return;
      }
      if (n % 2 === 1) chunk = "```" + chunk;  // unclosed fence: plain text
      // a code block is its own block: drop the newline that separates it from the text around it
      if (n > 0) chunk = chunk.replace(/^\n/, "");
      if (n + 1 < chunks.length - 1) chunk = chunk.replace(/\n$/, "");  // a closed code block follows
      const lines = chunk.split("\n");
      const html = [];
      let quote = [];
      const flush = () => {
        if (quote.length) html.push(`<blockquote class="sl-q">${quote.join("<br>")}</blockquote>`);
        quote = [];
      };
      lines.forEach((l) => {
        if (quoteRest) return quote.push(inline(l, names));
        let m;
        if ((m = l.match(/^(?:&gt;|>){3}\s?(.*)$/))) {
          quoteRest = true;
          return quote.push(inline(m[1], names));
        }
        if ((m = l.match(/^(?:&gt;|>)\s?(.*)$/))) return quote.push(inline(m[1], names));
        flush();
        html.push(inline(l, names));
      });
      flush();
      // join plain lines with <br>, but don't add breaks around block elements
      let s = "";
      html.forEach((h, k) => {
        const block = h.startsWith("<blockquote");
        const prevBlock = k > 0 && html[k - 1].startsWith("<blockquote");
        if (k > 0 && !block && !prevBlock) s += "<br>";
        s += h;
      });
      out.push(s);
    });
    return out.join("");
  }

  const SPLIT = /^\s*-{3}\s*(thread reply|reply in thread|next message|new message)\s*-{3}\s*$/im;

  function slackRender(text, opts) {
    opts = opts || {};
    const names = opts.names || {};
    const sender = opts.sender || "You";
    const initials = sender.split(/\s+/).map((w) => w[0] || "").join("").slice(0, 2).toUpperCase() || "Y";
    const src = String(text || "").replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "");
    const msgs = [];
    let rest = src, label = "";
    for (;;) {
      const m = rest.match(SPLIT);
      if (!m) {
        msgs.push({ label, text: rest });
        break;
      }
      msgs.push({ label, text: rest.slice(0, m.index).replace(/\n+$/, "") });
      label = /thread|reply/i.test(m[1]) ? "Reply in thread" : "";
      rest = rest.slice(m.index + m[0].length).replace(/^\n+/, "");
    }
    return msgs
      .filter((m) => m.text.trim() || msgs.length === 1)
      .map((m) =>
        `<div class="sl-msg${m.label ? " sl-reply" : ""}">` +
        (m.label ? `<div class="sl-lbl">${esc(m.label)}</div>` : "") +
        `<div class="sl-av">${esc(initials)}</div><div class="sl-main">` +
        `<div class="sl-hd"><b>${esc(sender)}</b><span>${esc(opts.time || "now")}</span></div>` +
        `<div class="sl-body">${body(m.text, names)}</div></div></div>`)
      .join("");
  }

  // WhatsApp: *bold* _italic_ ~strike~ ```mono```, `code`, "> " quotes, bare links. One chat bubble.
  function whatsappRender(text) {
    const src = String(text || "").replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "");
    const parts = src.split(/```/);
    const html = parts.map((chunk, n) => {
      if (n % 2 === 1 && n < parts.length - 1) return `<span class="wa-mono">${esc(chunk)}</span>`;
      return chunk.split("\n").map((l) => {
        const q = l.match(/^>\s?(.*)$/);
        const segs = [];
        autolinks(q ? q[1] : l, segs);
        const inner = segs.map((p) => (p.text !== undefined ? style(p.text) : p.html)).join("")
          .replace(/`([^`]+)`/g, '<code class="wa-c">$1</code>');
        return q ? `<span class="wa-q">${inner}</span>` : inner;
      }).join("<br>");
    }).join("");
    return `<div class="wa-msg">${html}<span class="wa-t">now ✓✓</span></div>`;
  }

  // Email: the text as Gmail, Outlook or Apple Mail frames it. A leading block of `Subject:`, `From:`, `To:`,
  // `Cc:` lines (up to the first blank line) becomes the header; the rest is the plain-text body, links kept.
  // The client is a data attribute on the frame, switched by the buttons (remembered in localStorage).
  const MAIL_CLIENTS = [["gmail", "Gmail"], ["outlook", "Outlook"], ["apple", "Apple Mail"]];
  function mailClient(want) {
    if (!want && typeof localStorage !== "undefined") {
      try { want = localStorage.getItem("hiroba.mailclient"); } catch (e) { want = ""; }
    }
    return MAIL_CLIENTS.some((c) => c[0] === want) ? want : "gmail";
  }
  function emailRender(text, opts) {
    opts = opts || {};
    const lines = String(text || "").replace(/\r\n/g, "\n").replace(/^\n+/, "").split("\n");
    const head = {};
    let i = 0;
    while (i < lines.length) {
      const m = lines[i].match(/^(subject|from|to|cc|bcc):[ \t]*(.*)$/i);
      if (!m) break;
      head[m[1].toLowerCase()] = m[2].trim();
      i++;
    }
    if (!Object.keys(head).length) i = 0;
    const body = lines.slice(i).join("\n").replace(/^\n+|\n+$/g, "");
    const segs = [];
    autolinks(body, segs);
    const bodyHtml = segs.map((p) => (p.text !== undefined ? esc(p.text) : p.html)).join("");
    const sender = head.from || opts.sender || "You";
    const to = head.to || "";
    const cc = head.cc || "";
    const client = mailClient(opts.client);
    const initial = esc((sender.replace(/<.*$/, "").trim()[0] || "?").toUpperCase());
    const buttons = MAIL_CLIENTS.map((c) =>
      `<button type="button" class="em-sw${c[0] === client ? " on" : ""}" data-client="${c[0]}">${c[1]}</button>`).join("");
    return `<div class="em" data-client="${client}"><div class="em-sws">${buttons}</div><div class="em-frame">` +
      `<div class="em-subj">${esc(head.subject || "(no subject)")}</div>` +
      `<div class="em-hd"><div class="em-av">${initial}</div><div class="em-who"><div class="em-from"><b>${esc(sender)}</b>` +
      `<span class="em-date">now</span></div>` +
      `<div class="em-to">to ${esc(to || "recipient")}${cc ? `, cc ${esc(cc)}` : ""}</div></div></div>` +
      `<div class="em-body">${bodyHtml}</div></div></div>`;
  }
  if (typeof document !== "undefined") {
    document.addEventListener("click", (e) => {
      const b = e.target.closest && e.target.closest(".em-sw");
      if (!b) return;
      const box = b.closest(".em");
      box.dataset.client = b.dataset.client;
      box.querySelectorAll(".em-sw").forEach((x) => x.classList.toggle("on", x === b));
      try { localStorage.setItem("hiroba.mailclient", b.dataset.client); } catch (err) { /* private mode: not remembered */ }
    });
  }

  // A section can hold several messages: "### Message 1" headings, each body optionally in one
  // ``` or ~~~ fence. Returns [{title, text}]; one untitled message when there are no headings.
  function splitMessages(text) {
    const unfence = (t) => {
      const m = t.trim().match(/^(```|~~~)[a-z]*\n([\s\S]*?)\n\1$/);
      return m ? m[2] : t.replace(/^\n+|\n+$/g, "");
    };
    const src = String(text || "");
    if (!/^###\s+\S/m.test(src)) return [{ title: "", text: unfence(src) }];
    const out = [];
    const re = /^###\s+(.+)$/gm;
    let m, prev = null;
    while ((m = re.exec(src))) {
      if (prev) out.push({ title: prev.title, text: unfence(src.slice(prev.end, m.index)) });
      prev = { title: m[1].trim(), end: re.lastIndex };
    }
    out.push({ title: prev.title, text: unfence(src.slice(prev.end)) });
    return out.filter((x) => x.text.trim());
  }

  // An image the hub itself serves, as the path to load it from, or "": a PNG, JPEG, GIF or WebP given as a path,
  // absolute (/images/<sha>.png, from board.py image) or relative to the card's folder (shots/a.png next to
  // decisions/x.md is /decisions/shots/a.png). Anything that resolves off this origin (a scheme, //host, \\host)
  // is not one. Without the card's path a relative image can't be placed, so it isn't one either.
  function ownImage(src, cardPath, origin) {
    src = String(src || "").trim();
    if (!src || !origin || /^[a-z][a-z0-9+.-]*:/i.test(src)) return "";
    const card = String(cardPath || "");
    if (!/^[\/\\]/.test(src) && !card) return "";
    const dir = card.split("/").slice(0, -1).map(encodeURIComponent).join("/");
    let u;
    try { u = new URL(src, origin + "/" + (dir ? dir + "/" : "")); } catch (e) { return ""; }
    if (u.origin !== origin || !/\.(png|jpe?g|gif|webp)$/i.test(u.pathname)) return "";
    return u.pathname;
  }

  // Drafts quote outside text, so what marked emits is parsed into an inert <template> and only the
  // tags and attributes Markdown needs survive: no event handlers, no styles. A script run here could
  // press Accept. Images from the internet become links, so opening a draft fetches nothing off the hub;
  // images the hub serves (ownImage) show.
  const TAGS = new Set(("a b blockquote br code del details div em h1 h2 h3 h4 h5 h6 hr i img input ins kbd li ol p " +
                        "pre s span strong sub summary sup table tbody td th thead tr ul").split(" "));
  const ATTRS = { a: ["href", "title"], img: ["src", "alt", "title"], code: ["class"], ol: ["start"], details: ["open"],
                  input: ["type", "checked", "disabled"], td: ["align"], th: ["align"] };
  function cleanMd(frag) {
    frag.querySelectorAll("*").forEach((el) => {
      if (!el.isConnected && !frag.contains(el)) return;
      const tag = el.tagName.toLowerCase();
      if (!TAGS.has(tag)) { el.replaceWith(document.createTextNode(el.textContent)); return; }
      const keep = ATTRS[tag] || [];
      [...el.attributes].forEach((a) => { if (!keep.includes(a.name)) el.removeAttribute(a.name); });
      if (tag === "input" && el.getAttribute("type") !== "checkbox") el.remove();
    });
    frag.querySelectorAll("img").forEach((i) => {
      const src = i.getAttribute("src") || "";
      if (/^data:image\/(png|jpe?g|gif|webp);/i.test(src)) return;
      const own = ownImage(src, document.body && document.body.dataset.path, location.origin);
      if (own) { i.setAttribute("src", own); i.setAttribute("loading", "lazy"); return; }
      if (!/^https?:/i.test(src)) { i.remove(); return; }
      const a = document.createElement("a");
      a.href = src; a.textContent = "\u{1F5BC} " + (i.getAttribute("alt") || src);
      i.replaceWith(a);
    });
    frag.querySelectorAll("a[href]").forEach((a) => {
      if (!safeUrl(a.getAttribute("href"))) a.removeAttribute("href");
      else { a.target = "_blank"; a.rel = "noopener"; }
    });
    return frag;
  }

  // The raw HTML GitHub renders in a comment and that can't run anything (<details>, <kbd>, <sub>...).
  // An HTML chunk made only of these tags and plain text passes, and cleanMd still strips every
  // attribute but <details open>; anything else shows as text. HTML comments are hidden, as on GitHub.
  const RAW_TAGS = new Set("b br del details em hr i ins kbd p s sub summary sup strong".split(" "));
  function rawHtml(h) {
    const bare = h.replace(/<!--[\s\S]*?-->/g, "");
    const left = bare.replace(/<\/?([a-z]+)(?:\s+open(?:="[^"<>]*")?)?\s*\/?>/gi, (m, t) => (RAW_TAGS.has(t.toLowerCase()) ? "" : "<"));
    return left.indexOf("<") === -1 ? bare : esc(h);
  }

  // Walks the text outside code, pre and links, replacing what `re` matches with make(match) (a node or a string).
  function eachText(frag, re, make) {
    const doc = frag.ownerDocument || document;
    const walk = doc.createTreeWalker(frag, 4 /* NodeFilter.SHOW_TEXT */);
    const hits = [];
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      if (n.parentElement && n.parentElement.closest("code, pre, a")) continue;
      re.lastIndex = 0;
      if (re.test(n.data)) hits.push(n);
    }
    hits.forEach((n) => {
      const out = doc.createDocumentFragment();
      let last = 0;
      re.lastIndex = 0;
      for (let m = re.exec(n.data); m; m = re.exec(n.data)) {
        const got = make(m);
        if (got === null) continue;
        out.append(n.data.slice(last, m.index), got);
        last = m.index + m[0].length;
      }
      out.append(n.data.slice(last));
      n.replaceWith(out);
    });
  }

  let fnSeq = 0;
  // What GitHub adds on top of Markdown: alerts, emoji shortcodes, @mentions and #refs, footnotes,
  // and the label on a suggested change. Runs on the cleaned fragment; adds only its own classes.
  function githubize(frag, platform) {
    const doc = frag.ownerDocument || document;
    const el = (tag, cls, text) => { const e = doc.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
    frag.querySelectorAll("blockquote").forEach((q) => {
      const p = q.firstElementChild;
      const t = p && p.tagName === "P" ? p.firstChild : null;
      const m = t && t.nodeType === 3 ? t.data.match(/^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*/i) : null;
      if (!m) return;
      const kind = m[1].toLowerCase();
      t.data = t.data.slice(m[0].length);
      if (!t.data && t.nextSibling && t.nextSibling.nodeName === "BR") t.nextSibling.remove();
      if (!p.textContent.trim() && !p.querySelector("*")) p.remove();
      q.className = "gh-alert gh-" + kind;
      q.prepend(el("p", "gh-alert-t", kind[0].toUpperCase() + kind.slice(1)));
    });
    frag.querySelectorAll("pre > code.language-suggestion").forEach((c) => {
      c.parentNode.classList.add("gh-sugg");
      c.parentNode.before(el("div", "gh-sugg-t", "Suggested change"));
    });
    const notes = {};
    frag.querySelectorAll("p").forEach((p) => {
      const t = p.firstChild;
      const m = t && t.nodeType === 3 ? t.data.match(/^\[\^([^\]\s]+)\]:\s*/) : null;
      if (!m) return;
      t.data = t.data.slice(m[0].length);
      notes[m[1]] = p;
    });
    const ids = Object.keys(notes);
    if (ids.length) {
      const pre = "fn" + ++fnSeq + "-";
      const order = [];
      eachText(frag, /\[\^([^\]\s]+)\](?!:)/g, (m) => {
        if (!notes[m[1]]) return null;
        if (!order.includes(m[1])) order.push(m[1]);
        const sup = el("sup", "gh-fnref"), a = el("a", "", String(order.indexOf(m[1]) + 1));
        a.href = "#" + pre + order.indexOf(m[1]);
        sup.append(a);
        return sup;
      });
      const ol = el("ol", "gh-fn");
      ids.forEach((id) => notes[id].remove());
      // numbered in the order they're first cited, as GitHub does; uncited ones last
      order.concat(ids.filter((id) => !order.includes(id))).forEach((id, i) => {
        const li = el("li"); li.id = pre + i; li.append(...notes[id].childNodes); ol.append(li);
      });
      frag.append(el("hr", "gh-fn-hr"), ol);
    }
    eachText(frag, /:([a-z0-9_+-]+):/g, (m) => EMOJI[m[1]] || null);
    // Linear links issue keys (ENG-123) the way GitHub links #123. Only there: elsewhere UTF-8 would match.
    if (platform === "linear")
      eachText(frag, /\b[A-Z][A-Z0-9]{1,9}-\d+\b/g, (m) => el("span", "gh-ref", m[0]));
    eachText(frag, /(^|[^\w`/])(@[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\/[A-Za-z0-9._-]+)?|(?:[A-Za-z0-9-]+\/[A-Za-z0-9._-]+)?#\d+)\b/g, (m) => {
      const f = doc.createDocumentFragment();
      f.append(m[1], el("span", m[2][0] === "@" ? "gh-mention" : "gh-ref", m[2]));
      return f;
    });
    return frag;
  }

  // Markdown as GitHub shows it, as a cleaned fragment ready to insert. Null when marked isn't loaded.
  // Linear's collapsible section: a line "+++ Title", the body, then a line "+++".
  function linearCollapsibles(src) {
    return src.replace(/^\+\+\+[ \t]*(.*)\n([\s\S]*?)^\+\+\+[ \t]*$/gm,
      (m, title, body) => `<details><summary>${esc(title.trim() || "Details")}</summary>\n\n${body}\n</details>\n`);
  }

  function renderGfm(src, platform) {
    const M = root.marked;
    if (!M || !M.Marked || typeof document === "undefined") return null;
    src = String(src || "");
    if (platform === "linear") src = linearCollapsibles(src);
    const html = new M.Marked({ renderer: { html: (t) => rawHtml(t.text) } }).parse(src, { gfm: true, breaks: true });
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    return githubize(cleanMd(tpl.content), platform);
  }

  function safeMarkdown(src, platform) {
    const M = root.marked;
    if (typeof document === "undefined" && M && M.Marked)  // no DOM to clean in (tests under node): all raw HTML as text
      return new M.Marked({ renderer: { html: (t) => esc(t.text) } }).parse(String(src || ""), { gfm: true, breaks: true });
    const frag = renderGfm(src, platform);
    if (!frag) return esc(src);
    const box = document.createElement("div");
    box.append(frag);
    return box.innerHTML;
  }

  function platformRender(fmt, text, opts) {
    const msgs = splitMessages(text);
    if (msgs.length > 1 || msgs[0].title) {
      return msgs.map((x) => `<div class="pv-lbl">${esc(x.title)}</div>` + platformRender(fmt, x.text, opts)).join("");
    }
    text = msgs[0].text;
    if (fmt === "slack") return slackRender(text, opts);
    if (fmt === "whatsapp") return whatsappRender(text);
    if (fmt === "email") return emailRender(text, opts);
    if (fmt === "markdown" && root.marked) return `<div class="md">${safeMarkdown(String(text || ""), (opts || {}).platform)}</div>`;
    return `<pre class="txt">${esc(text)}</pre>`;
  }

  // Which option each bullet of a rendered card is. items: the bullets found in the text, in order, as
  // {l: "a", code: false}; map: the server's parsed options, [[id, letter, question, combinable], ...] in the
  // same order. Bullets inside code, or ahead of a report's Questions heading (before: true), are ignored. Returns the option ids, or null unless the bullets match the
  // server's list exactly (same count, same letters): then the text is left untouched.
  function pairOptionBullets(items, map) {
    const live = (items || []).filter((x) => x && !x.code && !x.before);
    if (!Array.isArray(map) || !map.length || live.length !== map.length) return null;
    for (let i = 0; i < live.length; i++) if (live[i].l !== map[i][1]) return null;
    return map.map((m) => m[0]);
  }

  root.pairOptionBullets = pairOptionBullets;
  root.slackRender = slackRender;
  root.whatsappRender = whatsappRender;
  root.emailRender = emailRender;
  root.platformRender = platformRender;
  root.cleanMd = cleanMd;
  root.ownImage = ownImage;
  root.renderGfm = renderGfm;
  root.splitMessages = splitMessages;
  if (typeof module !== "undefined") module.exports = { pairOptionBullets, slackRender, whatsappRender, emailRender, platformRender, splitMessages, ownImage };
})(typeof window !== "undefined" ? window : globalThis);
