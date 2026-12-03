// Minimal, safe Markdown for agent chat messages. Everything is HTML-escaped FIRST; only a small whitelist of
// constructs is turned back into tags: paragraphs, line breaks, headings, bullet/numbered lists, tables, fenced
// code, inline code, bold, italic and http(s) links. No raw HTML, no images, no other URL schemes.
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const FENCE = /^\s*```/;
const HEADING = /^(#{1,4})\s+(.*)$/;
const BULLET = /^\s*[-*•]\s+/;
const NUMBER = /^\s*\d+[.)]\s+/;
const ROW = /^\s*\|.*\|\s*$/;
const RULE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const isTable = (lines, i) => ROW.test(lines[i]) && i + 1 < lines.length && RULE.test(lines[i + 1]);
const isBlockStart = (l) => FENCE.test(l) || HEADING.test(l) || BULLET.test(l) || NUMBER.test(l);

function fmt(s) {
  let h = esc(s);
  h = h.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g,
    (_, text, url) => `<a href="${url}" target="_blank" rel="noopener noreferrer nofollow">${text}</a>`);
  h = h.replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>");
  h = h.replace(/(^|[^*\w])\*([^*\s](?:[^*\n]*?[^*\s])?)\*(?![*\w])/g, "$1<em>$2</em>");
  return h;
}

function inline(s) {
  return s.split(/(`[^`\n]+`)/).map((part) =>
    part.length > 2 && part.startsWith("`") && part.endsWith("`") ? `<code>${esc(part.slice(1, -1))}</code>` : fmt(part)).join("");
}

// GitHub-style table: header row, a |---|:--:| rule, then rows. Cells split on | outside code spans.
const cells = (l) => {
  const out = []; let cur = "", code = false;
  for (const ch of l.trim().replace(/^\|/, "").replace(/\|$/, "")) {
    if (ch === "`") code = !code;
    if (ch === "|" && !code) { out.push(cur.trim()); cur = ""; } else cur += ch;
  }
  out.push(cur.trim());
  return out;
};

function table(lines, i) {
  const head = cells(lines[i]);
  const align = cells(lines[i + 1]).map((c) => (c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : ""));
  const attr = (k) => (align[k] ? ` style="text-align:${align[k]}"` : "");
  const row = (cs, tag) => `<tr>${head.map((_, k) => `<${tag}${attr(k)}>${inline(cs[k] ?? "")}</${tag}>`).join("")}</tr>`;
  i += 2;
  const body = [];
  while (i < lines.length && ROW.test(lines[i])) body.push(row(cells(lines[i++]), "td"));
  return [`<div class="table"><table><thead>${row(head, "th")}</thead><tbody>${body.join("")}</tbody></table></div>`, i];
}

function list(lines, i, re, tag) {
  const items = [];
  while (i < lines.length && re.test(lines[i])) items.push(lines[i++].replace(re, ""));
  return [`<${tag}>${items.map((x) => `<li>${inline(x)}</li>`).join("")}</${tag}>`, i];
}

export function md(src) {
  const lines = String(src ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (FENCE.test(line)) {
      const buf = [];
      i++;
      while (i < lines.length && !FENCE.test(lines[i])) buf.push(lines[i++]);
      i++; // closing fence (or end of text)
      out.push(`<pre><code>${esc(buf.join("\n"))}</code></pre>`);
      continue;
    }
    const h = line.match(HEADING);
    if (h) {
      const n = Math.min(h[1].length + 2, 6);
      out.push(`<h${n}>${inline(h[2])}</h${n}>`);
      i++;
      continue;
    }
    if (isTable(lines, i)) { let html; [html, i] = table(lines, i); out.push(html); continue; }
    if (BULLET.test(line)) { let html; [html, i] = list(lines, i, BULLET, "ul"); out.push(html); continue; }
    if (NUMBER.test(line)) { let html; [html, i] = list(lines, i, NUMBER, "ol"); out.push(html); continue; }
    if (!line.trim()) { i++; continue; }
    const para = [];
    while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i]) && !isTable(lines, i)) para.push(lines[i++]);
    out.push(`<p>${para.map(inline).join("<br>")}</p>`);
  }
  return out.join("");
}
