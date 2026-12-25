"use strict";

const App = (() => {
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const $ = (id) => document.getElementById(id);

  const ICONS = {
    setup: "M21 21l-4.35-4.35M11 18a7 7 0 1 1 0-14 7 7 0 0 1 0 14z",
    ms365: "M4 7l8-4 8 4-8 4-8-4zm0 5l8 4 8-4M4 17l8 4 8-4",
    diff: "M8 3v12M4 7l4-4 4 4M16 21V9m-4 8l4 4 4-4",
    apply: "M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0M14 4v4M8 10v4M16 16v4",
    run: "M7 4l13 8-13 8V4z",
    schedule: "M12 7v5l3 2M12 21a9 9 0 1 1 0-18 9 9 0 0 1 0 18z",
  };
  const PAGES = [
    ["setup", "/setup", "情報収集（vManage）"],
    ["ms365", "/ms365", "MS365 取得・一覧"],
    ["diff", "/diff", "差分"],
    ["apply", "/apply", "設定適用"],
    ["run", "/run", "今すぐ実行"],
    ["schedule", "/schedule", "定期実行"],
  ];
  const KIND = { dry_run: "試行", apply: "適用", force: "強制再デプロイ", fetch: "MS365 取得", discover: "情報収集" };
  const TRIGGER = { web: "画面", cli: "CLI", schedule: "定期実行" };

  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "checked" || key === "disabled" || key === "selected" || key === "hidden") el[key] = Boolean(value);
      else if (key === "value") el.value = value;
      else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? "" : value);
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : String(child));
    }
    return el;
  }

  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.8");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", ICONS[name] || ICONS.run);
    svg.append(path);
    return svg;
  }

  async function api(path, body) {
    const options = body === undefined
      ? {}
      : { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": token }, body: JSON.stringify(body) };
    const response = await fetch(path, options);
    let data = {};
    try { data = await response.json(); } catch (_) { /* empty body */ }
    if (!response.ok) {
      const error = new Error(data.error || response.statusText);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function toast(message, kind) {
    const el = h("div", { class: "toast " + (kind || "") }, message);
    $("toasts").append(el);
    setTimeout(() => el.remove(), kind === "err" ? 8000 : 4000);
  }

  function dialog(title, body, buttons) {
    return new Promise((resolve) => {
      const dlg = h("dialog", {});
      const close = (value) => { dlg.close(); dlg.remove(); resolve(value); };
      dlg.append(
        h("div", { class: "dlg-head" }, title),
        h("div", { class: "dlg-body" }, body),
        h("div", { class: "dlg-foot" }, ...buttons.map(([label, value, cls]) =>
          h("button", { class: "btn " + (cls || ""), type: "button", onclick: () => close(value) }, label))));
      dlg.addEventListener("cancel", () => close(false));
      document.body.append(dlg);
      dlg.showModal();
    });
  }

  const confirm = (title, message, okLabel, danger) =>
    dialog(title, h("p", {}, message), [["キャンセル", false], [okLabel || "実行する", true, danger ? "danger" : "primary"]]);

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("ja-JP", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  }

  // Snapshots saved before IPv6 support were fetched without IPv6 prefixes.
  function ipv6Count(meta) { return meta.includesIpv6 ? String(meta.ipv6) : "—"; }

  function badge(text, kind) { return h("span", { class: "badge " + (kind || "") }, text); }

  function resultBadge(run) {
    if (run.ok === true) return badge(run.deployed ? "成功・デプロイ" : "成功", "ok");
    if (run.ok === false) return badge("失敗", "err");
    return badge("実行中", "info");
  }

  async function busy(button, label, fn) {
    const original = [...button.childNodes];
    button.disabled = true;
    button.replaceChildren(h("span", { class: "spinner" }), " ", label);
    try { return await fn(); } finally { button.disabled = false; button.replaceChildren(...original); }
  }

  function card(title, options, ...body) {
    const { sub, right, step, stepState, id } = options || {};
    return h("section", { class: "card", id },
      h("div", { class: "card-head" },
        step ? h("span", { class: "step-num " + (stepState || "") }, step) : null,
        h("div", {}, h("h2", {}, title), sub ? h("div", { class: "sub" }, sub) : null),
        right ? h("div", { class: "right" }, right) : null),
      h("div", { class: "card-body" }, ...body));
  }

  function stat(label, value, foot, small) {
    return h("div", { class: "stat" }, h("div", { class: "label" }, label),
      h("div", { class: "value" + (small ? " small" : "") }, value), foot ? h("div", { class: "foot" }, foot) : null);
  }

  function notice(kind, ...content) { return h("div", { class: "notice " + kind }, h("div", {}, ...content)); }

  function sourceLabel(source, snapshots) {
    if (!source || source === "live") return "Microsoft から取得（その場で）";
    if (source === "latest") return "最新の保存済みデータ";
    const meta = (snapshots || []).find((s) => s.id === source);
    return meta ? `${fmtTime(meta.fetchedAt)} 取得（${meta.version}）` : source;
  }

  // ---- shell ------------------------------------------------------------------------
  async function shell(page, title, subtitle) {
    const nav = h("nav", { class: "nav" }, ...PAGES.map(([key, href, label], i) =>
      h("a", { href, class: key === page ? "active" : "" }, icon(key), label, h("span", { class: "num" }, String(i + 1)))));
    const status = h("div", { class: "side-status" });
    $("sidebar").replaceChildren(
      h("div", { class: "brand" },
        h("div", { class: "logo" }, h("span", { class: "mark" }, "365"), "MS365 DIA"),
        h("div", { class: "tag" }, "Catalyst SD-WAN Policy Group")),
      nav, status);
    $("page-title").textContent = title;
    $("page-sub").textContent = subtitle;
    document.title = `${title} | MS365 DIA`;
    return refreshStatus(status);
  }

  async function refreshStatus(el) {
    const target = el || document.querySelector(".side-status");
    try {
      const s = await api("/api/status");
      const row = (cls, label, value) => h("div", { class: "row" }, h("span", { class: "dot " + cls }), label, h("b", {}, value));
      const snap = s.latestSnapshot;
      const sched = s.schedule;
      target.replaceChildren(
        row(s.connection.configured ? "ok" : "err", "vManage", s.connection.configured ? s.connection.label : "未設定"),
        row(snap ? "ok" : "warn", "MS365", snap ? fmtTime(snap.fetchedAt) : "未取得"),
        row(s.ready && !s.targetProblem ? "ok" : "warn", "設定", !s.ready ? "未完了" : s.targetProblem ? "適用先を選び直し" : "完了"),
        row(s.job.running ? "run" : (s.lastRun ? (s.lastRun.ok ? "ok" : "err") : ""), "前回",
          s.job.running ? "実行中" : (s.lastRun ? `${KIND[s.lastRun.kind] || s.lastRun.kind} ${fmtTime(s.lastRun.finishedAt)}` : "なし")),
        row(sched && sched.loaded ? "ok" : "", "定期", sched && sched.installed ? `${sched.intervalHours} 時間ごと` : "未登録"));
      return s;
    } catch (error) {
      target.replaceChildren(h("div", { class: "row" }, h("span", { class: "dot err" }), "状態を取得できません"));
      return null;
    }
  }

  // ---- job console --------------------------------------------------------------------
  function classify(line) {
    if (line.includes(" ERROR ")) return "ERROR";
    if (line.includes(" WARNING ")) return "WARNING";
    if (line.includes(" plan: ")) return "plan";
    if (line.includes("succeeded") || line.includes(" done: ") || line.includes("no change")) return "done";
    return "";
  }

  function console_(pre, statusEl) {
    const write = (lines) => {
      for (const line of lines) pre.append(h("span", { class: classify(line) }, line + "\n"));
      pre.scrollTop = pre.scrollHeight;
    };
    const setStatus = (text, kind, spinning) => {
      statusEl.className = "status-line " + (kind || "");
      statusEl.replaceChildren(spinning ? h("span", { class: "spinner" }) : "", text);
    };
    async function follow(label) {
      let since = 0;
      pre.replaceChildren();
      setStatus(`${label}を実行中…`, "", true);
      for (;;) {
        const job = await api(`/api/job?since=${since}`);
        write(job.lines);
        since = job.next;
        if (!job.running) {
          if (job.ok) setStatus(`${label}が完了しました${job.deployed ? "（デプロイ済み）" : ""}。`, "ok");
          else setStatus(`${label}に失敗しました: ${job.error}`, "err");
          refreshStatus();
          return job;
        }
        await new Promise((resolve) => setTimeout(resolve, 1000));
      }
    }
    return { write, setStatus, follow, clear: () => pre.replaceChildren() };
  }

  async function showLog(runId) {
    try {
      const data = await api(`/api/history/log?id=${encodeURIComponent(runId)}`);
      const pre = h("pre", { class: "console" });
      for (const line of data.text.split("\n")) pre.append(h("span", { class: classify(line) }, line + "\n"));
      await dialog(`実行ログ ${runId}`, pre, [["閉じる", true]]);
    } catch (error) {
      toast(error.message, "err");
    }
  }

  function historyTable(runs, options) {
    const { compact } = options || {};
    if (!runs.length) return h("div", { class: "empty" }, "実行の記録はまだありません。");
    return h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "開始"), h("th", {}, "起動元"), h("th", {}, "内容"), h("th", {}, "MS365 データ"),
        h("th", {}, "結果"), compact ? null : h("th", {}, "変更"), h("th", {}, ""))),
      h("tbody", {}, ...runs.map((run) => h("tr", {},
        h("td", {}, fmtTime(run.startedAt)),
        h("td", {}, TRIGGER[run.trigger] || run.trigger),
        h("td", {}, KIND[run.kind] || run.kind),
        h("td", { class: "mono" }, run.snapshotId ? `${run.snapshotId}` : (run.source || "—")),
        h("td", {}, resultBadge(run)),
        compact ? null : h("td", {}, run.error ? h("span", { class: "hint" }, run.error)
          : (run.changes && run.changes.length ? run.changes.join(" / ") : h("span", { class: "hint" }, "変更なし"))),
        h("td", {}, h("button", { class: "btn", type: "button", onclick: () => showLog(run.id) }, "ログ")))))));
  }

  return { $, h, icon, api, toast, dialog, confirm, fmtTime, ipv6Count, badge, resultBadge, busy, card, stat, notice,
           shell, refreshStatus, console: console_, showLog, historyTable, sourceLabel, KIND, TRIGGER };
})();
