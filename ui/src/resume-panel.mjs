import { button, element, setText } from "./dom.mjs";
import { list, sandboxLabel } from "./model.mjs";

const CUSTOM_EFFORTS = ["low", "medium", "high", "xhigh", "max", "ultra"];
const CLI_DEFAULT = "__cli_default__";

function setOptions(select, options, preferred) {
  const signature = JSON.stringify(options);
  if (select.dataset.options !== signature) {
    select.dataset.options = signature;
    select.replaceChildren(...options.map(([value, label]) => {
      const option = element("option", "", label);
      option.value = value;
      option.title = value;
      return option;
    }));
  }
  const value = preferred.find((item) => options.some(([key]) => key === item)) ?? options[0]?.[0] ?? "";
  if (select.value !== value) select.value = value;
  select.title = `${select.getAttribute("aria-label")} · ${select.selectedOptions[0]?.textContent || "自定义"}`;
}

export function createRunOptions(changed) {
  const model = element("select", "model-select");
  const effort = element("select", "effort-select");
  const sandbox = element("select", "sandbox-select");
  for (const [control, label] of [[model, "模型"], [effort, "思考强度"], [sandbox, "沙箱模式"]]) control.setAttribute("aria-label", label);
  const custom = element("input", "custom-model");
  custom.type = "text";
  custom.placeholder = "provider/model";
  custom.setAttribute("aria-label", "自定义模型");
  custom.spellcheck = false;
  let agent, snapshot, baseline;
  const edited = new Set();

  function sync() {
    const config = snapshot.config ?? {};
    const catalog = new Map(list(snapshot.models).filter((item) => item.slug).map((item) => [item.slug, item]));
    baseline = agent.model || config.default_model || CLI_DEFAULT;
    const requested = edited.has(model) ? model.value : baseline;
    const options = [[CLI_DEFAULT, "跟随 CLI 默认"], ...[...catalog.values()].map(({ slug, display_name }) => [slug, display_name || slug])];
    for (const slug of new Set([baseline, requested])) if (slug && slug !== CLI_DEFAULT && !catalog.has(slug)) options.push([slug, slug]);
    options.push(["", "自定义模型…"]);
    setOptions(model, options, [requested, baseline]);
    custom.hidden = Boolean(model.value);
    const slug = model.value || custom.value.trim();
    const spec = catalog.get(slug);
    const allowed = list(spec?.supported_reasoning_efforts);
    const levels = allowed.length ? allowed : [...new Set([...CUSTOM_EFFORTS, spec?.default_reasoning_effort,
      config.default_effort, agent.effort].filter(Boolean))];
    setOptions(effort, levels.map((value) => [value, value]), [edited.has(effort) ? effort.value : undefined,
      slug === (agent.model || CLI_DEFAULT) ? agent.effort : undefined, spec?.default_reasoning_effort, config.default_effort, "medium"]);
    const allowedSandboxes = list(config.supported_sandboxes);
    const sandboxes = allowedSandboxes.length ? allowedSandboxes : [...new Set([agent.sandbox, config.default_sandbox, "read-only"].filter(Boolean))];
    setOptions(sandbox, sandboxes.map((value) => [value, sandboxLabel(value)]), [edited.has(sandbox) ? sandbox.value : undefined, agent.sandbox, config.default_sandbox]);
  }
  for (const control of [model, effort, sandbox, custom]) control.addEventListener(control === custom ? "input" : "change", () => {
    edited.add(control);
    if (control === model || control === custom) edited.delete(effort);
    sync();
    changed();
    if (control === model && !model.value) custom.focus();
  });
  return { model, effort, sandbox, custom,
    update(next, current = {}) { snapshot = next; agent = current; sync(); },
    reset() { edited.clear(); custom.value = ""; },
    get valid() { return Boolean((model.value || custom.value.trim()) && effort.value && sandbox.value); },
    get switched() { return (model.value || custom.value.trim()) !== baseline; },
    values() {
      const slug = model.value || custom.value.trim();
      return { ...(slug === CLI_DEFAULT ? {} : { model: slug }), reasoning_effort: effort.value, sandbox: sandbox.value };
    },
  };
}

export function createResumePanel(submit, cancel) {
  const panel = element("footer", "composer-dock");
  const content = element("div", "dock-inner");
  const form = element("div", "composer");
  const draft = element("div", "composer-draft");
  const prompt = element("textarea", "composer-input");
  prompt.rows = 1;
  prompt.placeholder = "给子代理发消息…";
  prompt.setAttribute("aria-label", "消息草稿");
  const options = createRunOptions(updateSend);
  const { model, effort, sandbox, custom } = options;
  const send = button("发送", transmit, "send-button");
  send.title = "发送（Ctrl / ⌘ + Enter）";
  const stop = button("", () => prompt.value.trim() ? transmit() : cancel(), "composer-stop");
  const stopIcon = element("span", "stop-icon");
  stopIcon.setAttribute("aria-hidden", "true");
  const stopLabel = element("span", "", "中止");
  stop.append(stopIcon, stopLabel);
  stop.title = "中止当前运行并保留断点";
  const controls = element("div", "composer-controls");
  const selectors = element("div", "composer-selectors");
  const actions = element("div", "composer-actions");
  selectors.append(model, effort, sandbox);
  actions.append(stop, send);
  controls.append(selectors, actions);
  draft.append(prompt, custom);
  form.append(draft, controls);
  content.append(form);
  panel.append(content);

  let context;

  function resize() {
    if (!prompt.clientWidth) return;
    prompt.style.height = "auto";
    prompt.style.height = `${prompt.scrollHeight}px`;
  }

  function updateSend() {
    if (!context) return;
    const { agent, busy, available } = context;
    const followUp = Boolean(prompt.value.trim());
    const running = agent.status === "running" || busy === "stop-send";
    stop.hidden = !running;
    send.hidden = running;
    stop.disabled = Boolean(busy) || !available || (followUp && (!options.valid || agent.ephemeral));
    send.disabled = !available || !agent.canResume || Boolean(busy) || !followUp || !options.valid;
    setText(stopLabel, busy === "cancel" ? "中止中…" : busy === "stop-send" ? "接续中…" : followUp ? "停并发" : "中止");
    stop.title = followUp ? "中止当前轮并立即用所选模型/参数发送草稿（Ctrl / ⌘ + Enter）" : "中止当前运行并保留断点";
    setText(send, busy === "send" ? "发送中…" : agent.status === "recovery" || options.switched ? "换模型续跑" : "发送");
  }

  function onInput() { resize(); updateSend(); }

  function transmit() {
    if (panel.hidden || !prompt.value.trim() || (stop.hidden ? send.disabled : stop.disabled)) return;
    submit({ ...options.values(), prompt: prompt.value.trim() });
  }

  function sync() {
    const { agent, snapshot, available } = context;
    const isRunning = agent.status === "running";
    panel.hidden = !available || (!isRunning && !agent.canResume);
    if (panel.hidden) return;
    form.dataset.running = String(isRunning);
    prompt.readOnly = agent.ephemeral;
    prompt.placeholder = agent.ephemeral ? "临时会话运行中" : isRunning
      ? "运行中… 可先拟好下一条消息或预选切换的模型"
      : "给子代理发消息…";
    options.update(snapshot, agent);
    updateSend();
  }

  prompt.addEventListener("input", onInput);
  prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing) {
      event.preventDefault();
      if (!event.repeat) transmit();
    }
  });
  return { element: panel, resize, edit(value) {
    if (panel.hidden || prompt.readOnly) return;
    prompt.value = value; onInput(); prompt.focus(); prompt.setSelectionRange(value.length, value.length);
  }, update(next) { context = next; sync(); }, submitted(value) {
    if (prompt.value.trim() === value) { prompt.value = ""; onInput(); }
  } };
}
