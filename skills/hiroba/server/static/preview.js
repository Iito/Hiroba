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

  // Drafts quote outside text, so what marked emits is parsed into an inert <template> and only the
  // tags and attributes Markdown needs survive: no event handlers, no styles. A script run here could
  // press Accept. Images from the internet become links, so opening a draft fetches nothing off the hub.
  const TAGS = new Set(("a b blockquote br code del div em h1 h2 h3 h4 h5 h6 hr i img input li ol p pre s span " +
                        "strong sub sup table tbody td th thead tr ul").split(" "));
  const ATTRS = { a: ["href", "title"], img: ["src", "alt", "title"], code: ["class"], ol: ["start"],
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

  function safeMarkdown(src) {
    const M = root.marked;
    const html = M.Marked ? new M.Marked({ renderer: { html: (t) => esc(t.text) } }).parse(src, { gfm: true, breaks: true })
                          : esc(src);
    if (typeof document === "undefined") return html;
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    cleanMd(tpl.content);
    return tpl.innerHTML;
  }

  function platformRender(fmt, text, opts) {
    const msgs = splitMessages(text);
    if (msgs.length > 1 || msgs[0].title) {
      return msgs.map((x) => `<div class="pv-lbl">${esc(x.title)}</div>` + platformRender(fmt, x.text, opts)).join("");
    }
    text = msgs[0].text;
    if (fmt === "slack") return slackRender(text, opts);
    if (fmt === "whatsapp") return whatsappRender(text);
    if (fmt === "markdown" && root.marked) return `<div class="md">${safeMarkdown(String(text || ""))}</div>`;
    return `<pre class="txt">${esc(text)}</pre>`;
  }

  root.slackRender = slackRender;
  root.whatsappRender = whatsappRender;
  root.platformRender = platformRender;
  root.cleanMd = cleanMd;
  root.splitMessages = splitMessages;
  if (typeof module !== "undefined") module.exports = { slackRender, whatsappRender, platformRender, splitMessages };
})(typeof window !== "undefined" ? window : globalThis);
