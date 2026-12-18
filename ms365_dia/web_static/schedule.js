"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, busy, card, stat, notice, confirm, historyTable } = App;
  const ACTION_TEXT = {
    "sync-live": ["MS365 を取得して適用", "Microsoft から取得し、変化があればデプロイします。インターネットと vManage の両方に届く PC 向けです"],
    "sync-latest": ["保存済みの最新データで適用", "取得はしません。別の PC で取得したデータ（state/snapshots/）を使ってデプロイします"],
    "fetch-only": ["MS365 の取得だけ", "vManage には接続しません。インターネットに出られる PC でデータを貯めておく用途です"],
  };

  function nextRun(intervalHours, minute) {
    const now = new Date();
    for (let add = 0; add <= 25 * 60; add += 1) {
      const t = new Date(now.getTime() + add * 60000);
      if (t.getMinutes() === minute && t.getHours() % intervalHours === 0 && t > now) {
        t.setSeconds(0, 0);
        return t.toISOString();
      }
    }
    return null;
  }

  function statusCard(data) {
    const s = data.status || {};
    const installed = Boolean(s.installed);
    const exitCode = s.lastExitCode;
    const exitOk = exitCode === undefined || exitCode === null || /^0\b|never exited/.test(String(exitCode));
    return card("登録の状態", { sub: data.supported ? `スケジューラ: ${data.platform === "darwin" ? "launchd（ユーザーエージェント）" : data.platform}` : "" },
      h("div", { class: "stats" },
        stat("状態", installed ? (s.loaded ? badge("有効", "ok") : badge("登録済み・未ロード", "warn")) : badge("未登録", ""), installed ? `動作: ${(ACTION_TEXT[s.action] || [s.action || "—"])[0]}` : "定期実行はされていません", true),
        stat("間隔", installed ? `${s.intervalHours} 時間ごと` : "—", installed ? `毎時 ${String(s.minute).padStart(2, "0")} 分` : "", true),
        stat("次回の予定", installed ? fmtTime(nextRun(s.intervalHours, s.minute)) : "—", "PC がスリープ中だった場合は復帰後に実行", true),
        stat("前回の終了コード", installed && exitCode !== undefined ? (/never/.test(String(exitCode)) ? "未実行" : String(exitCode)) : "—",
          installed && s.runs !== undefined ? `これまで ${s.runs} 回起動` : "", true)),
      installed && !exitOk ? notice("err", "前回の定期実行は失敗しています。下のログを確認してください。") : null);
  }

  function formCard(data, reload) {
    const s = data.status || {};
    const interval = h("select", {}, ...data.intervals.map((n) =>
      h("option", { value: String(n), selected: (s.intervalHours || 6) === n }, `${n} 時間ごと`)));
    const minute = h("input", { type: "number", min: "0", max: "59", value: String(s.minute ?? 7) });
    let action = s.action || "sync-live";
    const options = h("div", { class: "options" }, ...data.actions.map((key) => {
      const [title, meta] = ACTION_TEXT[key] || [key, ""];
      const el = h("label", { class: "option" + (key === action ? " selected" : ""), "data-key": key },
        h("input", { type: "radio", name: "action" }), h("span", { class: "title" }, title), h("span", { class: "meta" }, meta));
      el.addEventListener("click", (event) => {
        event.preventDefault();
        action = key;
        [...options.children].forEach((c) => c.classList.toggle("selected", c.dataset.key === key));
      });
      return el;
    }));
    const save = h("button", { class: "btn primary", type: "button", disabled: !data.supported }, App.icon("schedule"), s.installed ? "登録を更新" : "登録する");
    save.addEventListener("click", () => busy(save, "登録しています…", async () => {
      const m = Number(minute.value);
      if (!Number.isInteger(m) || m < 0 || m > 59) return toast("分は 0〜59 で入力してください", "err");
      try {
        await api("/api/schedule", { intervalHours: Number(interval.value), minute: m, action });
        toast("定期実行を登録しました", "ok");
        App.refreshStatus();
        reload();
      } catch (error) { toast(error.message, "err"); }
    }));
    const remove = h("button", { class: "btn danger", type: "button", disabled: !s.installed });
    remove.append("登録を解除");
    remove.addEventListener("click", async () => {
      if (!await confirm("定期実行の解除", "登録を解除します。以後、自動では更新されません。", "解除する", true)) return;
      busy(remove, "解除しています…", async () => {
        try { await api("/api/schedule/remove", {}); toast("解除しました", "ok"); App.refreshStatus(); reload(); } catch (error) { toast(error.message, "err"); }
      });
    });
    return card("定期実行の設定", { sub: "Microsoft の推奨により、確認は 1 時間に 1 回までにしています。変化がなければ vManage は変更しません" },
      data.supported ? null : notice("warn", `この OS（${data.platform}）では自動登録に対応していません。下の cron の行を crontab に追加してください。`),
      h("h3", {}, "実行する内容"), options,
      h("div", { class: "form-grid" },
        h("label", { class: "field" }, "間隔", interval),
        h("label", { class: "field" }, "実行する分（0〜59）", minute)),
      notice("info", "定期実行は、設定適用ページで保存した内容（.env の適用先と、取り込み範囲の選択）をそのまま使います。設定を変えたあと登録し直す必要はありません。"),
      h("div", { class: "actions" }, save, remove));
  }

  function detailCard(data) {
    return card("実行コマンドとログ", { sub: "登録されるコマンドです。手で実行して確認することもできます" },
      h("dl", { class: "kv" },
        h("dt", {}, "コマンド"), h("dd", { class: "mono" }, (data.status && data.status.command ? data.status.command : data.command).join(" ")),
        h("dt", {}, "作業ディレクトリ"), h("dd", { class: "mono" }, data.workingDirectory),
        h("dt", {}, "ログファイル"), h("dd", { class: "mono" }, data.logFile),
        h("dt", {}, "cron の場合"), h("dd", { class: "mono" }, data.cron)),
      h("details", { open: data.logTail ? true : false }, h("summary", {}, "ログの末尾（60 行）"),
        h("pre", { class: "console" }, data.logTail || "（まだログはありません）")));
  }

  async function load() {
    try {
      const data = await api("/api/schedule");
      $("content").replaceChildren(
        statusCard(data),
        formCard(data, load),
        card("定期実行の記録", { sub: "定期実行で起動したものだけ（最新 15 件）", right: h("button", { class: "btn", type: "button", onclick: load }, "更新") },
          historyTable(data.runs)),
        detailCard(data));
    } catch (error) {
      $("content").replaceChildren(notice("err", error.message));
    }
  }

  async function init() {
    await App.shell("schedule", "定期実行", "MS365 の変化を定期的に確認し、変わったときだけデプロイします。");
    load();
  }
  init();
})();
