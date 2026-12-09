import { button, copyButton, element, setText, syncChildren } from "./dom.mjs";
import { codeBar, renderMarkdown } from "./markdown.mjs";
import { elapsed, list, modelLabel, sandboxLabel, statusLabels } from "./model.mjs";

const number = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const dateTime = new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const tokenFields = [["input_tokens", "输入"], ["cached_input_tokens", "缓存"], ["output_tokens", "输出"], ["reasoning_output_tokens", "推理"]];

export function formatTime(value, short = false) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? (short ? clock : dateTime).format(date) : "";
}

export const formatElapsed = (value) => Number.isFinite(value) ? `${number.format(value)} s` : "";
export const stopwatch = (run) => formatElapsed(Math.floor(elapsed(run) ?? 0));

export function updateTags(container, agent, models) {
  const values = [[modelLabel(agent.model, models), agent.model], [agent.effort, agent.effort], [sandboxLabel(agent.sandbox), agent.sandbox]];
  const signature = JSON.stringify(values);
  if (container.dataset.tags === signature) return;
  container.dataset.tags = signature;
  container.replaceChildren(...values.filter(([label]) => label).map(([label, title]) => {
    const tag = element("span", "chip", label);
    tag.title = title;
    return tag;
  }));
}

export function statusBadge(status) {
  const badge = element("span", "status-badge");
  badge.dataset.status = status;
  badge.append(element("span", "status-dot"), statusLabels[status] || status);
  return badge;
}

function messages(value) {
  return (Array.isArray(value) ? value : [value]).map((item) =>
    typeof item === "string" ? item : item?.text || item?.message || item?.summary).filter(Boolean);
}

const PROMPT_COLLAPSE_CHARS = 320;
const PROMPT_COLLAPSE_LINES = 6;

function collapsePromptPreview(text) {
  const chars = Array.from(text);
  const lines = text.split(/\r?\n/);
  if (chars.length <= PROMPT_COLLAPSE_CHARS && lines.length <= PROMPT_COLLAPSE_LINES) return null;
  let preview = lines.slice(0, PROMPT_COLLAPSE_LINES).join("\n");
  const previewChars = Array.from(preview);
  if (previewChars.length > PROMPT_COLLAPSE_CHARS) preview = previewChars.slice(0, PROMPT_COLLAPSE_CHARS).join("");
  return { preview: preview.replace(/\s+$/, "") + "…", totalChars: chars.length };
}

function promptBubble(text, options) {
  const bubble = element("section", "user-message");
  bubble.setAttribute("aria-label", "用户消息");
  const edit = button("编辑再发", () => options.editPrompt(text), "edit-prompt");
  const collapsed = collapsePromptPreview(text);
  if (!collapsed) { bubble.append(renderMarkdown(text, options), edit); return bubble; }
  let content = renderMarkdown(collapsed.preview, options);
  let expanded = false;
  const expandLabel = `展开全部（${collapsed.totalChars} 字）`;
  const toggle = button(expandLabel, () => {
    expanded = !expanded;
    const next = renderMarkdown(expanded ? text : collapsed.preview, options);
    content.replaceWith(next);
    content = next;
    toggle.textContent = expanded ? "收起" : expandLabel;
    toggle.setAttribute("aria-expanded", String(expanded));
  }, "prompt-toggle");
  toggle.setAttribute("aria-expanded", "false");
  bubble.append(content, toggle, edit);
  return bubble;
}

function disclosure(label, key, className = "") {
  const node = element("details", `activity ${className}`.trim());
  node.dataset.step = key;
  const summary = element("summary");
  summary.append(element("span", "activity-chevron"), label);
  node.append(summary);
  return node;
}

function commandOutput(command) {
  return command.aggregated_output || command.output || command.output_preview ||
    [command.stdout || command.stdout_preview, command.stderr || command.stderr_preview].filter(Boolean).join("\n");
}

function commandBlock(command, occurrence, options) {
  const invocation = typeof command === "string" ? command : command.command || "命令未记录";
  const exit = command.exit_code;
  const failed = ["failed", "declined"].includes(command.status) || (exit != null && Number(exit) !== 0);
  const running = !failed && exit == null && ["running", "in_progress", "started"].includes(command.status);
  const done = !failed && !running && (Number.isFinite(exit) || command.status === "completed");
  const label = element("span", "cmd-line");
  const mark = element("span", "cmd-mark", failed ? "✗" : running ? "●" : done ? "✓" : "–");
  mark.dataset.status = failed ? "failed" : running ? "running" : done ? "completed" : "idle";
  mark.setAttribute("aria-label", statusLabels[mark.dataset.status]);
  const cmd = element("code", "cmd-label", `$ ${invocation}`);
  cmd.title = invocation;
  label.append(mark, cmd);
  if (exit != null) label.append(element("span", "exit-code", `exit ${exit}`));
  const block = disclosure(label, `command:${command.id ?? `${occurrence}:${invocation}`}`, "command");
  const output = commandOutput(command);
  const terminal = element("div", "terminal");
  const bar = codeBar("终端", output ? "复制输出" : "复制命令", output || invocation, options.wrap);
  terminal.append(bar, element("pre", "terminal-command", `$ ${invocation}`),
    element("pre", "terminal-output", output || (running ? "等待命令输出…" : "无输出记录")));
  block.append(terminal);
  return block;
}

const fileKinds = new Map([
  ["add", "create"], ["added", "create"], ["create", "create"], ["created", "create"],
  ["modify", "update"], ["modified", "update"], ["update", "update"], ["edit", "update"],
  ["delete", "delete"], ["deleted", "delete"], ["remove", "delete"],
]);

const changedFiles = (changes) => list(changes).flatMap((item) => item?.changes ?? item?.files ?? item).filter(Boolean);
const filePath = (file) => typeof file === "string" ? file : file.path || file.file_path || "";

function fileBlock(changes, options) {
  const files = changedFiles(changes);
  const block = disclosure(`文件变更 · ${files.length}`, "files");
  const rows = element("ul", "file-list");
  for (const file of files) {
    const row = element("li");
    const kind = file.kind || file.type || "";
    row.dataset.kind = fileKinds.get(kind) || "other";
    const path = filePath(file);
    const basename = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\")) + 1;
    const link = button("", () => options.openFile(path, link), "file-path");
    link.title = "在编辑器中打开";
    link.disabled = !path;
    link.append(element("span", "file-directory", path.slice(0, basename)), element("strong", "", path.slice(basename)));
    row.append(element("span", "file-kind", ({ create: "新增", update: "修改", delete: "删除" })[row.dataset.kind] || "变更"), link);
    rows.append(row);
  }
  block.append(rows);
  return block;
}

// Live events often update a single command. Leave unchanged sections in place and
// carry open command/output disclosures through replacements of the changed section.
function changingSection(host, build) {
  let last;
  return (data) => {
    const signature = JSON.stringify(data);
    if (signature === last) return false;
    last = signature;
    const open = new Set([...host.querySelectorAll("details[open]")].map((node) => node.dataset.step));
    if (!host.querySelector('[data-step="commands"]') && [...open].some((key) => key.startsWith("command:"))) open.add("commands");
    const focus = document.activeElement;
    const focusKey = host.contains(focus) && focus.tagName === "SUMMARY" ? focus.parentElement.dataset.step : null;
    host.replaceChildren(...(data.length ? build(data) : []));
    for (const node of host.querySelectorAll("details")) {
      node.open = open.has(node.dataset.step);
      if (focusKey === node.dataset.step) node.firstElementChild.focus({ preventScroll: true });
    }
    return true;
  };
}

function activities(options) {
  const root = element("div", "activities");
  const reasoning = element("div");
  const commands = element("div");
  const files = element("div");
  root.append(reasoning, commands, files);
  const updateReasoning = changingSection(reasoning, (lines) => {
    const block = disclosure("思考过程", "reasoning");
    const body = element("div", "thinking-text");
    body.append(renderMarkdown(lines.join("\n\n"), options));
    block.append(body);
    return [block];
  });
  const updateCommands = changingSection(commands, (items) => {
    const occurrences = new Map();
    const blocks = items.map((item) => {
      const invocation = item.command ?? item;
      const count = occurrences.get(invocation) ?? 0;
      occurrences.set(invocation, count + 1);
      return commandBlock(item, count, options);
    });
    if (blocks.length === 1) return blocks;
    const group = disclosure(`执行了 ${blocks.length} 条命令`, "commands", "command-group");
    const body = element("div", "command-items");
    body.append(...blocks);
    group.append(body);
    return [group];
  });
  const updateFiles = changingSection(files, (items) => [fileBlock(items, options)]);
  return { root, update(thoughts, cmds, edits) {
    return [updateReasoning(messages(thoughts)), updateCommands(list(cmds)), updateFiles(list(edits))].some(Boolean);
  } };
}

function microMeta(model, effort, duration, models) {
  const line = element("span", "assistant-meta");
  const name = element("span", "model-name", modelLabel(model, models));
  name.title = model || "";
  for (const item of [model && name, effort, formatElapsed(duration)].filter(Boolean)) {
    if (line.hasChildNodes()) line.append(" · ");
    line.append(item);
  }
  return line;
}

function turnElement(turn, ordinal, models, options) {
  const node = element("article", "turn");
  node.dataset.ordinal = ordinal;
  node.setAttribute("aria-label", `第 ${ordinal} 轮`);
  const prompt = turn.prompt_text || turn.prompt_preview;
  if (prompt) node.append(promptBubble(prompt, options));
  const reply = element("section", "assistant-message");
  const header = element("header", "assistant-head");
  const when = element("span", "turn-number", `第 ${ordinal} 轮`);
  when.title = formatTime(turn.timestamp ?? turn.finished_at);
  header.append(element("strong", "assistant-name", "Codex"), microMeta(turn.model, turn.reasoning_effort, turn.duration_seconds ?? elapsed(turn), models));
  const state = turn.status || (turn.ok === true ? "completed" : turn.ok === false ? "failed" : "");
  if (state) header.append(statusBadge(state));
  header.append(when);
  const steps = activities(options);
  steps.update(turn.reasoning, turn.commands_run, turn.file_changes);
  reply.append(header, steps.root);
  for (const line of messages(turn.intermediate_messages)) {
    const comment = element("div", "intermediate");
    comment.append(renderMarkdown(line, options));
    reply.append(comment);
  }
  const footer = element("footer", "reply-foot");
  if (turn.final_message) {
    reply.append(renderMarkdown(turn.final_message, options));
    footer.append(copyButton("复制回复", turn.final_message));
  }
  const tokens = element("span", "tokens");
  for (const [key, label] of tokenFields) {
    if (Number.isFinite(turn.usage?.[key])) tokens.append(element("span", "", `${label} ${number.format(turn.usage[key])}`));
  }
  if (tokens.childElementCount) { tokens.prepend(element("span", "token-label", "Tokens")); footer.append(tokens); }
  if (footer.childElementCount) reply.append(footer);
  for (const [values, type, label] of [[turn.warnings, "warning", "警告"], [turn.errors, "error", "错误"]]) {
    for (const line of messages(values)) {
      if (type === "warning" && /unrecognized configuration setting/i.test(line) && /is ignoring/i.test(line)) continue;
      reply.append(element("p", `notice ${type}`, `${label} · ${line}`));
    }
  }
  node.append(reply);
  return node;
}

function liveTurn(options) {
  const root = element("article", "turn live-turn");
  const prompt = element("div", "live-prompt");
  const card = element("section", "working");
  const head = element("header", "working-head");
  head.dataset.status = "running";
  const timer = element("time", "stopwatch");
  const event = element("code", "event-type");
  head.append(element("span", "status-dot"), element("strong", "", "正在工作"), timer, event);
  const steps = activities(options);
  const updates = element("div", "live-messages");
  card.append(head, steps.root, updates);
  root.append(prompt, card);
  const setPrompt = changingSection(prompt, (text) => [promptBubble(text, options)]);
  let previous = [];
  return { root, timer, update(run, sentPrompt = "") {
    const progress = run.progress ?? {};
    const promptChanged = setPrompt(run.prompt_text || sentPrompt || run.prompt_preview || "");
    setText(timer, stopwatch(run));
    const eventType = progress.last_event_type || run.last_event_type || "";
    setText(event, eventType);
    event.hidden = !eventType;
    const stepsChanged = steps.update(progress.live_reasoning ?? run.live_reasoning ?? run.reasoning,
      progress.recent_commands ?? run.recent_commands ?? run.commands_run,
      progress.recent_file_changes ?? run.recent_file_changes ?? run.file_changes);
    const lines = messages(progress.live_messages ?? run.live_messages);
    if (!lines.length) lines.push(...messages(progress.last_message_preview || run.final_message));
    const next = lines.map((text, index) => previous[index]?.text === text ? previous[index] : { text, node: renderMarkdown(text, options) });
    const changed = promptChanged || stepsChanged || next.length !== previous.length || next.some((item, i) => item !== previous[i]);
    syncChildren(updates, next.map((item) => item.node));
    previous = next;
    return changed;
  } };
}

export function createTranscript(options) {
  const root = element("div", "transcript");
  const history = element("div", "history");
  root.append(history);
  let previous = new Map();
  let live;
  let runId;
  return {
    root,
    history(subagent, models) {
      const turns = list(subagent?.turns);
      const first = subagent?.oldest_turn_ordinal ?? Math.max(1, (subagent?.turn_count ?? 0) - turns.length + 1);
      const next = new Map();
      turns.forEach((turn, index) => {
        const ordinal = first + index;
        const signature = JSON.stringify([turn, modelLabel(turn.model, models)]);
        const cached = previous.get(ordinal);
        next.set(ordinal, cached?.signature === signature ? cached : { signature, node: turnElement(turn, ordinal, models, options) });
      });
      syncChildren(history, [...next.values()].map((item) => item.node));
      const changed = next.size !== previous.size || [...next].some(([key, item]) => previous.get(key) !== item);
      previous = next;
      return changed;
    },
    live(run, state) {
      const changed = runId !== run?.run_id;
      if (changed) {
        live?.root.remove();
        runId = run?.run_id;
        live = run ? liveTurn(options) : null;
        if (live) root.append(live.root);
      }
      return (run && live.update(run, state)) || changed;
    },
    tick(run) { if (live && run) setText(live.timer, stopwatch(run)); },
  };
}

export function transcriptText(history, live, sentPrompt) {
  const turns = [...list(history?.turns)];
  if (live) {
    const p = live.progress ?? {};
    turns.push({ ...live, prompt_text: live.prompt_text || sentPrompt || live.prompt_preview,
      reasoning: p.live_reasoning ?? live.reasoning, commands_run: p.recent_commands ?? live.commands_run,
      file_changes: p.recent_file_changes ?? live.file_changes, intermediate_messages: p.live_messages ?? live.intermediate_messages ?? p.last_message_preview });
  }
  return turns.map((turn, i) => {
    const sections = [`第 ${(history?.oldest_turn_ordinal ?? 1) + i} 轮`];
    const append = (label, text) => { if (text) sections.push(`${label}\n${text}`); };
    append("用户", turn.prompt_text || turn.prompt_preview);
    append("思考过程", messages(turn.reasoning).join("\n"));
    for (const cmd of list(turn.commands_run)) append("终端", [`$ ${cmd.command ?? cmd}`, commandOutput(cmd)].filter(Boolean).join("\n"));
    append("文件变更", changedFiles(turn.file_changes).map((file) => [file.kind || file.type, filePath(file)].filter(Boolean).join(" ")).join("\n"));
    append("Codex", [...messages(turn.intermediate_messages), turn.final_message].filter(Boolean).join("\n\n"));
    append("警告", messages(turn.warnings).join("\n"));
    append("错误", messages(turn.errors).join("\n"));
    return sections.join("\n\n");
  }).join("\n\n────────\n\n");
}
