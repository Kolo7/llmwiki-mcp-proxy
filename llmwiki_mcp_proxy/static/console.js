"use strict";
const $ = (id) => document.getElementById(id);
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const labels = {
  running: "运行中",
  stopped: "已停止",
  error: "异常",
  starting: "启动中",
  stopping: "停止中",
  removing: "移除中",
};
const actionNames = {
  rollback: "撤回未完成目标",
  add_instance: "创建 / 恢复",
  start_instance: "启动",
  stop_instance: "停止",
  remove_instance: "删除",
  create: "创建",
  clone: "复制",
  restart: "重启",
  update: "修改描述",
  import: "导入",
  export: "导出",
};
let state = { instances: [], history: [] },
  selected = new Set(),
  busy = false,
  loading = false,
  timer,
  editorMode = "",
  sourceSlug = "",
  confirmation = null;
let preferences;
try {
  preferences = JSON.parse(localStorage.getItem("llmwiki-console") || "{}");
} catch {
  preferences = {};
}
const bytes = (n) =>
  n == null
    ? "未知"
    : n < 1024
      ? `${n} B`
      : n < 1048576
        ? `${(n / 1024).toFixed(1)} KiB`
        : `${(n / 1048576).toFixed(1)} MiB`;
const date = (n) =>
  n
    ? new Date(typeof n === "number" ? n * 1000 : n).toLocaleString("zh-CN", {
        hour12: false,
      })
    : "暂无内容";
function savePreferences() {
  try {
    localStorage.setItem("llmwiki-console", JSON.stringify(preferences));
  } catch {
    /* A private browser can still use the console. */
  }
}
function notice(message, type = "success") {
  $("notice").hidden = false;
  $("notice").className = type;
  $("notice").textContent = message;
}
async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {
      ...(options.body && typeof options.body === "string"
        ? { "Content-Type": "application/json" }
        : {}),
      ...options.headers,
    },
  });
  const data = await response.json();
  if (!response.ok) throw Error(data.error || `请求失败 (${response.status})`);
  return data;
}
async function action(name, data) {
  return api(`/console/api/actions/${name}`, {
    method: "POST",
    body: JSON.stringify(data),
  });
}
function controls() {
  document
    .querySelectorAll("button:not([data-close])")
    .forEach((b) => (b.disabled = busy));
  $("batch-start").disabled = busy || !selected.size;
  $("batch-stop").disabled = busy || !selected.size;
}
async function operate(label, operation) {
  if (busy) return null;
  busy = true;
  controls();
  notice(`${label}进行中，请稍候。完成前可以继续查看其他工作空间。`, "pending");
  try {
    const result = await operation();
    notice(result.message || `${label}已完成`);
    return result;
  } catch (e) {
    notice(`${label}失败：${e.message}`, "failure");
    return null;
  } finally {
    busy = false;
    controls();
    await refresh();
  }
}
function filtered() {
  let rows = state.instances.filter(
    (r) =>
      `${r.slug} ${r.description}`
        .toLowerCase()
        .includes($("search").value.toLowerCase()) &&
      ($("filter").value === "all" || r.status === $("filter").value),
  );
  const sort = $("sort").value;
  return rows.sort((a, b) =>
    sort === "updated"
      ? (b.updated_at || 0) - (a.updated_at || 0)
      : sort === "status"
        ? a.status.localeCompare(b.status) || a.slug.localeCompare(b.slug)
        : a.slug.localeCompare(b.slug),
  );
}
function render() {
  const expanded = new Set(
    [...document.querySelectorAll(".card details[open]")].map(
      (d) => d.closest("[data-slug]").dataset.slug,
    ),
  );
  const rows = filtered();
  $("visible-count").textContent = `${rows.length} 个`;
  $("selected-count").textContent = `已选 ${selected.size} 项`;
  $("select-all").checked =
    !!rows.length && rows.every((r) => selected.has(r.slug));
  $("select-all").indeterminate =
    rows.some((r) => selected.has(r.slug)) && !$("select-all").checked;
  $("grid").className = `grid ${$("view").value}`;
  if (!rows.length) {
    $("grid").innerHTML =
      `<div class="empty">${state.instances.length ? "没有匹配的工作空间，请调整搜索或筛选。" : "还没有工作空间。点击右上角「创建工作空间」，开始整理你的知识。"}</div>`;
    controls();
    return;
  }
  $("grid").innerHTML = rows
    .map(
      (r) =>
        `<article class="card ${esc(r.status)} ${selected.has(r.slug) ? "selected" : ""}" data-slug="${esc(r.slug)}"><div class="cardtop"><label><input class="select-space" type="checkbox" aria-label="选择 ${esc(r.slug)}" ${selected.has(r.slug) ? "checked" : ""}><span class="slug">${esc(r.slug)}</span></label><span class="badge ${esc(r.status)}">${esc(labels[r.status] || r.status)}</span></div><p class="description">${esc(r.description)}</p>${r.available ? `<a class="url" href="/console/open/${esc(r.slug)}" target="_blank" rel="noopener noreferrer">${esc(r.web_url)}</a>` : `<span class="url">${esc(r.web_url)}</span>`}<div class="metrics"><div><span>文档与附件</span><strong>${r.documents ?? "未知"}</strong></div><div><span>内容占用</span><strong>${bytes(r.bytes)}</strong></div></div><div class="modified">最近更新 ${date(r.updated_at)}</div><p class="availability">${esc(r.available ? "可用 · 可以浏览与编辑" : r.status === "stopped" ? "不可用 · 需启动后恢复" : r.reason || "正在处理，请稍候")}${r.stats_error ? " · 内容统计暂不可用" : ""}</p><div class="cardactions">${r.available ? `<a href="/console/open/${esc(r.slug)}" target="_blank" rel="noopener noreferrer">打开工作空间</a>` : `<button data-action="open-stopped">${r.status === "stopped" ? "需先启动" : "暂不可用"}</button>`}<button data-action="${r.status === "running" ? "stop" : "start"}">${r.status === "running" ? "停止" : "启动"}</button><button data-action="clone">复制</button><details ${expanded.has(r.slug) ? "open" : ""}><summary>更多操作</summary><div class="moreactions">${r.status === "running" ? '<button data-action="restart">重启</button>' : ""}<button data-action="update">修改描述</button><button data-action="export">导出备份</button><button data-action="diagnose">诊断</button><button class="danger" data-action="remove">删除</button></div></details></div></article>`,
    )
    .join("");
  controls();
}
async function refresh() {
  if (loading) return;
  loading = true;
  try {
    const data = await api("/console/api/instances");
    state = data;
    for (const slug of selected)
      if (!data.instances.some((r) => r.slug === slug)) selected.delete(slug);
    for (const key of ["total", "running", "stopped", "error"])
      $(key).textContent = data.summary[key];
    $("resources").textContent =
      `${data.summary.documents} / ${bytes(data.summary.bytes)}`;
    $("updated").textContent =
      `同步于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
    const current = preferences.defaultSlug || data.default_slug;
    $("default-space").innerHTML =
      '<option value="">选择工作空间</option>' +
      data.instances
        .map((r) => `<option value="${esc(r.slug)}">${esc(r.slug)}</option>`)
        .join("");
    $("default-space").value = current;
    render();
    renderHistory();
  } catch (e) {
    notice(`刷新失败：${e.message}。可手动重试。`, "failure");
  } finally {
    loading = false;
  }
}
function renderHistory() {
  const entries = state.history.slice(0, 40);
  $("history-list").innerHTML = entries.length
    ? entries
        .map(
          (h) =>
            `<div class="historyrow"><time>${date(h.time)}</time><span class="${h.success ? "" : "failed"}">${esc(actionNames[h.action] || h.action)} · ${h.success ? "成功" : "失败"}</span><div><strong>${esc(h.slug)}</strong><p>${esc(h.result)}</p></div></div>`,
        )
        .join("")
    : '<p class="subtitle">暂无操作记录。MCP 和控制台的生命周期操作都会显示在这里。</p>';
}
function edit(mode, record = {}) {
  editorMode = mode;
  sourceSlug = record.slug || "";
  $("editor-form").reset();
  $("form-error").textContent = "";
  $("slug").readOnly = mode === "update";
  $("slug").value =
    mode === "clone"
      ? `${record.slug}-copy`.slice(0, 63)
      : mode === "update"
        ? record.slug
        : "";
  $("description").value =
    mode === "clone"
      ? `${record.description}（副本）`
      : record.description || "";
  $("notes").value = record.notes || "";
  $("notes-label").hidden = mode !== "update";
  $("file-label").hidden = mode !== "import";
  $("backup-file").required = mode === "import";
  $("dialog-title").textContent = {
    create: "创建工作空间",
    clone: `复制 ${record.slug}`,
    update: "修改描述与备注",
    import: "从备份创建工作空间",
  }[mode];
  $("dialog-help").textContent =
    mode === "clone"
      ? "复制文档、目录与附件，新旧空间完全独立。源空间保持当前状态。"
      : mode === "update"
        ? "slug 是固定路由标识，不允许修改。中文项目名请写在描述中。"
        : mode === "import"
          ? "选择由本控制台导出的 ZIP。已有工作空间拒绝覆盖；已移除的同名空间将在新目录恢复，原保留数据不变。"
          : "创建后自动分配地址并启动。同名已移除的工作空间会恢复保留数据。";
  $("submit-editor").textContent = {
    create: "创建并启动",
    clone: "复制并启动",
    update: "保存修改",
    import: "导入并启动",
  }[mode];
  validateSlug();
  $("editor").showModal();
  $("slug").focus();
}
function validateSlug() {
  const slug = $("slug").value;
  let error = "";
  if (!/^[a-z0-9-]{1,63}$/.test(slug))
    error = "只接受 1–63 个 ASCII 小写字母、数字、连字符，不允许中文。";
  else if (
    editorMode !== "update" &&
    state.instances.some((r) => r.slug === slug)
  )
    error = "该 slug 已存在，请换一个名称。";
  $("slug").setCustomValidity(error);
  $("slug-help").textContent = error || "格式正确。slug 创建后不能修改。";
  return !error;
}
$("slug").addEventListener("input", validateSlug);
$("editor-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!validateSlug()) return;
  const data = {
    slug: $("slug").value,
    description: $("description").value,
    notes: $("notes").value,
    source: sourceSlug,
  };
  const mode = editorMode,
    file = $("backup-file").files[0],
    buttonText = $("submit-editor").textContent;
  $("submit-editor").textContent = "正在处理，请稍候…";
  $("form-error").textContent = "";
  const result = await operate($("dialog-title").textContent, () =>
    mode === "import"
      ? api(
          `/console/api/import?${new URLSearchParams({ slug: data.slug, description: data.description })}`,
          {
            method: "POST",
            body: file,
            headers: { "Content-Type": "application/zip" },
          },
        )
      : action(mode, data),
  );
  $("submit-editor").textContent = buttonText;
  if (result) {
    $("editor").close();
    if (mode === "create" || mode === "clone" || mode === "import")
      showResult(result.message, data.slug);
  } else {
    $("form-error").textContent = $("notice").textContent;
  }
});
function confirmAction(actionName, slug = "") {
  confirmation = { action: actionName, slug };
  $("confirm-slug").value = "";
  $("confirm-error").textContent = "";
  $("confirm-label").hidden = actionName !== "remove";
  $("confirm-title").textContent =
    actionName === "remove" ? "确认删除工作空间" : "确认清空操作历史";
  $("confirm-text").textContent =
    actionName === "remove"
      ? `「${slug}」将停止，并从列表和 MCP 路由中消失。数据目录始终保留，可通过同名创建恢复。请输入 slug 再确认。`
      : "最近操作记录将被清空，此操作无法撤销，工作空间及数据不受影响。";
  $("confirm-submit").textContent =
    actionName === "remove" ? "确认删除，保留数据" : "确认清空历史";
  $("confirm").showModal();
}
$("confirm-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const { action: name, slug } = confirmation;
  if (name === "remove" && $("confirm-slug").value !== slug) {
    $("confirm-error").textContent = "输入的 slug 不匹配。";
    return;
  }
  const buttonText = $("confirm-submit").textContent;
  $("confirm-submit").textContent = "正在处理，请稍候…";
  const result = await operate(
    name === "remove" ? `删除 ${slug}` : "清空历史",
    () => action(name, { slug, confirm: name === "remove" ? slug : true }),
  );
  $("confirm-submit").textContent = buttonText;
  if (result) $("confirm").close();
  else $("confirm-error").textContent = $("notice").textContent;
});
function details(title, body) {
  $("details-title").textContent = title;
  $("details-body").replaceChildren(body);
  $("details").showModal();
}
function showResult(message, slug) {
  const container = document.createElement("div");
  const p = document.createElement("p");
  p.textContent = message;
  container.append(p);
  const a = document.createElement("a");
  a.textContent = `打开 ${slug}`;
  a.href = `/console/open/${slug}`;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  container.append(a);
  details("工作空间已就绪", container);
}
$("grid").addEventListener("change", (e) => {
  if (e.target.matches(".select-space")) {
    const slug = e.target.closest("[data-slug]").dataset.slug;
    e.target.checked ? selected.add(slug) : selected.delete(slug);
    render();
  }
});
$("grid").addEventListener("click", async (e) => {
  const button = e.target.closest("[data-action]");
  if (!button || busy) return;
  const slug = button.closest("[data-slug]").dataset.slug,
    record = state.instances.find((r) => r.slug === slug),
    name = button.dataset.action;
  if (["clone", "update"].includes(name)) return edit(name, record);
  if (name === "remove") return confirmAction("remove", slug);
  if (name === "open-stopped")
    return notice(
      `${slug} 暂不可用，需启动后恢复。请点击「启动」，成功后再打开。`,
      "failure",
    );
  if (name === "diagnose") {
    const pre = document.createElement("pre");
    pre.textContent = `工作空间：${slug}\n状态：${labels[record.status]}\n可用：${record.available ? "是" : "否"}\n原因：${record.reason || "未发现异常"}\n地址：${record.web_url}\n数据目录：${record.data_path}\n内容统计：${record.stats_error || "正常"}\n备注：${record.notes || "无"}\n\n最近失败记录：\n${
      state.history
        .filter((h) => h.slug === slug && !h.success)
        .slice(0, 5)
        .map((h) => `${date(h.time)} ${h.result}`)
        .join("\n") || "无"
    }`;
    return details(`诊断 ${slug}`, pre);
  }
  if (name === "export") {
    const result = await operate(`导出 ${slug}`, async () => {
      const response = await fetch(`/console/api/instances/${slug}/export`);
      if (!response.ok) {
        const error = await response.json();
        throw Error(error.error);
      }
      const blob = await response.blob(),
        url = URL.createObjectURL(blob),
        a = document.createElement("a");
      a.href = url;
      a.download = `${slug}-backup.zip`;
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 60000);
      return { message: `${slug} 内容备份已下载。` };
    });
    return result;
  }
  await operate(
    `${{ start: "启动", stop: "停止", restart: "重启" }[name]} ${slug}`,
    () => action(name, { slug }),
  );
});
$("select-all").addEventListener("change", (e) => {
  for (const r of filtered())
    e.target.checked ? selected.add(r.slug) : selected.delete(r.slug);
  render();
});
for (const name of ["start", "stop"])
  $("batch-" + name).addEventListener("click", async () => {
    const result = await operate(
      `批量${name === "start" ? "启动" : "停止"}`,
      () => action("batch", { action: name, slugs: [...selected] }),
    );
    if (result) {
      const pre = document.createElement("pre");
      pre.textContent = result.results
        .map((r) => `${r.success ? "成功" : "失败"} · ${r.slug}\n${r.result}`)
        .join("\n\n");
      details("批量操作结果", pre);
      const failed = result.results.filter((r) => !r.success).length;
      notice(
        `批量完成：${result.results.length - failed} 项成功，${failed} 项失败。`,
        failed ? "failure" : "success",
      );
    }
  });
$("create-button").addEventListener("click", () => edit("create"));
$("import-button").addEventListener("click", () => edit("import"));
$("refresh").addEventListener("click", refresh);
$("search").addEventListener("input", render);
for (const key of ["filter", "sort", "view"])
  $(key).addEventListener("change", () => {
    preferences[key] = $(key).value;
    savePreferences();
    render();
  });
$("clear-history").addEventListener("click", () =>
  confirmAction("clear-history"),
);
function setTimer() {
  clearInterval(timer);
  const interval = Number($("interval").value);
  if (interval)
    timer = setInterval(() => {
      if (!document.hidden) refresh();
    }, interval * 1000);
  preferences.interval = $("interval").value;
  savePreferences();
}
$("interval").addEventListener("change", setTimer);
$("default-space").addEventListener("change", () => {
  preferences.defaultSlug = $("default-space").value;
  savePreferences();
});
$("open-default").addEventListener("click", () => {
  const slug = $("default-space").value,
    record = state.instances.find((r) => r.slug === slug);
  if (!record?.available)
    return notice("默认工作空间不可用，需启动后恢复。", "failure");
  window.open(`/console/open/${slug}`, "_blank", "noopener,noreferrer");
});
document
  .querySelectorAll("[data-close]")
  .forEach((b) =>
    b.addEventListener("click", () => $(b.dataset.close).close()),
  );
for (const key of ["filter", "sort", "view", "interval"])
  if (preferences[key] !== undefined) $(key).value = preferences[key];
setTimer();
refresh();
