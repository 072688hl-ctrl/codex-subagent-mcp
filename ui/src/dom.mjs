export function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = String(text);
  return node;
}

export function button(label, onClick, className = "") {
  const node = element("button", className, label);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

export function setText(node, value) {
  const text = String(value ?? "");
  if (node.textContent !== text) node.textContent = text;
}

// Keep focused controls and expanded disclosures attached across snapshots.
export function syncChildren(parent, nodes) {
  const keep = new Set(nodes);
  for (const child of [...parent.children]) if (!keep.has(child)) child.remove();
  let cursor = parent.firstElementChild;
  for (const node of nodes) {
    if (node !== cursor) parent.insertBefore(node, cursor);
    cursor = node.nextElementSibling;
  }
}

export async function copyText(value, control) {
  try {
    await navigator.clipboard.writeText(value);
    return true;
  } catch {
    const field = element("textarea", "clipboard-source");
    field.readOnly = true;
    field.value = value;
    field.setAttribute("aria-label", "复制内容");
    control.after(field);
    field.focus({ preventScroll: true });
    field.select();
    let copied = false;
    try { copied = Boolean(document.execCommand?.("copy")); } catch { /* Some hosts require manual copy. */ }
    if (!copied) {
      field.addEventListener("blur", () => field.remove(), { once: true });
      return false;
    }
    field.remove();
    control.focus({ preventScroll: true });
    return true;
  }
}

export function copyButton(label, text) {
  let timer;
  const control = button(label, async () => {
    const copied = await copyText(typeof text === "function" ? text() : text, control);
    control.textContent = copied ? "已复制" : "按 Ctrl / ⌘ + C 复制";
    clearTimeout(timer);
    timer = setTimeout(() => { control.textContent = label; }, 1600);
  }, "copy-button");
  return control;
}
