export const list = (value) => Array.isArray(value) ? value : [];
const record = (value) => value && typeof value === "object" && !Array.isArray(value);

export const statusLabels = {
  running: "运行中",
  recovery: "可续跑",
  completed: "已完成",
  failed: "失败",
  cancelled: "已中止",
  idle: "待运行",
};

export function readPayload(result) {
  const structured = result?.structuredContent;
  if (record(structured) && Object.keys(structured).length) return structured;
  const text = result?.content?.[0]?.text;
  if (typeof text === "string") {
    try {
      const payload = JSON.parse(text);
      if (record(payload)) return payload;
    } catch {
      // MCP also allows ordinary text results.
    }
  }
  return record(structured) ? structured : null;
}

export function readSnapshot(payload) {
  const snapshot = payload?.snapshot ?? payload;
  if (Array.isArray(snapshot?.active_runs) && Array.isArray(snapshot.subagents)) return snapshot;
  return null;
}

export function readRuns(payload) {
  const runs = payload?.active_runs ?? payload?.runs ?? [payload?.run ?? payload];
  return list(runs).filter((run) => typeof run?.run_id === "string" && run.run_id);
}

export function identityKeys(item) {
  if (!record(item)) return [];
  return [
    typeof item.subagent_id === "string" && item.subagent_id && `subagent:${item.subagent_id}`,
    typeof item.thread_id === "string" && item.thread_id && `thread:${item.thread_id.toLowerCase()}`,
    typeof item.run_id === "string" && item.run_id && `run:${item.run_id}`,
  ].filter(Boolean);
}

const timestamp = (value) => Date.parse(value) || 0;
const updated = (item) => timestamp(item.updated_at || item.finished_at || item.started_at || item.created_at);
const newestFirst = (a, b) => updated(b) - updated(a);
const statusOrder = ["running", "recovery", "failed", "cancelled", "completed", "idle"];
const collate = new Intl.Collator("zh-CN", { numeric: true, sensitivity: "base" });

export function modelLabel(slug, models) {
  return list(models).find((model) => model.slug === slug)?.display_name || slug || "";
}

export function sandboxLabel(value) {
  if (value === "danger-full-access") return "full-access";
  if (value === "workspace-write") return "workspace";
  return value || "";
}

export function projectInfo(cwd) {
  const raw = typeof cwd === "string" ? cwd.trim() : "";
  if (!raw) return { key: "none", path: "", name: "未指定项目" };
  const windows = /^[a-z]:|^[/\\]{2}/i.test(raw) || raw.includes("\\");
  const separator = windows ? "\\" : "/";
  const path = windows ? raw.replaceAll("/", "\\").replace(/^\\\\\?\\UNC\\/i, "\\\\").replace(/^\\\\\?\\(?=[a-z]:)/i, "") : raw;
  const root = windows ? (path.match(/^(?:\\\\[^\\]+\\[^\\]+\\?|[a-z]:\\?|\\)/i)?.[0] ?? "") : path.startsWith("/") ? "/" : "";
  const parts = [];
  for (const part of path.slice(root.length).split(separator)) {
    if (!part || part === ".") continue;
    if (part === ".." && parts.length && parts.at(-1) !== "..") parts.pop();
    else if (part !== ".." || !root.endsWith(separator)) parts.push(part);
  }
  const prefix = root.replace(/^[a-z]:/i, (drive) => drive.toUpperCase());
  const normalized = (prefix + parts.join(separator) || ".").replace(/^(\\\\[^\\]+\\[^\\]+)\\$/, "$1");
  return {
    key: windows ? `win:${normalized.toLowerCase()}` : `path:${normalized}`,
    path: normalized,
    name: parts.at(-1) || normalized.split(separator).filter(Boolean).at(-1) || normalized,
  };
}

export function groupProjects(agents) {
  const projects = new Map();
  for (const agent of agents) {
    const info = projectInfo(agent.cwd);
    let project = projects.get(info.key);
    if (!project) {
      project = { ...info, agents: [], running: 0, recovery: 0, total: 0 };
      projects.set(info.key, project);
    }
    project.agents.push(agent);
    project.total++;
    if (agent.status === "running") project.running++;
    if (agent.status === "recovery") project.recovery++;
  }
  return [...projects.values()].sort((a, b) => Number(b.running > 0) - Number(a.running > 0) ||
    Number(!a.path) - Number(!b.path) || collate.compare(a.name, b.name) || collate.compare(a.path, b.path));
}

export function mergeAgents(snapshot) {
  const groups = new Set();
  const byIdentity = new Map();

  function add(item, kind) {
    const keys = identityKeys(item);
    if (!keys.length) return;
    const matches = new Set(keys.map((key) => byIdentity.get(key)).filter(Boolean));
    const group = matches.values().next().value ?? { keys: new Set(), records: [], runs: [] };
    groups.add(group);
    group[kind].push(item);
    for (const match of matches) {
      if (match === group) continue;
      group.records.push(...match.records);
      group.runs.push(...match.runs);
      for (const key of match.keys) group.keys.add(key);
      groups.delete(match);
    }
    for (const key of keys) group.keys.add(key);
    for (const key of group.keys) byIdentity.set(key, group);
  }

  for (const entry of list(snapshot.subagents)) add(entry, "records");
  for (const run of list(snapshot.active_runs)) add(run, "runs");

  const agents = [...groups].map(({ keys, records, runs }) => {
    const entry = records.sort(newestFirst)[0];
    runs.sort(newestFirst);
    // Concurrent sends on a thread wait on the server's session lock. Keep the
    // stopwatch, live events and stop button attached to the executing run.
    const running = runs.filter((run) => run.status === "running");
    const active = running.find((run) => run.progress?.event_count > 0 || run.progress?.last_event_type) ?? running.at(-1);
    const run = active ?? runs[0];
    const id = entry?.subagent_id || run?.subagent_id || runs.find((item) => item.subagent_id)?.subagent_id;
    const thread = entry?.thread_id || run?.thread_id || runs.find((item) => item.thread_id)?.thread_id;
    const ephemeral = Boolean(run?.ephemeral || entry?.ephemeral);
    const canResume = Boolean(id && thread && !ephemeral);
    const entryIsNewer = entry && run && !active && updated(entry) > updated(run);
    const current = entryIsNewer ? entry : run;
    const recovery = canResume && Boolean(entry?.has_pending_recovery ||
      (!entryIsNewer && run?.resumable && (run.status === "cancelled" || run.status === "failed")));

    let status = "idle";
    if (active) status = "running";
    else if (recovery) status = "recovery";
    else if (!entryIsNewer && statusOrder.includes(run?.status)) status = run.status;
    else if (entry?.last_ok === true) status = "completed";
    else if (entry?.last_ok === false) status = "failed";

    return {
      keys: [...keys], entry, run, runs, id, thread, ephemeral, canResume, recovery, status,
      name: entry?.name || current?.name || run?.name || id || thread || run?.run_id,
      role: current?.role || entry?.role || run?.role,
      model: current?.model || entry?.model || run?.model,
      effort: current?.reasoning_effort || entry?.reasoning_effort || run?.reasoning_effort,
      sandbox: current?.sandbox || entry?.sandbox || run?.sandbox,
      cwd: current?.cwd || entry?.cwd || run?.cwd,
      turns: entry?.turn_count ?? run?.turn_count,
      updated: Math.max(entry ? updated(entry) : 0, run ? updated(run) : 0),
    };
  });

  return agents.sort((a, b) => statusOrder.indexOf(a.status) - statusOrder.indexOf(b.status) || b.updated - a.updated);
}

export function elapsed(run, now = Date.now()) {
  if (!run) return null;
  const started = timestamp(run.started_at);
  const finished = timestamp(run.finished_at);
  if (run.status !== "running" && started && finished) return Math.max(0, (finished - started) / 1000);
  if (Number.isFinite(run.elapsed_seconds)) {
    const sinceSnapshot = run.status === "running" && run.observedAt ? Math.max(0, now - run.observedAt) / 1000 : 0;
    return (run.status === "running" ? run.anchorSeconds ?? run.elapsed_seconds : run.elapsed_seconds) + sinceSnapshot;
  }
  if (run.status === "running" && started) return Math.max(0, (now - started) / 1000);
  return run.duration_seconds ?? null;
}

export function observeRun(run, prior, now = Date.now()) {
  if (run.status !== "running" || !Number.isFinite(run.elapsed_seconds)) return run;
  if (prior?.status === "running" && prior.observedAt && prior.updated_at === run.updated_at && prior.elapsed_seconds === run.elapsed_seconds) {
    return { ...run, observedAt: prior.observedAt, anchorSeconds: prior.anchorSeconds };
  }
  const previous = prior?.status === "running" ? elapsed(prior, now) : 0;
  return { ...run, observedAt: now, anchorSeconds: Math.max(run.elapsed_seconds, previous ?? 0) };
}

// Keep one contiguous chronological window. New snapshots replace overlapping turns.
export function mergeDetailPage(previous, data, before) {
  const page = data.subagent;
  if (!page) return null;
  const turns = list(page.turns);
  const total = data.total_turns ?? page.turn_count ?? turns.length;
  const first = data.oldest_turn_ordinal ?? Math.max(1, (before ? before - 1 : total) - turns.length + 1);
  const detail = { ...page, turns, turn_count: total, oldest_turn_ordinal: first, has_more_turns: data.has_more_turns === true };
  if (!previous?.turns.length) return detail;
  const oldFirst = previous.oldest_turn_ordinal;
  if (before != null) {
    if (first >= oldFirst || first + turns.length < oldFirst) throw new Error("未能取得相邻的更早轮次");
    return { ...previous, oldest_turn_ordinal: first, has_more_turns: detail.has_more_turns,
      content_truncated: Boolean(previous.content_truncated || page.content_truncated),
      turns: [...turns.slice(0, oldFirst - first), ...previous.turns] };
  }
  if (total >= previous.turn_count && oldFirst < first && oldFirst + previous.turns.length >= first) {
    return { ...detail, oldest_turn_ordinal: oldFirst, has_more_turns: previous.has_more_turns,
      content_truncated: Boolean(previous.content_truncated || page.content_truncated),
      turns: [...previous.turns.slice(0, first - oldFirst), ...turns] };
  }
  return detail;
}
