"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, card, notice, confirm, historyTable } = App;
  let source = "latest";
  let running = false;

  function summaryCard(status, snapshots) {
    const t = status.target;
    const where = t.mode === "existing" ? `既存の ${t.policyName} に追加` : `専用の ${t.policyName}（VPN ${t.serviceVpns.join(", ") || "—"}）`;
    return card("実行する内容", { right: h("a", { class: "btn", href: "/apply" }, "設定を変える") },
      status.ready ? null : notice("err", `設定が完了していません: ${status.missing}`),
      status.targetProblem ? notice("warn", `保存済みの適用先が今の接続先と合いません: ${status.targetProblem}。設定適用ページで選び直してください。`) : null,
      h("dl", { class: "kv" },
        h("dt", {}, "Policy Group"), h("dd", {}, t.policyGroup || "—"),
        h("dt", {}, "デバイス"), h("dd", {}, t.devices.join(", ") || "—"),
        h("dt", {}, "ルールの追加先"), h("dd", {}, where),
        h("dt", {}, "取り込み範囲"), h("dd", {}, status.selectionSaved ? "保存済みの選択" : ".env の条件（IP のみ）"),
        h("dt", {}, "vManage"), h("dd", {}, status.connection.mode === "cloud" ? `${status.connection.label || "未設定"}（クラウド版）` : status.connection.url || "未設定"),
        h("dt", {}, "保存済み MS365 データ"), h("dd", {}, snapshots.length ? `${snapshots.length} 件（最新 ${fmtTime(snapshots[0].fetchedAt)}）` : "なし")));
  }

  function sourceCard(snapshots, applied) {
    const pick = h("select", {}, ...snapshots.map((s) =>
      h("option", { value: s.id }, `${fmtTime(s.fetchedAt)} ｜ ${s.version} ｜ IPv4 ${s.ipv4} / IPv6 ${App.ipv6Count(s)} / URL ${s.urls}${s.id === applied.snapshotId ? " ｜ 適用中" : ""}`)));
    const diffLink = h("a", { class: "btn", href: "#" }, "適用中との差分を見る");
    const options = [
      ["latest", "最新の保存済みデータ", snapshots.length ? `${fmtTime(snapshots[0].fetchedAt)} 取得 ／ ${snapshots[0].version}` : "保存済みのデータがありません", !snapshots.length],
      ["pick", "過去に取得したデータを選ぶ", "古いデータに戻すときなど", !snapshots.length],
      ["live", "Microsoft から今取得して使う", "この PC がインターネットに出られる場合のみ。取得したデータは保存されます", false],
    ];
    const cards = h("div", { class: "options" });
    const update = () => {
      const chosen = source === "live" ? "live" : (source === "latest" ? "latest" : "pick");
      [...cards.children].forEach((el) => el.classList.toggle("selected", el.dataset.key === chosen));
      pick.disabled = chosen !== "pick";
      const target = source === "latest" ? (snapshots[0] || {}).id : source;
      diffLink.hidden = source === "live" || !target || !applied.snapshotId;
      if (!diffLink.hidden) diffLink.href = `/diff?from=applied&to=${target}`;
    };
    for (const [key, title, meta, disabled] of options) {
      const el = h("label", { class: "option" + (disabled ? " disabled" : ""), "data-key": key },
        h("input", { type: "radio", name: "source", disabled }), h("span", { class: "title" }, title), h("span", { class: "meta" }, meta));
      if (!disabled) el.addEventListener("click", (event) => {
        if (event.target === pick) return;
        event.preventDefault();
        source = key === "pick" ? pick.value : key;
        update();
      });
      cards.append(el);
    }
    pick.addEventListener("change", () => { source = pick.value; update(); });
    if (!snapshots.length) source = "live";
    update();
    return card("使う MS365 データ", { sub: "MS365 の取得と vManage への接続は、別の時間・別の PC で行えます" },
      cards, h("div", { class: "form-grid" }, h("label", { class: "field" }, "過去のデータ", pick)),
      h("div", { class: "actions" }, diffLink));
  }

  async function renderHistory() {
    try {
      const data = await api("/api/history");
      $("history").replaceChildren(historyTable(data.runs));
    } catch (error) { toast(error.message, "err"); }
  }

  async function init() {
    const status = await App.shell("run", "今すぐ実行", "保存した設定で、試行・デプロイを今すぐ行います。実行の記録は下に残ります。");
    if (!status) return;
    const snapData = await api("/api/snapshots").catch(() => ({ snapshots: [], applied: {} }));
    const output = h("pre", { class: "console" });
    const line = h("div", { class: "status-line" });
    const con = App.console(output, line);
    const buttons = [];
    const start = async (kind, label) => {
      if (running) return;
      if (kind !== "dry_run") {
        const ok = await confirm(label, `${status.target.devices.join(", ")} を含む Policy Group「${status.target.policyGroup}」に、${App.sourceLabel(source, snapData.snapshots)} を使ってデプロイします。` +
          (kind === "force" ? "変化がなくても再デプロイします。" : "変化がなければ何もしません。"), label, kind === "force");
        if (!ok) return;
      }
      running = true;
      buttons.forEach((b) => { b.disabled = true; });
      try {
        await api("/api/run", { kind, source });
        await con.follow(label);
      } catch (error) {
        con.setStatus(error.message, "err");
      } finally {
        running = false;
        buttons.forEach((b) => { b.disabled = !status.ready; });
        renderHistory();
      }
    };
    const mk = (kind, label, cls, text) => {
      const b = h("button", { class: `btn big ${cls}`, type: "button", disabled: !status.ready, onclick: () => start(kind, label) }, App.icon("run"), label);
      buttons.push(b);
      return h("div", { class: "stat" }, b, h("div", { class: "foot" }, text));
    };
    $("content").replaceChildren(
      h("div", { class: "split" }, summaryCard(status, snapData.snapshots), sourceCard(snapData.snapshots, snapData.applied || {})),
      card("実行", { sub: "デプロイ前に、対象デバイスと vSmart の preview を必ず行います" },
        h("div", { class: "stats" },
          mk("dry_run", "試行", "", "何も書き込まず、変わる内容だけをログに出します"),
          mk("apply", "今すぐ適用", "primary", "変化があれば vManage を更新してデプロイします"),
          mk("force", "強制再デプロイ", "danger", "変化がなくてもデプロイします")),
        line, output),
      card("実行の記録", { sub: "画面・CLI・定期実行のすべての実行（MS365 取得・情報収集を含む）", right: h("button", { class: "btn", type: "button", onclick: renderHistory }, "更新") },
        h("div", { id: "history" })));
    renderHistory();
    if (status.job.running) {
      running = true;
      con.follow(App.KIND[status.job.kind] || "実行").finally(() => { running = false; renderHistory(); });
    }
  }
  init();
})();
