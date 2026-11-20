"use strict";
// Markdown for chat answers. It builds DOM nodes and never parses HTML, so an answer cannot inject markup.
// It covers what agent CLIs write: paragraphs, headings, nested lists, quotes, tables, fenced code, rules,
// and inline code, bold, italics, strikethrough and links. Links open only for http(s) and evidence paths.
// Two companion additions: a code span naming an evidence file links to it (options.evidence maps the span's
// text to its address), and "[run R · case C · step S]" becomes a reference (options.reference builds it).
const markdownReference = /\[run (\S+) · case (\S+?)(?: · step (\S+?))?\]/;
// The options of the render in progress; rendering is synchronous, so one render owns them at a time.
let markdownOptions = {};
function mdElement(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined && text !== null) item.textContent = text;
  if (className) item.className = className;
  return item;
}
const markdownFence = /^\s{0,3}(`{3,}|~{3,})\s*([\w+.-]*)/;
const markdownHeading = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const markdownRule = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const markdownItem = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
const markdownQuote = /^\s{0,3}>\s?(.*)$/;
const markdownDivider = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$/;
const markdownInline = new RegExp([
  /\\([\\`*_{}[\]()#+\-.!|~>])/.source,
  markdownReference.source,
  "(`+)([\\s\\S]+?)\\5(?!`)",  // \5: the opening backticks, after the escape and the reference groups
  /\[([^\]\n]+)\]\(\s*<?([^)\s>]+)>?\s*\)/.source,
  /\*\*(?=\S)([\s\S]*?\S)\*\*/.source,
  /~~(?=\S)([\s\S]*?\S)~~/.source,
  /(?<![\w*\\])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?![\w*])/.source,
  /(https?:\/\/[^\s<>"'`\u3000-\u303F\u4E00-\u9FFF\uFF00-\uFFEF]*[^\s<>"'`.,;:!?)\]\u3000-\u303F\u4E00-\u9FFF\uFF00-\uFFEF])/.source
].join("|"), "g");
function markdown(source, options = {}) {
  const previous = markdownOptions;
  markdownOptions = options;
  try { return markdownBlocks(source.replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n")); }
  finally { markdownOptions = previous; }
}
// Plain text with references only, for the person's own messages.
function textWithReferences(text, options = {}) {
  const nodes = [], pattern = new RegExp(markdownReference.source, "g");
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    nodes.push(text.slice(last, match.index), options.reference ? options.reference(match[1], match[2], match[3] || "", match[0]) : match[0]);
    last = match.index + match[0].length;
  }
  nodes.push(text.slice(last));
  return nodes;
}
function indentOf(line) { return /^ */.exec(line)[0].length; }
function startsBlock(lines, index) {
  const line = lines[index];
  return markdownFence.test(line) || markdownHeading.test(line) || markdownRule.test(line) || markdownQuote.test(line) ||
    markdownItem.test(line) || (line.includes("|") && markdownDivider.test(lines[index + 1] || ""));
}
function markdownBlocks(lines) {
  const nodes = [];
  for (let index = 0; index < lines.length;) {
    const line = lines[index];
    let match;
    if (!line.trim()) { index++; continue; }
    if ((match = markdownFence.exec(line))) {
      const marker = match[1], close = lines.findIndex((other, at) => at > index && other.trim().startsWith(marker));
      const end = close < 0 ? lines.length : close, pre = mdElement("pre");
      if (match[2]) pre.dataset.language = match[2];
      pre.append(mdElement("code", lines.slice(index + 1, end).join("\n")));
      nodes.push(pre); index = end + 1;
    } else if ((match = markdownHeading.exec(line))) {
      nodes.push(markdownText(mdElement("h" + Math.min(6, match[1].length + 3)), match[2])); index++;
    } else if (markdownRule.test(line)) {
      nodes.push(mdElement("hr")); index++;
    } else if (markdownQuote.test(line)) {
      const body = [];
      for (; index < lines.length && (match = markdownQuote.exec(lines[index])); index++) body.push(match[1]);
      const quote = mdElement("blockquote"); quote.append(...markdownBlocks(body)); nodes.push(quote);
    } else if (line.includes("|") && markdownDivider.test(lines[index + 1] || "")) {
      const header = line, divider = lines[index + 1], rows = [];
      for (index += 2; index < lines.length && lines[index].includes("|") && lines[index].trim(); index++) rows.push(lines[index]);
      nodes.push(markdownTable(header, divider, rows));
    } else if (markdownItem.test(line)) {
      let list;
      [list, index] = markdownList(lines, index);
      nodes.push(list);
    } else {
      // Agent CLIs do not hard-wrap, so a line break inside a paragraph is kept as one.
      const text = [lines[index++].trim()];
      while (index < lines.length && lines[index].trim() && !startsBlock(lines, index)) text.push(lines[index++].trim());
      nodes.push(markdownText(mdElement("p"), text.join("\n")));
    }
  }
  return nodes;
}
function markdownList(lines, start) {
  const first = markdownItem.exec(lines[start]), indent = first[1].length, ordered = /\d/.test(first[2]);
  const list = mdElement(ordered ? "ol" : "ul");
  if (ordered && parseInt(first[2], 10) !== 1) list.start = parseInt(first[2], 10);
  let index = start;
  for (let match; index < lines.length && (match = markdownItem.exec(lines[index])) &&
       Math.abs(match[1].length - indent) <= 1 && /\d/.test(match[2]) === ordered;) {
    const offset = match[1].length + match[2].length + 1, body = [match[3]];
    // Deeper lines belong to the item; an unindented line right after it continues its text.
    for (index++; index < lines.length; index++) {
      const line = lines[index];
      if (!line.trim()) {
        const next = lines.slice(index + 1).find(other => other.trim());
        if (next === undefined || indentOf(next) <= indent + 1) break;
        body.push("");
      } else if (indentOf(line) > indent + 1) body.push(line.slice(Math.min(offset, indentOf(line))));
      else if (startsBlock(lines, index)) break;
      else body.push(line.trim());
    }
    const item = mdElement("li");
    item.append(...markdownBlocks(body));
    list.append(item);
    let next = index;
    while (next < lines.length && !lines[next].trim()) next++;
    const following = markdownItem.exec(lines[next] || "");
    if (following && Math.abs(following[1].length - indent) <= 1 && /\d/.test(following[2]) === ordered) index = next;
  }
  return [list, index];
}
function markdownTable(header, divider, rows) {
  const cells = row => row.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "").split(/(?<!\\)\|/).map(cell => cell.trim().replace(/\\\|/g, "|"));
  const aligns = cells(divider).map(cell => cell.endsWith(":") ? (cell.startsWith(":") ? "center" : "right") : "");
  const row = (values, tag) => {
    const line = mdElement("tr");
    line.append(...aligns.map((align, column) => {
      const cell = markdownText(mdElement(tag), values[column] || "");
      if (align) cell.style.textAlign = align;
      return cell;
    }));
    return line;
  };
  const wrap = mdElement("div", null, "md-table"), table = mdElement("table"), head = mdElement("thead"), body = mdElement("tbody");
  head.append(row(cells(header), "th"));
  body.append(...rows.map(line => row(cells(line), "td")));
  table.append(head, body);
  wrap.append(table);
  return wrap;
}
// Inside a link label, links stay text, so a label that is itself a URL does not nest a second link.
function markdownText(node, text, links = true) {
  let last = 0;
  for (const match of text.matchAll(markdownInline)) {
    const [whole, escaped, refRun, refCase, refStep, , code, label, href, strong, struck, emphasis, url] = match;
    node.append(text.slice(last, match.index));
    last = match.index + whole.length;
    if (escaped) node.append(escaped);
    else if (refRun !== undefined) node.append(markdownOptions.reference ? markdownOptions.reference(refRun, refCase, refStep || "", whole) : whole);
    else if (code !== undefined) {
      const span = mdElement("code", /^ .+ $/.test(code) ? code.slice(1, -1) : code);
      const target = links && markdownOptions.evidence?.[code];
      node.append(target && markdownLink(target, (() => { const anchor = mdElement("a", null, "evidence"); anchor.append(span); return anchor; })()) || span);
    }
    else if (label !== undefined) node.append(links && markdownLink(href, markdownText(mdElement("a"), label, false)) || whole);
    else if (strong !== undefined) node.append(markdownText(mdElement("strong"), strong, links));
    else if (struck !== undefined) node.append(markdownText(mdElement("s"), struck, links));
    else if (emphasis !== undefined) node.append(markdownText(mdElement("em"), emphasis, links));
    else if (url) node.append(links && markdownLink(url, mdElement("a", url)) || url);
  }
  node.append(text.slice(last));
  return node;
}
function markdownLink(href, anchor) {
  if (!/^https?:\/\//i.test(href) && !href.startsWith("/evidence/")) return null;
  anchor.href = href; anchor.target = "_blank"; anchor.rel = "noopener noreferrer";
  return anchor;
}
