"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, busy, card, stat, notice, confirm } = App;

  async function render() {
    const data = await api("/api/snapshots");
    const list = data.snapshots;
    const latest = list[0];
    const applied = data.applied || {};
    const rows = list.map((s, i) => {
      const previous = list[i + 1];
      const del = h("button", { class: "btn danger", type: "button" }, "削除");
      del.addEventListener("click", async () => {
        if (!(await confirm("スナップショットを削除", `${fmtTime(s.fetchedAt)} に取得したデータ（${s.id}）を削除します。`, "削除する", true))) return;
        try { await api("/api/snapshots/delete", { id: s.id }); toast("削除しました", "ok"); render(); }
        catch (error) { toast(error.message, "err"); }
      });
      return h("tr", {},
        h("td", {}, h("b", {}, fmtTime(s.fetchedAt)), h("div", { class: "hint mono" }, s.id)),
        h("td", {}, fmtTime(s.lastCheckedAt)),
        h("td", { class: "mono" }, s.version),
        h("td", {}, s.instance + (s.tenant ? ` / ${s.tenant}` : "")),
        h("td", { class: "num" }, String(s.apps)),
        h("td", { class: "num" }, String(s.sets)),
        h("td", { class: "num" }, String(s.ipv4)),
        h("td", { class: "num", title: s.includesIpv6 ? "" : "IPv6 に対応する前に取得したデータです" }, App.ipv6Count(s)),
        h("td", { class: "num" }, String(s.urls)),
        h("td", {}, h("div", { class: "chips" },
          i === 0 ? badge("最新", "info") : null,
          applied.snapshotId === s.id ? badge("適用中", "ok") : null)),
        h("td", {}, h("div", { class: "actions" },
          previous ? h("a", { class: "btn", href: `/diff?from=${previous.id}&to=${s.id}` }, "前回との差分") : null,
          applied.snapshotId && applied.snapshotId !== s.id ? h("a", { class: "btn", href: `/diff?from=applied&to=${s.id}` }, "適用中との差分") : null,
          del)));
    });
    $("list").replaceChildren(list.length
      ? h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", {}, "取得日時"), h("th", {}, "最終確認"), h("th", {}, "バージョン"), h("th", {}, "インスタンス"),
            h("th", { class: "num" }, "アプリ"), h("th", { class: "num" }, "セット"), h("th", { class: "num" }, "IPv4"), h("th", { class: "num" }, "IPv6"),
            h("th", { class: "num" }, "URL"), h("th", {}, "状態"), h("th", {}, ""))),
          h("tbody", {}, ...rows)))
      : h("div", { class: "empty" }, "まだ取得していません。上の「Microsoft から取得」を押してください。"));
    $("stats").replaceChildren(
      stat("保存済み", `${list.length} 件`, `インスタンス: ${data.instance}`),
      stat("最新の取得", latest ? fmtTime(latest.fetchedAt) : "—", latest ? `最終確認 ${fmtTime(latest.lastCheckedAt)}` : "", true),
      stat("最新バージョン", latest ? latest.version : "—", latest ? `IPv4 ${latest.ipv4} 件 ／ IPv6 ${App.ipv6Count(latest)} 件 ／ URL ${latest.urls} 件` : "", true),
      stat("適用中", applied.version || "—", applied.lastDeployed ? `デプロイ ${fmtTime(applied.lastDeployed)}` : "まだデプロイしていません", true));
  }

  async function init() {
    await App.shell("ms365", "MS365 取得・一覧", "Microsoft 365 の IP・URL を取得してこの PC に保存します。インターネット（endpoints.office.com）に出られる PC で実行してください。");
    const button = h("button", { class: "btn primary", type: "button" }, App.icon("ms365"), "Microsoft から取得");
    button.addEventListener("click", () => busy(button, "取得しています…", async () => {
      try {
        const result = await api("/api/snapshots/fetch", {});
        toast(result.created ? `新しいデータを保存しました（${result.snapshot.version}）` : "前回と同じ内容でした（最終確認日時を更新）", "ok");
        await render();
        App.refreshStatus();
      } catch (error) {
        toast(`取得できませんでした: ${error.message}`, "err");
      }
    }));
    $("content").replaceChildren(
      h("div", { class: "stats", id: "stats" }),
      card("取得", { sub: "Microsoft の推奨は、バージョン確認を 1 時間に 1 回までにすることです" },
        h("div", { class: "actions" }, button),
        h("p", { class: "hint" }, "前回と内容が同じときは新しい行を作らず、最終確認日時だけを更新します。"),
        h("p", { class: "hint" }, "コマンドで取得する場合: ", h("code", {}, "python3 -m ms365_dia --fetch-only"), "（定期実行ページで「取得だけ」を登録することもできます）")),
      card("取得したデータの一覧", { sub: "デプロイ時には、ここにあるデータから使うものを選べます" }, h("div", { id: "list" })),
      notice("info", "vManage に接続できる PC とインターネットに出られる PC が別のときは、",
        h("code", {}, "state/snapshots/"), " フォルダをコピーすれば、もう一方の PC でも同じデータを使えます。"));
    try { await render(); } catch (error) { toast(error.message, "err"); }
  }
  init();
})();
