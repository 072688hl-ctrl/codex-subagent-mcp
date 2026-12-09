import { createRunOptions } from "./resume-panel.mjs";

export function createSpawnDialog(launch, report) {
  const dialog = document.getElementById("spawn-dialog");
  const form = dialog.querySelector("form");
  const { cwd, name, prompt } = form.elements;
  const message = form.querySelector("[role=status]");
  const submit = form.querySelector('[type="submit"]');
  const options = createRunOptions(validate);
  const labels = [...form.querySelectorAll(".spawn-options label")];
  [options.model, options.effort, options.sandbox].forEach((node, index) => labels[index].append(node));
  form.querySelector(".spawn-options").after(options.custom);
  let pending = false, lastCwd = "";
  try { lastCwd = sessionStorage.getItem("codex-subagents.last-cwd") || ""; } catch { /* Opaque host origins. */ }

  function validate() { submit.disabled = pending || !prompt.value.trim() || !options.valid; }
  for (const button of form.querySelectorAll(".dialog-close, .dialog-cancel")) button.addEventListener("click", () => dialog.close());
  prompt.addEventListener("input", validate);
  dialog.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const controls = [...form.querySelectorAll("button, input, textarea, select")].filter((node) => !node.disabled && node.checkVisibility());
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const dir = cwd.value.trim(), alias = name.value.trim();
    const args = { ...options.values(), ...(dir && { cwd: dir }), ...(alias && { name: alias }), prompt: prompt.value.trim(), background: true };
    pending = true;
    validate();
    submit.textContent = "创建中…";
    message.hidden = true;
    try {
      const open = await launch(args);
      lastCwd = dir;
      try { sessionStorage.setItem("codex-subagents.last-cwd", dir); } catch { /* Optional convenience. */ }
      if (dialog.open) dialog.close();
      form.reset();
      open();
    } catch (error) {
      if (dialog.open) { message.textContent = error.message; message.dataset.tone = "error"; message.hidden = false; }
      else report(error.message);
    } finally { pending = false; submit.textContent = "创建并运行"; validate(); }
  });
  return { dialog, open(snapshot, project, fallback) {
    if (dialog.open) return;
    if (!pending) {
      cwd.value = project ?? (lastCwd || fallback || "");
      options.reset(); options.update(snapshot);
      message.hidden = true;
      validate();
    }
    dialog.showModal();
    (cwd.value ? prompt : cwd).focus();
  } };
}
