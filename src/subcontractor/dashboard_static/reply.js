// Draw an agent's reply, which is usually Markdown, as headings, lists, code
// and tables. The text is untrusted: only text nodes are made from it, links
// stay plain text, and anything not recognised is shown as it was written.

const FENCE = /^\s*(`{3,}(?=[^`]*$)|~{3,})/;
const HEADING = /^(#{1,6})\s+(.+?)\s*#*$/;
const ITEM = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
const TABLE = /^\s*\|.*\|\s*$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const INLINE = /(`+)(.+?)\1|\*\*(\S(?:.*?\S)?)\*\*/g;
const MAX_INDENT = 4;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function inline(node, text) {
  let last = 0;
  for (const match of text.matchAll(INLINE)) {
    node.append(text.slice(last, match.index));
    node.append(
      match[2] === undefined
        ? element("strong", "", match[3])
        : element("code", "", match[2].replace(/^ (.+) $/, "$1")),
    );
    last = match.index + match[0].length;
  }
  node.append(text.slice(last));
  return node;
}

function cells(line) {
  const inner = line.trim().replace(/^\||\|$/g, "");
  return inner.split(/(?<!\\)\|/).map((cell) => cell.trim().replaceAll("\\|", "|"));
}

// Rows without the line of dashes under the first are no table, only bars.
function table(lines) {
  if (lines.length < 2 || !cells(lines[1]).every((cell) => /^:?-+:?$/.test(cell))) {
    return element("pre", "", lines.join("\n"));
  }
  const row = (tag, line) => {
    const node = element("tr");
    node.append(...cells(line).map((cell) => inline(element(tag, "cell"), cell)));
    return node;
  };
  const head = element("thead");
  head.append(row("th", lines[0]));
  const body = element("tbody");
  body.append(...lines.slice(2).map((line) => row("td", line)));
  const node = element("table", "reply-table");
  node.append(head, body);
  const wrap = element("div", "table-frame");
  wrap.append(node);
  return wrap;
}

export function replyNodes(text) {
  const lines = text.split("\n");
  const nodes = [];
  let index = 0;

  // Collect lines while they belong together, starting with the current one.
  const take = (belongs) => {
    const start = index;
    index += 1;
    while (index < lines.length && belongs(lines[index])) index += 1;
    return lines.slice(start, index);
  };

  while (index < lines.length) {
    const line = lines[index];
    const fence = FENCE.exec(line);
    const heading = HEADING.exec(line);
    const item = ITEM.exec(line);
    if (!line.trim()) {
      index += 1;
    } else if (fence) {
      // Closed by a line of at least as many of the same marks, and nothing else.
      const closes = (next) => next.startsWith(fence[1]) && !next.replaceAll(fence[1][0], "");
      const body = take((next) => !closes(next.trim())).slice(1);
      index += 1;
      nodes.push(element("pre", "", body.join("\n")));
    } else if (TABLE.test(line)) {
      nodes.push(table(take((next) => TABLE.test(next))));
    } else if (RULE.test(line)) {
      index += 1;
      nodes.push(element("hr"));
    } else if (heading) {
      index += 1;
      nodes.push(inline(element("h4", `level-${Math.min(heading[1].length, 3)}`), heading[2]));
    } else if (item) {
      // The marker is kept as written, so numbering is never changed.
      const body = take((next) => next.trim() && /^\s{2,}/.test(next) && !ITEM.test(next) && !FENCE.test(next));
      const row = element("div", "item");
      row.dataset.indent = String(Math.min(Math.floor(item[1].length / 2), MAX_INDENT));
      row.append(element("span", "marker", /\d/.test(item[2]) ? item[2] : "•"));
      row.append(inline(element("span"), [item[3], ...body.slice(1).map((part) => part.trim())].join(" ")));
      nodes.push(row);
    } else {
      const body = take(
        (next) => next.trim() && ![FENCE, HEADING, ITEM, TABLE, RULE].some((pattern) => pattern.test(next)),
      );
      nodes.push(inline(element("p"), body.join("\n")));
    }
  }
  return nodes;
}
