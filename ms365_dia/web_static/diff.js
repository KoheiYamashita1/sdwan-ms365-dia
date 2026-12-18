"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, card, stat, notice } = App;
  const STATUS = { added: ["追加", "ok"], removed: ["削除", "err"], changed: ["変更", "warn"] };
  const FIELD = { category: "区分", required: "必須", tcpPorts: "TCP", udpPorts: "UDP", appName: "アプリ名" };

  function changeList(added, removed, empty) {
    if (!added.length && !removed.length) return h("span", { class: "hint" }, empty || "差分なし");
    const pre = h("pre", { class: "list diff" });
    for (const item of added) pre.append(h("span", { class: "add" }, `+ ${item}\n`));
    for (const item of removed) pre.append(h("span", { class: "del" }, `- ${item}\n`));
    return pre;
  }

  function counter(label, diff) {
    return stat(label, `+${diff.added.length} / −${diff.removed.length}`,
      diff.added.length || diff.removed.length ? "追加 / 削除" : "変化なし");
  }

  function sideLabel(side) {
    if (side.applied) return `適用中（${side.version || "?"}${side.lastDeployed ? "、" + fmtTime(side.lastDeployed) + " デプロイ" : ""}）`;
    return `${fmtTime(side.fetchedAt)} 取得（${side.version}）`;
  }

  function render(data) {
    const sel = data.selection;
    const parts = [
      ...data.warnings.map((text) => notice(data.deployable ? "warn" : "err", text)),
      h("div", { class: "stats" },
        stat("比較元", sideLabel(data.from), data.from.applied ? "前回デプロイした内容" : data.from.id, true),
        stat("比較先", sideLabel(data.to), data.to.id, true),
        counter("IPv4（選択に適用後）", sel.prefixes),
        counter("IPv6（選択に適用後）", sel.ipv6Prefixes),
        counter("URL（選択に適用後）", sel.urls)),
      card(data.deployable ? "今の選択でデプロイした場合の差" : "参考: 今の選択を当てはめた差（このデータではデプロイできません）", {
        sub: `取り込み範囲（${data.selectionMode === "all" ? "すべて" : data.selectionMode === "subset" ? "一部" : ".env の条件"}）を両方のデータに当てはめた結果の差です。` +
          (data.deployable ? "デプロイで変わるのはこの部分です。" : "IPv6 を含まないデータのため、実行しても書き込まれません。") },
        h("div", { class: "split" },
          h("div", {}, h("h3", {}, `IPv4 プレフィックス（+${sel.prefixes.added.length} −${sel.prefixes.removed.length}）`),
            changeList(sel.prefixes.added, sel.prefixes.removed),
            h("h3", {}, `IPv6 プレフィックス（+${sel.ipv6Prefixes.added.length} −${sel.ipv6Prefixes.removed.length}）`),
            changeList(sel.ipv6Prefixes.added, sel.ipv6Prefixes.removed, "差分なし（IPv6 を取り込まない設定では常に空）")),
          h("div", {}, h("h3", {}, `URL（+${sel.urls.added.length} −${sel.urls.removed.length}）`),
            changeList(sel.urls.added, sel.urls.removed)))),
    ];
    if (data.sets) {
      const byApp = new Map();
      for (const entry of data.sets.sets) {
        if (!byApp.has(entry.appName)) byApp.set(entry.appName, []);
        byApp.get(entry.appName).push(entry);
      }
      const added = data.sets.sets.filter((e) => e.status === "added");
      parts.push(
        added.length ? notice("warn", `新しいエンドポイントセットが ${added.length} 件あります（ID ${added.map((e) => e.id).join(", ")}）。「一部だけ取り込む」で選んでいる場合、新しいセットは自動では入りません。設定適用ページで確認してください。`) : null,
        card("Microsoft 公開データ全体の差", { sub: "選択に関係なく、2 つのデータそのものの違いです（アプリ名・エンドポイントセット単位）" },
          Boolean(data.from.includesIpv6) === Boolean(data.to.includesIpv6) ? null
            : notice("warn", "片方のデータは IPv6 に対応する前に取得したもので、IPv6 プレフィックスが入っていません。IPv6 の差分は、取得方法の違いによるものを含みます。"),
          h("div", { class: "stats" }, counter("IPv4（公開全体）", data.sets.ipv4), counter("IPv6（公開全体）", data.sets.ipv6),
            counter("URL（公開全体）", data.sets.urls),
            stat("変わったセット", `${data.sets.sets.length} 件`, "追加・削除・変更")),
          byApp.size ? h("div", {}, ...[...byApp.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([app, entries]) =>
            h("div", { class: "group" },
              h("div", { class: "group-head" }, h("h3", {}, app), h("span", { class: "counts" }, `${entries.length} セット`)),
              h("div", { class: "table-wrap" }, h("table", {},
                h("thead", {}, h("tr", {}, h("th", {}, "セット"), h("th", {}, "状態"), h("th", {}, "IP"), h("th", {}, "URL"), h("th", {}, "属性の変更"))),
                h("tbody", {}, ...entries.map((e) => h("tr", {},
                  h("td", {}, h("span", { class: `badge ${e.category}` }, e.category), h("div", { class: "hint" }, `ID ${e.id}`)),
                  h("td", {}, badge(...STATUS[e.status])),
                  h("td", {}, changeList([...e.ips.added, ...e.ipv6.added], [...e.ips.removed, ...e.ipv6.removed], "—")),
                  h("td", {}, changeList(e.urls.added, e.urls.removed, "—")),
                  h("td", {}, Object.keys(e.fields).length
                    ? h("div", {}, ...Object.entries(e.fields).map(([k, v]) => h("div", { class: "hint" }, `${FIELD[k] || k}: ${v.from} → ${v.to}`)))
                    : h("span", { class: "hint" }, "—")))))))))) : h("div", { class: "empty" }, "公開データに違いはありません。")));
    }
    $("result").replaceChildren(...parts.filter(Boolean));
  }

  async function init() {
    await App.shell("diff", "差分", "取得したデータ同士、または適用中の内容と比べて、何が増えて何が減ったかを確認します。");
    const params = new URLSearchParams(location.search);
    const data = await api("/api/snapshots").catch((error) => { toast(error.message, "err"); return null; });
    if (!data) return;
    if (!data.snapshots.length) {
      $("content").replaceChildren(notice("info", "まだデータがありません。", h("a", { href: "/ms365" }, "MS365 取得・一覧"), " で取得してください。"));
      return;
    }
    const option = (s) => h("option", { value: s.id }, `${App.fmtTime(s.fetchedAt)} ｜ ${s.version} ｜ IPv4 ${s.ipv4} / IPv6 ${App.ipv6Count(s)} / URL ${s.urls}`);
    const from = h("select", {}, h("option", { value: "applied" }, "適用中（前回デプロイした内容）"), ...data.snapshots.map(option));
    const to = h("select", {}, ...data.snapshots.map(option));
    const ids = new Set(data.snapshots.map((s) => s.id));
    const pick = (value, allowed, fallback) => (value === "latest" ? data.snapshots[0].id : (allowed(value) ? value : fallback));
    to.value = pick(params.get("to"), (v) => ids.has(v), data.snapshots[0].id);
    from.value = pick(params.get("from"), (v) => v === "applied" || ids.has(v),
      data.applied && data.applied.version ? "applied" : (data.snapshots[1] || data.snapshots[0]).id);
    const run = async () => {
      history.replaceState(null, "", `/diff?from=${from.value}&to=${to.value}`);
      $("result").replaceChildren(h("div", { class: "empty" }, h("span", { class: "spinner" }), " 比較しています…"));
      try { render(await api(`/api/diff?from=${encodeURIComponent(from.value)}&to=${encodeURIComponent(to.value)}`)); }
      catch (error) { $("result").replaceChildren(notice("err", error.message)); }
    };
    from.addEventListener("change", run);
    to.addEventListener("change", run);
    $("content").replaceChildren(
      card("比較するデータ", {},
        h("div", { class: "form-grid" }, h("label", { class: "field" }, "比較元（古い側）", from), h("label", { class: "field" }, "比較先（新しい側）", to))),
      h("div", { class: "content", id: "result" }));
    run();
  }
  init();
})();
