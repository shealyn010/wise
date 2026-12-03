import { test } from "node:test";
import assert from "node:assert/strict";
import { md } from "../../web/markdown.js";

test("basic formatting", () => {
  assert.equal(md("**Bold** and *it* and `x<y`"), "<p><strong>Bold</strong> and <em>it</em> and <code>x&lt;y</code></p>");
  assert.equal(md("# Title"), "<h3>Title</h3>");
  assert.equal(md("- a\n- **b**\n\nnext"), "<ul><li>a</li><li><strong>b</strong></li></ul><p>next</p>");
  assert.equal(md("1. one\n2) two"), "<ol><li>one</li><li>two</li></ol>");
  assert.equal(md("line1\nline2"), "<p>line1<br>line2</p>");
  assert.equal(md(""), "");
  assert.equal(md(null), "");
});

test("the real Qwen calendar reply renders as a list", () => {
  const out = md("这周你的日程安排如下：\n\n*   **11月16日 (周一)** 09:00–09:30：周计划会议\n*   **11月18日 (周三)** 看牙医");
  assert.match(out, /^<p>这周你的日程安排如下：<\/p><ul><li><strong>11月16日 \(周一\)<\/strong>/);
  assert.ok(!out.includes("**"));
});

test("multiplication and lone asterisks are not italic", () => {
  assert.equal(md("2 * 3 * 4"), "<p>2 * 3 * 4</p>");
  assert.equal(md("a*b*c"), "<p>a*b*c</p>");
});

test("raw HTML is always escaped", () => {
  assert.equal(md("<img src=x onerror=alert(1)>"), "<p>&lt;img src=x onerror=alert(1)&gt;</p>");
  assert.equal(md("**<script>alert(1)</script>**"), "<p><strong>&lt;script&gt;alert(1)&lt;/script&gt;</strong></p>");
  assert.equal(md("```\n<script>x</script>\n```"), "<pre><code>&lt;script&gt;x&lt;/script&gt;</code></pre>");
  assert.equal(md("# <b>h</b>"), "<h3>&lt;b&gt;h&lt;/b&gt;</h3>");
});

test("only http(s) links become anchors, and they cannot break out of the attribute", () => {
  assert.equal(md("[x](javascript:alert(1))"), "<p>[x](javascript:alert(1))</p>");
  assert.equal(md("[x](data:text/html,hi)"), "<p>[x](data:text/html,hi)</p>");
  const a = md('[site](https://ex.com/a"onmouseover="alert(1))');
  assert.ok(!a.includes('"onmouseover'), a);
  assert.ok(a.includes('href="https://ex.com/a&quot;onmouseover=&quot;alert(1"'), a);
  assert.equal(md("[docs](https://ex.com/?a=1&b=2)"),
    '<p><a href="https://ex.com/?a=1&amp;b=2" target="_blank" rel="noopener noreferrer nofollow">docs</a></p>');
});

test("code spans are literal", () => {
  assert.equal(md("`**not bold**` **bold**"), "<p><code>**not bold**</code> <strong>bold</strong></p>");
  assert.equal(md("`[x](https://a.b)`"), "<p><code>[x](https://a.b)</code></p>");
});

test("unclosed fence runs to the end", () => {
  assert.equal(md("```\nopen"), "<pre><code>open</code></pre>");
});

test("tables render with alignment, escaping and pipes inside code", () => {
  const src = "看数据：\n| 类型 | 数量 | 占比 |\n|---|---:|:--:|\n| 维修 | 5005 | **99.9%** |\n| <b>x</b> | `a|b` |\n\n后文";
  assert.equal(md(src),
    "<p>看数据：</p><div class=\"table\"><table><thead><tr><th>类型</th><th style=\"text-align:right\">数量</th>" +
    "<th style=\"text-align:center\">占比</th></tr></thead><tbody><tr><td>维修</td><td style=\"text-align:right\">5005</td>" +
    "<td style=\"text-align:center\"><strong>99.9%</strong></td></tr><tr><td>&lt;b&gt;x&lt;/b&gt;</td>" +
    "<td style=\"text-align:right\"><code>a|b</code></td><td style=\"text-align:center\"></td></tr></tbody></table></div><p>后文</p>");
  assert.equal(md("| just a line with pipes |"), "<p>| just a line with pipes |</p>");  // no rule: not a table
});
