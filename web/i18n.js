// UI translation layer. The app renders English; in Chinese mode this rewrites interface text in place.
// Only exact interface strings (and patterns) are translated. Chat messages, user input and chat titles are never
// touched, so nothing the user or the agent wrote is changed. Inside a chat message, only elements marked
// data-i18n are interface text (fixed notices written by Wisp itself, the "From your background task" line).
const SKIP = ".msg, textarea, script, style, [data-no-i18n]";
const ATTRS = ["placeholder", "aria-label", "title"];
const state = { lang: "en", dict: {}, rules: [], observer: null };

function skipped(el) {
  const s = el.closest(SKIP);
  if (!s) return false;
  const ok = el.closest("[data-i18n]");
  return !(ok && s.contains(ok) && !ok.closest("textarea, script, style, [data-no-i18n]"));
}

function tr(text, depth = 0) {
  const key = text.trim();
  if (!key) return text;
  let out = state.dict[key];
  if (out === undefined && depth < 4) {
    for (const [re, rep] of state.rules) {
      const g = key.match(re);
      if (g) {  // fill $1..$9 with the captured text, itself translated (dictionary or pattern); $$ is "$".
        // $!1..$!9 keep the captured text exactly as it is: text to type, control and window names on approval
        // cards must show what will really happen, even when they happen to look like interface text.
        out = rep.replace(/\$(\$|!?\d)/g, (_, x) => {
          if (x === "$") return "$";
          const v = g[x.replace("!", "")];
          return v === undefined ? "" : (x[0] === "!" ? v : tr(v, depth + 1));
        });
        break;
      }
    }
  }
  return out === undefined ? text : text.replace(key, () => out);  // a function: "$&" in the text stays literal
}

function translateNode(root) {
  if (state.lang !== "zh" || !root) return;
  if (root.nodeType === Node.TEXT_NODE) {
    const p = root.parentElement;
    if (p && !skipped(p)) {
      const v = tr(root.nodeValue);
      if (v !== root.nodeValue) root.nodeValue = v;
    }
    return;
  }
  if (root.nodeType !== Node.ELEMENT_NODE) return;
  for (const el of [root, ...root.querySelectorAll("*")]) {  // attributes (placeholders, labels) are always UI
    for (const a of ATTRS) {
      const v = el.getAttribute(a);
      if (v) { const t = tr(v); if (t !== v) el.setAttribute(a, t); }
    }
  }
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.parentElement && !skipped(n.parentElement)) {
      const v = tr(n.nodeValue);
      if (v !== n.nodeValue) n.nodeValue = v;
    }
  }
}

export async function setLang(lang) {
  const next = lang === "zh" ? "zh" : "en";
  document.documentElement.lang = next === "zh" ? "zh-CN" : "en";
  if (next === state.lang) return;
  state.lang = next;
  if (next === "zh" && !Object.keys(state.dict).length) {
    useDictionary(await fetch("/static/i18n/zh.json").then((r) => r.json()));
  }
  if (next === "zh") {
    translateNode(document.body);
    if (!state.observer) {
      state.observer = new MutationObserver((muts) => {
        for (const m of muts) {
          if (m.type === "characterData") translateNode(m.target);
          else if (m.type === "attributes") translateNode(m.target);
          else m.addedNodes.forEach(translateNode);
        }
      });
    }
    state.observer.observe(document.body, { childList: true, subtree: true, characterData: true,
      attributes: true, attributeFilter: ATTRS });
  } else if (state.observer) {
    state.observer.disconnect();
    location.reload(); // simplest way back to the original English text
  }
}

export const t = (s) => (state.lang === "zh" ? tr(s) : s);

// The dictionary lookup itself, on a given dictionary (setLang loads zh.json through this; tests call it directly).
export function useDictionary(d) {
  state.dict = d.strings || {};
  state.rules = (d.patterns || []).map(([re, rep]) => [new RegExp(`^${re}$`), rep]);
}
export const translate = (s) => tr(s);
