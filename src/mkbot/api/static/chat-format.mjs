export function escapeHtml(value = "") {
  return String(value).replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
}

function prose(value) {
  return escapeHtml(value)
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
}

function inline(value) {
  let output = "",
    offset = 0;
  const tokens = /`([^`\n]+)`|\[([^\]\n]+)\]\(([^)\s]+)\)/g;
  for (const match of value.matchAll(tokens)) {
    output += prose(value.slice(offset, match.index));
    if (match[1] !== undefined)
      output += `<code>${escapeHtml(match[1])}</code>`;
    else {
      let safe = false;
      try {
        safe = ["https:", "http:"].includes(new URL(match[3]).protocol);
      } catch {
        /* text only */
      }
      output += safe
        ? `<a href="${escapeHtml(match[3])}" target="_blank" rel="noopener noreferrer">${escapeHtml(match[2])}</a>`
        : escapeHtml(match[0]);
    }
    offset = match.index + match[0].length;
  }
  return output + prose(value.slice(offset));
}

export function renderMarkdown(value = "") {
  const lines = String(value).replace(/\r\n/g, "\n").split("\n");
  const result = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index++;
      continue;
    }
    const fence = line.match(/^\s*```(.*)$/);
    if (fence) {
      const code = [];
      index++;
      while (index < lines.length && !/^\s*```/.test(lines[index]))
        code.push(lines[index++]);
      if (index < lines.length) index++;
      result.push(
        `<div class="chat-code"><div><span>${escapeHtml(fence[1].trim() || "代码")}</span><button type="button" data-copy-code>复制</button></div><pre><code>${escapeHtml(code.join("\n"))}</code></pre></div>`,
      );
      continue;
    }
    if (
      line.includes("|") &&
      /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(
        lines[index + 1] || "",
      )
    ) {
      const cells = (text) =>
        text.trim().replace(/^\|/, "").replace(/\|$/, "").split("|");
      const heading = cells(line)
        .map((cell) => `<th>${inline(cell.trim())}</th>`)
        .join("");
      index += 2;
      const rows = [];
      while (
        index < lines.length &&
        lines[index].includes("|") &&
        lines[index].trim()
      )
        rows.push(
          `<tr>${cells(lines[index++])
            .map((cell) => `<td>${inline(cell.trim())}</td>`)
            .join("")}</tr>`,
        );
      result.push(
        `<div class="chat-table"><table><thead><tr>${heading}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`,
      );
      continue;
    }
    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      result.push(
        `<h${heading[1].length + 2}>${inline(heading[2])}</h${heading[1].length + 2}>`,
      );
      index++;
      continue;
    }
    const list = line.match(/^\s*(?:([-*])|\d+\.)\s+(.*)$/);
    if (list) {
      const tag = list[1] ? "ul" : "ol",
        items = [];
      const matcher = list[1] ? /^\s*[-*]\s+(.*)$/ : /^\s*\d+\.\s+(.*)$/;
      while (index < lines.length) {
        const item = lines[index].match(matcher);
        if (!item) break;
        items.push(`<li>${inline(item[1])}</li>`);
        index++;
      }
      result.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }
    if (/^>\s?/.test(line)) {
      result.push(
        `<blockquote>${inline(line.replace(/^>\s?/, ""))}</blockquote>`,
      );
      index++;
      continue;
    }
    const paragraph = [line];
    index++;
    while (
      index < lines.length &&
      lines[index].trim() &&
      !/^(?:\s*```|#{1,4}\s|>\s?|\s*[-*]\s|\s*\d+\.\s)/.test(lines[index])
    ) {
      if (
        lines[index].includes("|") &&
        /^\s*\|?\s*:?-{3,}/.test(lines[index + 1] || "")
      )
        break;
      paragraph.push(lines[index++]);
    }
    result.push(`<p>${paragraph.map(inline).join("<br>")}</p>`);
  }
  return result.join("");
}

export function sizeLabel(bytes) {
  return bytes >= 1048576
    ? `${(bytes / 1048576).toFixed(1)} MiB`
    : `${Math.max(1, Math.ceil(bytes / 1024))} KiB`;
}
