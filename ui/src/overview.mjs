import { button, element, setText, syncChildren } from "./dom.mjs";
import { stopwatch, updateTags } from "./detail-view.mjs";
import { groupProjects, statusLabels } from "./model.mjs";

export function createOverview({ open, cancelRun, deleteAgent, cancelDelete, spawn, changed }) {
  const projects = document.getElementById("projects");
  const empty = document.getElementById("empty");
  const count = document.getElementById("project-count");
  const search = document.getElementById("project-search");
  const toggle = document.getElementById("toggle-all");
  const create = document.getElementById("new-agent");
  const emptyAction = empty.querySelector("button");
  const filters = [...document.querySelectorAll("[data-filter]")];
  const sections = new Map();
  const expanded = new Map();
  let rendered = [];
  let state;
  let filter = "all";
  let focusId;
  let sequence = 0;

  function row(view) {
    const root = element("div", "agent-row");
    const launch = button("", () => open(view), "agent-open");
    const dot = element("span", "status-dot");
    const identity = element("span", "row-identity");
    const name = element("strong", "agent-name");
    const role = element("span", "agent-role");
    const metadata = element("span", "row-metadata");
    const tags = element("span", "chips");
    const duration = element("span", "chip duration");
    identity.append(name, role);
    metadata.append(tags, duration);
    const content = element("span", "row-content");
    content.append(identity, metadata);
    launch.append(dot, content);
    const actions = element("div", "row-actions");
    const stop = button("中止", () => cancelRun(view), "stop-button");
    const undo = button("取消", cancelDelete, "undo-delete");
    const remove = button("删除", () => deleteAgent(view), "delete-button");
    remove.title = "删除托管记录，保留磁盘会话";
    actions.append(stop, undo, remove);
    root.append(launch, actions);
    return { root, launch, dot, name, role, tags, duration, actions, stop, undo, remove };
  }

  function updateRow(view) {
    const r = view.row ??= row(view);
    const a = view.agent;
    r.root.dataset.status = a.status;
    r.root.dataset.selected = String(view === state.selected || (!state.selected && a.id === focusId && Boolean(focusId)));
    r.launch.setAttribute("aria-label", `打开 ${a.name} · ${statusLabels[a.status]}`);
    r.dot.title = statusLabels[a.status];
    setText(r.name, a.name);
    r.name.title = a.name;
    setText(r.role, a.role);
    r.role.title = a.role || "";
    r.role.hidden = !a.role;
    updateTags(r.tags, a, state.models);
    setText(r.duration, a.status === "running" ? stopwatch(a.run) : a.turns != null ? `${a.turns} 轮` : "");
    r.duration.hidden = !r.duration.textContent;
    r.stop.hidden = a.status !== "running" || !state.tools;
    r.remove.hidden = !state.tools || !a.entry || a.ephemeral;
    r.undo.hidden = r.remove.hidden || !view.confirmDelete;
    r.actions.hidden = r.stop.hidden && r.remove.hidden;
    r.remove.dataset.confirming = String(Boolean(view.confirmDelete));
    setText(r.remove, view.busy === "delete" ? "删除中…" : view.confirmDelete ? "确认删除" : "删除");
    for (const control of [r.stop, r.undo, r.remove]) control.disabled = Boolean(view.busy);
    return r.root;
  }

  function section(key) {
    const root = element("section", "project");
    const head = element("div", "project-header");
    const header = button("", () => { expanded.set(key, header.getAttribute("aria-expanded") !== "true"); render(); changed(); }, "project-toggle");
    const marker = element("span", "folder-glyph");
    const info = element("span", "project-info");
    const name = element("strong", "project-name");
    const path = element("span", "project-path");
    info.append(name, path);
    const counts = element("span", "project-counts");
    const active = element("span", "running-count");
    const total = element("span");
    counts.append(active, total);
    header.append(element("span", "fold-chevron"), marker, info, counts);
    const rows = element("div", "project-rows");
    rows.id = `project-rows-${++sequence}`;
    header.setAttribute("aria-controls", rows.id);
    const add = button("+", () => spawn(path.textContent), "project-add");
    head.append(header, add);
    root.append(head, rows);
    return { root, header, add, name, path, active, total, rows };
  }

  function render() {
    if (!state) return;
    const byAgent = new Map(state.views.map((view) => [view.agent, view]));
    const groups = groupProjects(byAgent.keys());
    const present = new Set(groups.map((group) => group.key));
    for (const key of sections.keys()) if (!present.has(key)) sections.delete(key);
    const totals = { all: byAgent.size, running: 0, recovery: 0, completed: 0 };
    for (const agent of byAgent.keys()) if (Object.hasOwn(totals, agent.status)) totals[agent.status]++;
    for (const control of filters) {
      control.setAttribute("aria-pressed", String(control.dataset.filter === filter));
      setText(control.firstElementChild, totals[control.dataset.filter]);
    }
    const needle = search.value.trim().toLowerCase().replaceAll("\\", "/");
    rendered = [];
    for (const group of groups) {
      if (needle && !`${group.name}\n${group.path}`.toLowerCase().replaceAll("\\", "/").includes(needle)) continue;
      const matches = group.agents.filter((agent) => filter === "all" || agent.status === filter);
      if (!matches.length) continue;
      if (!sections.has(group.key)) sections.set(group.key, section(group.key));
      const s = sections.get(group.key);
      const isOpen = expanded.get(group.key) ?? (group.running > 0 || Boolean(needle) || filter !== "all" || Boolean(focusId && matches.some((agent) => agent.id === focusId)));
      s.header.setAttribute("aria-expanded", String(isOpen));
      s.add.hidden = !state.tools;
      s.add.title = `在 ${group.name} 新建子代理`;
      s.add.setAttribute("aria-label", s.add.title);
      setText(s.name, group.name);
      setText(s.path, group.path);
      s.path.hidden = !group.path;
      s.path.title = group.path;
      setText(s.active, `${group.running} 运行中`);
      setText(s.total, `${group.total} 总计`);
      s.active.hidden = !group.running;
      s.rows.hidden = !isOpen;
      if (isOpen) syncChildren(s.rows, matches.map((agent) => updateRow(byAgent.get(agent))));
      rendered.push({ key: group.key, root: s.root, isOpen });
    }
    syncChildren(projects, rendered.map((group) => group.root));
    setText(count, rendered.length);
    toggle.disabled = !rendered.length;
    setText(toggle, rendered.length && rendered.every((group) => group.isOpen) ? "全部折叠" : "全部展开");
    empty.hidden = rendered.length > 0;
    create.disabled = !state.tools;
    setText(empty.firstElementChild, byAgent.size ? "没有符合条件的项目" : state.loaded ? "暂无子代理" : state.failed ? "暂时无法读取项目" : "正在读取项目…");
    emptyAction.hidden = !byAgent.size && (!state.loaded || !state.tools);
    setText(emptyAction, byAgent.size ? "清除筛选" : "+ 新建子代理");
  }
  create.addEventListener("click", () => spawn());
  emptyAction.addEventListener("click", () => {
    if (!state.views.length) { spawn(); return; }
    filter = "all"; search.value = ""; render(); changed(); search.focus();
  });
  toggle.addEventListener("click", () => {
    const value = !rendered.every((group) => group.isOpen);
    for (const group of rendered) expanded.set(group.key, value);
    render(); changed();
  });
  search.addEventListener("input", render);
  for (const control of filters) control.addEventListener("click", () => { filter = control.dataset.filter; render(); changed(); });
  return { update(next) { state = next; render(); }, tick() {
    for (const view of state?.views ?? []) {
      if (view.agent.status === "running" && view.row?.duration.checkVisibility()) setText(view.row.duration, stopwatch(view.agent.run));
    }
  }, preferences() { return { filter, expanded: Object.fromEntries(expanded) }; }, restore(saved) {
    if (filters.some((control) => control.dataset.filter === saved.filter)) filter = saved.filter;
    for (const [key, open] of Object.entries(saved.expanded ?? {})) if (typeof open === "boolean") expanded.set(key, open);
    render();
  }, options(args) {
    if (filters.some((control) => control.dataset.filter === args?.filter_status)) filter = args.filter_status;
    if (args?.focus_subagent_id) focusId = args.focus_subagent_id;
  } };
}
