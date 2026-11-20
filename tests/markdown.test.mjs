// Run: node --test tests/
// Renders chat Markdown with a minimal DOM stand-in and compares the serialized result.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.style = {}; this.className = ""; }
  append(...items) { this.children.push(...items); }
  set textContent(value) { this.children = [String(value)]; }
  toString() {
    const attributes = ["className", "href", "start"].filter(key => this[key]).map(key => ` ${key}=${this[key]}`).join("");
    const align = this.style.textAlign ? ` align=${this.style.textAlign}` : "";
    return `<${this.tag}${attributes}${align}>` + this.children.map(child => typeof child === "string" ? child : child.toString()).join("") + `</${this.tag}>`;
  }
}
const context = vm.createContext({ document: { createElement: tag => new Node(tag) } });
vm.runInContext(readFileSync(new URL("../engine/viewer/markdown.js", import.meta.url), "utf8"), context);
const render = (source, options = {}) => {
  context.source = source; context.options = options;
  return vm.runInContext("markdown(source, options).map(String).join('')", context);
};

test("inline styles and soft line breaks", () => {
  assert.equal(render("a `code` **bold** *em* ~~gone~~\nnext"),
    "<p>a <code>code</code> <strong>bold</strong> <em>em</em> <s>gone</s>\nnext</p>");
});

test("nested and numbered lists", () => {
  assert.equal(render("- a\n  - b\n- c\n\n3. x\n4. y"),
    "<ul><li><p>a</p><ul><li><p>b</p></li></ul></li><li><p>c</p></li></ul><ol start=3><li><p>x</p></li><li><p>y</p></li></ol>");
});

test("fenced code keeps markup as text", () => {
  assert.equal(render("```sh\n<b>x</b>\n```"), "<pre><code><b>x</b></code></pre>");
});

test("tables with alignment", () => {
  assert.equal(render("| a | b |\n|:--|--:|\n| 1 | 2 |"),
    "<div className=md-table><table><thead><tr><th>a</th><th align=right>b</th></tr></thead><tbody><tr><td>1</td><td align=right>2</td></tr></tbody></table></div>");
});

test("only http(s) and evidence links become anchors", () => {
  assert.equal(render("[x](javascript:alert(1)) [y](https://a.b/c) [z](/evidence/r/f.png)"),
    "<p>[x](javascript:alert(1)) <a href=https://a.b/c>y</a> <a href=/evidence/r/f.png>z</a></p>");
});

test("a link label that is a URL does not nest a second link", () => {
  assert.equal(render("[https://a.b](https://a.b) https://c.d/e。"),
    "<p><a href=https://a.b>https://a.b</a> <a href=https://c.d/e>https://c.d/e</a>。</p>");
});

test("asterisks inside words and escapes stay literal", () => {
  assert.equal(render("a*b*c 2*3*4 \\*no\\*"), "<p>a*b*c 2*3*4 *no*</p>");
});

test("code spans naming evidence link to it", () => {
  assert.equal(render("see `A1+open+phone.png` and `other.png`", { evidence: { "A1+open+phone.png": "/evidence/run1/A1+open+phone.png" } }),
    "<p>see <a className=evidence href=/evidence/run1/A1+open+phone.png><code>A1+open+phone.png</code></a> and <code>other.png</code></p>");
});

test("step references are built by the page", () => {
  const reference = (run, kase, step) => `{${run}|${kase}|${step}}`;
  assert.equal(render("look at [run 20261120-1 · case A1 · step open] now", { reference }), "<p>look at {20261120-1|A1|open} now</p>");
  assert.equal(render("[run r · case B4]", { reference }), "<p>{r|B4|}</p>");
});
