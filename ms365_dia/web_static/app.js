"use strict";

const token = document.querySelector('meta[name="csrf-token"]').content;
const $ = (id) => document.getElementById(id);

const model = { sets: [], version: "", mode: "subset", ip: new Set(), url: new Set(), known: new Set() };
let previewTimer = null;
let busy = false;
const COLLAPSE_OVER = 8;

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") el.className = value;
    else if (key === "checked" || key === "disabled") el[key] = Boolean(value);
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value);
  }
  for (const child of children) el.append(child);
  return el;
}

async function api(path, body) {
  const options = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": token }, body: JSON.stringify(body) };
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

function setStatus(text, kind) {
  const el = $("status");
  el.textContent = text;
  el.className = "status" + (kind ? " " + kind : "");
}

function lines(text) {
  return text.split("\n").map((s) => s.trim()).filter(Boolean);
}

function currentSelection() {
  return {
    mode: model.mode,
    ip_set_ids: [...model.ip],
    url_set_ids: [...model.url],
    known_set_ids: [...model.known],
    extra_prefixes: lines($("extra-prefixes").value),
    extra_urls: lines($("extra-urls").value),
  };
}

// ---- rendering ------------------------------------------------------------------------
function renderTarget(state) {
  const dl = $("target-info");
  dl.replaceChildren();
  const rows = [
    ["Policy Group", state.policyGroup],
    ["対象ルータ", state.targets.join(", ")],
    ["Service VPN", state.serviceVpns.join(", ")],
    ["IP リスト名", state.prefixList],
    ["カスタムアプリ名", state.customApp],
    ["アプリリスト名", state.appList],
    ["Traffic Policy 名", state.trafficPolicy],
    ["前回の適用", state.applied.version
      ? `MS365 ${state.applied.version} / IP ${state.applied.prefixes} 件 / URL ${state.applied.urls} 件（${state.applied.lastDeployed || "デプロイ記録なし"}）`
      : "まだ適用していません"],
  ];
  for (const [key, value] of rows) dl.append(h("dt", {}, key), h("dd", {}, value));
  $("names").replaceChildren(
    "作成・更新されるオブジェクト: ",
    ...[state.prefixList, state.customApp, state.appList, state.trafficPolicy].flatMap((n, i) => [i ? " / " : "", h("code", {}, n)]),
    h("div", { class: "hint" }, "カスタムアプリ名は必ず末尾が -Custom になり、既存名と重複する場合は実行前に停止します。"),
  );
}

function groupSets() {
  const groups = new Map();
  for (const item of model.sets) {
    if (!groups.has(item.appName)) groups.set(item.appName, []);
    groups.get(item.appName).push(item);
  }
  return [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]));
}

function tristate(box, ids, chosen) {
  const on = ids.filter((id) => chosen.has(id)).length;
  box.checked = ids.length > 0 && on === ids.length;
  box.indeterminate = on > 0 && on < ids.length;
  box.disabled = ids.length === 0;
}

function renderGroups() {
  const root = $("groups");
  root.replaceChildren();
  for (const [name, items] of groupSets()) {
    const ipIds = items.filter((s) => s.ips.length).map((s) => s.id);
    const urlIds = items.filter((s) => s.urls.length).map((s) => s.id);
    const ipAll = h("input", { type: "checkbox" });
    const urlAll = h("input", { type: "checkbox" });
    const rows = [];

    const refreshGroup = () => { tristate(ipAll, ipIds, model.ip); tristate(urlAll, urlIds, model.url); };
    const toggleAll = (ids, chosen, box) => () => {
      for (const id of ids) (box.checked ? chosen.add(id) : chosen.delete(id));
      for (const row of rows) row.sync();
      refreshGroup();
      schedulePreview();
    };
    ipAll.addEventListener("change", toggleAll(ipIds, model.ip, ipAll));
    urlAll.addEventListener("change", toggleAll(urlIds, model.url, urlAll));

    const tbody = h("tbody");
    for (const item of items) {
      const ipBox = h("input", { type: "checkbox", disabled: item.ips.length === 0 });
      const urlBox = h("input", { type: "checkbox", disabled: item.urls.length === 0 });
      const sync = () => { ipBox.checked = model.ip.has(item.id); urlBox.checked = model.url.has(item.id); };
      ipBox.addEventListener("change", () => { (ipBox.checked ? model.ip.add(item.id) : model.ip.delete(item.id)); refreshGroup(); schedulePreview(); });
      urlBox.addEventListener("change", () => { (urlBox.checked ? model.url.add(item.id) : model.url.delete(item.id)); refreshGroup(); schedulePreview(); });
      rows.push({ sync });
      sync();

      const isNew = model.known.size > 0 && !model.known.has(item.id);
      const ports = [item.tcpPorts && `TCP ${item.tcpPorts}`, item.udpPorts && `UDP ${item.udpPorts}`].filter(Boolean).join(" / ");
      const unsupported = item.urls.filter((u) => !u.supported).length;
      tbody.append(h("tr", {},
        h("td", {},
          h("span", { class: `badge ${item.category}` }, item.category),
          isNew ? h("span", { class: "badge new" }, "新規") : "",
          h("div", { class: "hint" }, `ID ${item.id}${item.required ? " ・必須" : ""}${item.expressRoute ? " ・ExpressRoute" : ""}`),
          h("div", { class: "hint" }, ports),
          item.notes ? h("div", { class: "hint" }, item.notes) : ""),
        h("td", { class: "check" }, h("label", {}, ipBox, ` IP（${item.ips.length}）`),
          item.ips.length ? h("details", {}, h("summary", {}, "表示"), h("pre", {}, item.ips.join("\n"))) : ""),
        h("td", { class: "check" }, h("label", {}, urlBox, ` URL（${item.urls.length}）`),
          item.urls.length ? h("details", {}, h("summary", {}, "表示"),
            h("pre", {}, item.urls.map((u) => u.value + (u.supported ? "" : "  （取り込み不可）")).join("\n"))) : "",
          unsupported ? h("div", { class: "hint" }, `${unsupported} 件は取り込めません`) : ""),
      ));
    }
    refreshGroup();
    const table = h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "区分"), h("th", {}, "IP"), h("th", {}, "URL"))), tbody);
    const toggle = h("button", { type: "button" });
    const setOpen = (open) => { table.hidden = !open; toggle.textContent = open ? "閉じる" : `開く（${items.length} 件）`; };
    toggle.addEventListener("click", () => setOpen(table.hidden));
    setOpen(items.length <= COLLAPSE_OVER);
    root.append(h("div", { class: "group" },
      h("header", {}, h("h3", {}, name),
        h("label", {}, ipAll, " IP すべて"), h("label", {}, urlAll, " URL すべて"), toggle),
      table));
  }
}

function applyMode() {
  $("subset-card").hidden = model.mode !== "subset";
  for (const radio of document.querySelectorAll('input[name="mode"]')) radio.checked = radio.value === model.mode;
}

// ---- preview ---------------------------------------------------------------------------
function schedulePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(refreshPreview, 250);
}

async function refreshPreview() {
  try {
    const result = await api("/api/preview", { selection: currentSelection() });
    $("summary").textContent = `IPv4 プレフィックス ${result.prefixes.length} 件 ／ URL ${result.urls.length} 件`
      + (result.skippedUrls.length ? `（取り込めない URL ${result.skippedUrls.length} 件を除く）` : "");
    $("prefix-list").textContent = result.prefixes.join("\n") || "（なし）";
    $("url-list").textContent = result.urls.join("\n") || "（なし）";
    $("skipped-list").textContent = result.skippedUrls.join("\n");
    $("skipped-box").hidden = result.skippedUrls.length === 0;
    const empty = result.prefixes.length === 0 && result.urls.length === 0;
    if (empty) $("summary").textContent += " — 何も選ばれていません（適用できません）";
    for (const id of ["apply", "force"]) $(id).disabled = busy || empty;
  } catch (error) {
    $("summary").textContent = `計算できません: ${error.message}`;
  }
}

// ---- actions ---------------------------------------------------------------------------
function setBusy(value) {
  busy = value;
  for (const id of ["save", "check-names", "dry-run", "apply", "force", "reload-catalog"]) $(id).disabled = value;
  if (!value) refreshPreview();
}

async function save() {
  await api("/api/selection", { selection: currentSelection() });
  for (const item of model.sets) model.known.add(item.id);
}

async function pollJob() {
  let since = 0;
  const log = $("log");
  for (;;) {
    const job = await api(`/api/job?since=${since}`);
    if (job.lines.length) {
      log.textContent += job.lines.join("\n") + "\n";
      log.scrollTop = log.scrollHeight;
    }
    since = job.next;
    if (!job.running) return job;
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

async function run(kind, label) {
  setBusy(true);
  $("log").textContent = "";
  try {
    setStatus("選択を保存しています…");
    await save();
    setStatus(`${label}を実行中…`);
    await api("/api/run", { kind });
    const job = await pollJob();
    if (job.ok) setStatus(`${label}が完了しました。`, "ok");
    else setStatus(`${label}に失敗しました: ${job.error}`, "err");
    api("/api/state").then(renderTarget).catch(() => {});
  } catch (error) {
    setStatus(`${label}に失敗しました: ${error.message}`, "err");
  } finally {
    setBusy(false);
  }
}

function confirmRun(message, kind, label) {
  if (window.confirm(message)) run(kind, label);
}

async function loadCatalog(refresh) {
  setStatus("Microsoft から取得しています…");
  const data = await api("/api/catalog" + (refresh ? "?refresh=1" : ""));
  model.sets = data.sets;
  model.version = data.version;
  const selection = data.selection;
  model.mode = selection.mode;
  model.ip = new Set(selection.ip_set_ids);
  model.url = new Set(selection.url_set_ids);
  model.known = new Set(selection.known_set_ids);
  $("extra-prefixes").value = selection.extra_prefixes.join("\n");
  $("extra-urls").value = selection.extra_urls.join("\n");
  const records = model.sets.length;
  $("catalog-info").textContent = `Microsoft 365 の最新バージョン: ${data.version}（エンドポイントセット ${records} 件）`
    + (data.saved ? "" : " ／ 選択はまだ保存されていません（.env の設定から表示しています）");
  applyMode();
  renderGroups();
  setStatus("");
  schedulePreview();
}

function bulk(set, ids, on) {
  for (const id of ids) (on ? set.add(id) : set.delete(id));
  renderGroups();
  schedulePreview();
}

async function init() {
  for (const radio of document.querySelectorAll('input[name="mode"]')) {
    radio.addEventListener("change", () => { model.mode = radio.value; applyMode(); schedulePreview(); });
  }
  for (const id of ["extra-prefixes", "extra-urls"]) $(id).addEventListener("input", schedulePreview);
  $("all-ip-on").addEventListener("click", () => bulk(model.ip, model.sets.filter((s) => s.ips.length).map((s) => s.id), true));
  $("all-ip-off").addEventListener("click", () => bulk(model.ip, model.sets.map((s) => s.id), false));
  $("all-url-on").addEventListener("click", () => bulk(model.url, model.sets.filter((s) => s.urls.length).map((s) => s.id), true));
  $("all-url-off").addEventListener("click", () => bulk(model.url, model.sets.map((s) => s.id), false));
  $("reload-catalog").addEventListener("click", () => loadCatalog(true).catch((e) => setStatus(e.message, "err")));
  $("save").addEventListener("click", async () => {
    setBusy(true);
    try { await save(); setStatus("選択を保存しました。", "ok"); } catch (e) { setStatus(e.message, "err"); } finally { setBusy(false); }
  });
  $("check-names").addEventListener("click", async () => {
    setBusy(true);
    setStatus("vManage で名前を確認しています…");
    try {
      const result = await api("/api/names", {});
      $("log").textContent = result.report.join("\n") + "\n";
      setStatus("名前の重複はありません。", "ok");
    } catch (e) { setStatus(e.message, "err"); } finally { setBusy(false); }
  });
  $("dry-run").addEventListener("click", () => run("dry_run", "試行"));
  $("apply").addEventListener("click", () => confirmRun(
    "vManage の設定を更新し、対象ルータへデプロイします。よろしいですか？", "apply", "適用"));
  $("force").addEventListener("click", () => confirmRun(
    "変更がなくても再デプロイします。よろしいですか？", "force", "強制再デプロイ"));

  try {
    renderTarget(await api("/api/state"));
    await loadCatalog(false);
  } catch (error) {
    setStatus(`読み込みに失敗しました: ${error.message}`, "err");
  }
}

init();
