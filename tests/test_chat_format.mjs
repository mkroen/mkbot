import test from "node:test";
import assert from "node:assert/strict";
import { renderMarkdown } from "../src/mkbot/api/static/chat-format.mjs";

test("markdown escapes raw HTML and rejects executable links", () => {
  const result = renderMarkdown(
    "<script>alert(1)</script>\n\n[bad](javascript:alert) [safe](https://example.com/?a=1&b=2)",
  );
  assert.ok(!result.includes("<script>"));
  assert.ok(!result.includes('href="javascript:'));
  assert.ok(result.includes('href="https://example.com/?a=1&amp;b=2"'));
  assert.ok(result.includes('rel="noopener noreferrer"'));
});

test("code remains literal and common chat markdown is rendered", () => {
  const result = renderMarkdown(
    '## 标题\n\n**强调** 和 `a < b`\n\n```html\n<img onerror="bad()">\n```\n\n- 一\n- 二',
  );
  assert.ok(result.includes("<strong>强调</strong>"));
  assert.ok(result.includes("<code>a &lt; b</code>"));
  assert.ok(result.includes("&lt;img onerror=&quot;bad()&quot;&gt;"));
  assert.ok(!result.includes("<img"));
  assert.ok(result.includes("<ul><li>一</li><li>二</li></ul>"));
});
