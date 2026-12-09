import MarkdownIt from "markdown-it";
import { button, copyButton, element } from "./dom.mjs";
import { highlight } from "./highlight.mjs";

const markdown = new MarkdownIt({ html: false, linkify: false, typographer: false });
const containers = new Set(["p", "em", "strong", "del", "blockquote", "ul", "ol", "li", "thead", "tbody", "tr", "th", "td", "h1", "h2", "h3", "h4"]);
const pathPattern = /(?:[a-z][a-z\d+.-]*:\/\/|mailto:)[^\s<>"'`]+|(?:[a-z]:[\\/]|\\\\|\.{1,2}[\\/]|~\/|\/(?!\/))[^\s<>"'`，。；：！？、（）【】]+|(?:[\w.@-]+[\\/])+[\w.@-]+|\b[\w-]+\.(?:m?[jt]sx?|cjs|py|rs|go|java|html?|css|md|json|ya?ml|toml|sql|sh|ps1|tsx?|cpp|hpp|tex|pdf)\b/gi;
const localStart = /^(?:[a-z]:[\\/]|\\\\|\.{0,2}\/|~\/)/i;

function fileButton(path, openFile, label = path) {
  const node = button(label, () => openFile(path, node), "md-path");
  node.title = "在编辑器中打开";
  return node;
}

function appendText(parent, text, openFile) {
  if (!openFile || parent.closest("a, button")) { parent.append(text); return; }
  let offset = 0;
  for (const match of text.matchAll(pathPattern)) {
    const path = match[0].replace(/[.,;:!?)\]}]+$/, "");
    if (!path || /^(?:[a-z][a-z\d+.-]*:\/\/|mailto:)/i.test(path)) continue;
    parent.append(text.slice(offset, match.index), fileButton(path, openFile));
    offset = match.index + path.length;
  }
  if (offset < text.length) parent.append(text.slice(offset));
}

function linkNode(token, { openLink, openFile }) {
  const raw = token.attrGet("href") || "";
  if (/^https?:\/\//i.test(raw)) {
    let url;
    try { url = new URL(raw); } catch { /* Display malformed links as text. */ }
    if (url && (url.protocol === "https:" || url.protocol === "http:") && openLink !== null) {
      const node = element("a");
      node.href = url.href;
      node.rel = "noopener noreferrer";
      node.target = "_blank";
      if (openLink) node.addEventListener("click", (event) => { event.preventDefault(); openLink(url.href); });
      return node;
    }
  }
  let path = raw;
  try { path = decodeURIComponent(raw); } catch { /* Keep the literal filename. */ }
  if (openFile && path && !path.startsWith("//") && (localStart.test(path) || !/^(?:[a-z][\w+.-]*:|[?#])/i.test(path))) return fileButton(path, openFile, "");
  const node = element("span");
  node.title = raw;
  return node;
}

export function syncWrapButton(control, enabled) {
  control.textContent = enabled ? "原始" : "换行";
  control.title = enabled ? "显示原始行" : "自动换行";
  control.setAttribute("aria-pressed", String(enabled));
}

export function codeBar(language, copyLabel, value, wrap) {
  const bar = element("div", "code-bar");
  const toggle = button("", wrap.toggle, "wrap-button");
  toggle.setAttribute("aria-label", "自动换行");
  syncWrapButton(toggle, wrap.enabled);
  bar.append(element("span", "code-language", language), toggle, copyButton(copyLabel, value));
  return bar;
}

function codeBlock(token, options) {
  const box = element("div", "code-block");
  const language = token.info.trim().split(/\s+/)[0] || "text";
  const pre = element("pre");
  const code = element("code");
  highlight(code, token.content, language);
  pre.append(code);
  box.append(codeBar(language, "复制代码", token.content, options.wrap), pre);
  return box;
}

function appendTokens(root, tokens, options) {
  const stack = [root];
  for (const token of tokens) {
    if (token.hidden) continue;
    const parent = stack.at(-1);
    if (token.nesting < 0) { stack.pop(); continue; }
    if (token.nesting > 0) {
      let node;
      if (token.type === "link_open") node = linkNode(token, options);
      else if (token.type === "table_open") {
        const scroller = element("div", "table-scroll");
        node = element("table");
        scroller.append(node);
        parent.append(scroller);
        stack.push(node);
        continue;
      } else {
        const tag = token.tag === "s" ? "del" : /^(h5|h6)$/.test(token.tag) ? "h4" : token.tag;
        node = element(containers.has(tag) ? tag : "span");
        if (tag === "ol" && token.attrGet("start") != null) node.start = Number(token.attrGet("start"));
        if (tag === "td" || tag === "th") {
          const align = /^text-align:(left|center|right)$/.exec(token.attrGet("style"));
          if (align) node.dataset.align = align[1];
        }
      }
      parent.append(node);
      stack.push(node);
      continue;
    }
    switch (token.type) {
      case "inline": appendTokens(parent, token.children, options); break;
      case "softbreak": case "hardbreak": parent.append(element("br")); break;
      case "hr": parent.append(element("hr")); break;
      case "fence": case "code_block": parent.append(codeBlock(token, options)); break;
      case "code_inline": {
        const text = token.content;
        const match = text.match(pathPattern);
        const path = !/[\r\n]/.test(text) && (localStart.test(text) || match?.[0] === text) && !/^[a-z][\w+.-]*:\/\//i.test(text);
        parent.append(path && options.openFile && !parent.closest("a, button") ? fileButton(text, options.openFile) : element("code", "inline-code", text));
        break;
      }
      case "image": parent.append(token.content); break;
      default: appendText(parent, token.content, options.openFile);
    }
  }
}

export function renderMarkdown(source, options) {
  const body = element("div", "markdown");
  appendTokens(body, markdown.parse(String(source ?? ""), {}), options);
  return body;
}
