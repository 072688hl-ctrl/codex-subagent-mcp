import { element } from "./dom.mjs";

const aliases = { javascript: "js", jsx: "js", typescript: "ts", tsx: "ts", python: "py", bash: "sh", shell: "sh", zsh: "sh", powershell: "ps1", pwsh: "ps1", patch: "diff" };
const common = "if else for while break continue return try catch finally throw in true false null";
const javascript = "const let var async await function class extends new this super import export from default of switch case yield void typeof instanceof delete static undefined";
const words = Object.fromEntries(Object.entries({
  js: `${common} ${javascript}`,
  ts: `${common} ${javascript} interface type as implements enum readonly public private string number boolean unknown never`,
  py: "and as assert async await break class continue def del elif else except False finally for from global if import in is lambda match case None nonlocal not or pass raise return True try while with yield",
  sh: "if then else elif fi for in while until do done case esac function local export readonly return break continue true false",
  ps1: `${common} foreach function param begin process end switch default class trap until do filter finally $true $false $null`,
  json: "true false null",
  css: "important inherit initial unset revert auto none var calc rgb rgba hsl color-mix light-dark",
}).map(([language, value]) => [language, new Set(value.split(" "))]));

// Consume whole strings and comments before examining words inside them.
const quoted = String.raw`"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'`;
const slashComment = String.raw`\/\*[\s\S]*?(?:\*\/|$)|\/\/[^\n]*`;
const prefixes = {
  js: [slashComment, `${quoted}|\x60(?:\\\\[\\s\\S]|[^\x60\\\\])*\x60`],
  py: ["#[^\\n]*", `"""[\\s\\S]*?(?:"""|$)|'''[\\s\\S]*?(?:'''|$)|${quoted}`],
  sh: ["(?<!\\S)#[^\\n]*", quoted],
  ps1: ["<#[\\s\\S]*?(?:#>|$)|#[^\\n]*", quoted],
  json: ["(?!)", String.raw`"(?:\\[\s\S]|[^"\\])*"`],
  css: [String.raw`\/\*[\s\S]*?(?:\*\/|$)`, quoted],
};
prefixes.ts = prefixes.js;
const tokenizers = new Map();

export function highlight(code, source, info) {
  const lang = aliases[info.toLowerCase()] || info.toLowerCase();
  if (lang === "diff") {
    const lines = source.split("\n");
    lines.forEach((line, index) => {
      const kind = line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
      if (index) code.append("\n");
      code.append(kind ? element("span", `diff-${kind}`, line) : line);
    });
    return;
  }
  if (!Object.hasOwn(words, lang)) { code.textContent = source; return; }
  if (!tokenizers.has(lang)) {
    const [comment, string] = prefixes[lang];
    const number = String.raw`(?:\b0x[\da-fA-F]+|\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)`;
    const word = lang === "css" || lang === "ps1" || lang === "sh" ? "[@$]?[A-Za-z_][\\w-]*" : "[$A-Za-z_][$\\w]*";
    tokenizers.set(lang, new RegExp(`(?<comment>${comment})|(?<string>${string})|(?<number>${number})|${word}`, "g"));
  }
  let last = 0;
  const fragment = document.createDocumentFragment();
  for (const match of source.matchAll(tokenizers.get(lang))) {
    const token = match[0];
    let kind = Object.keys(match.groups).find((key) => match.groups[key] !== undefined);
    if (!kind && (words[lang].has(lang === "ps1" ? token.toLowerCase() : token) || (lang === "css" && (token.startsWith("@") || source[match.index + token.length] === ":")))) kind = "keyword";
    if (!kind) continue;
    if (match.index > last) fragment.append(source.slice(last, match.index));
    fragment.append(element("span", `syntax-${kind}`, token));
    last = match.index + token.length;
  }
  fragment.append(source.slice(last));
  code.replaceChildren(fragment);
}
