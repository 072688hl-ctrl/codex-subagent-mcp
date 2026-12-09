import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { Script } from "node:vm";

const html = readFileSync(new URL("../dist/monitor.html", import.meta.url), "utf8");
const blocks = [...html.matchAll(/<(script|style)\b([^>]*)>([\s\S]*?)<\/\1>/gi)];
assert.deepEqual(blocks.map((block) => block[1]), ["style", "script"]);
for (const block of blocks) assert.equal(block[2].trim(), "");
const markup = html.replace(/<(script|style)>[\s\S]*?<\/\1>/gi, "");
assert.doesNotMatch(markup, /\b(?:src|href|srcset)\s*=/i);
assert.doesNotMatch(blocks[0][3], /@import\b|url\(\s*["']?(?:https?:|\/\/)/i);
assert.doesNotMatch(html, /DecompressionStream|\/\* MONITOR_(?:JS|CSS) \*\//);
new Script(blocks[1][3]);
console.log(`Verified ${Buffer.byteLength(html)} bytes, one inline script and stylesheet.`);
