"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, busy, card, stat, notice } = App;

  function directionBadge(policy) {
    if (policy.canAddRules) return badge(`${policy.direction} ・ルール追加可`, "ok");
    return badge(`${policy.direction} ・追加不可`, "");
  }

  function connectionCard(status) {
    const c = status.connection;
    const url = h("input", { type: "url", placeholder: "https://vmanage.example.com", value: c.url });
    const user = h("input", { type: "text", autocomplete: "username", value: c.username });
    const pass = h("input", { type: "password", autocomplete: "current-password",
      placeholder: c.passwordSet ? "保存済み（変更するときだけ入力）" : "" });
    const verify = h("input", { type: "checkbox", checked: c.verifySsl });
    const apiToken = h("input", { type: "password", autocomplete: "off" });
    const tokenInfo = h("p", { class: "hint" });
    const result = h("div", {});
    const button = h("button", { class: "btn primary", type: "button" }, "接続テストして保存");

    function showToken(connection) {
      const saved = connection.apiToken;
      apiToken.placeholder = saved ? "保存済み（変更するときだけ入力）" : "eyJ…";
      tokenInfo.textContent = saved
        ? `保存済みのトークン: 組織 ${saved.org}${saved.user ? ` ／ ${saved.user}` : ""}${saved.expires ? ` ／ 期限 ${fmtTime(saved.expires)}` : ""}`
        : connection.apiTokenError ? `保存済みのトークンを使えません: ${connection.apiTokenError}`
          : "SD-WAN Manager 右上のユーザー → My Profile → API token → Generate で発行します。組織名はトークンから読み取ります。";
    }
    showToken(c);

    const dedicatedForm = h("div", {},
      h("div", { class: "form-grid" },
        h("label", { class: "field" }, "SD-WAN Manager の URL", url),
        h("label", { class: "field" }, "ユーザー名", user),
        h("label", { class: "field" }, "パスワード", pass)),
      h("div", { class: "actions form-foot" },
        h("label", { class: "check" }, verify, "証明書を検証する"),
        h("span", { class: "hint" }, "（オフ: 自己署名証明書のエラーを無視します）")));
    const cloudForm = h("div", {},
      h("label", { class: "field" }, "API トークン（表示された JSON をそのまま貼り付けても構いません）", apiToken),
      tokenInfo);

    let mode = c.mode;
    const tabs = [["dedicated", "専用コントローラ"], ["cloud", "クラウド版（共有）"]].map(([key, label]) =>
      h("button", { type: "button", "data-mode": key, onclick: () => selectMode(key) }, label));
    function selectMode(next) {
      mode = next;
      for (const tab of tabs) {
        tab.classList.toggle("active", tab.dataset.mode === mode);
        tab.setAttribute("aria-pressed", String(tab.dataset.mode === mode));
      }
      dedicatedForm.hidden = mode !== "dedicated";
      cloudForm.hidden = mode !== "cloud";
      result.replaceChildren();
    }
    selectMode(mode);

    button.addEventListener("click", () => busy(button, "接続しています…", async () => {
      try {
        const data = await api("/api/connection", mode === "cloud"
          ? { mode, apiToken: apiToken.value }
          : { mode, url: url.value, username: user.value, password: pass.value, verifySsl: verify.checked });
        pass.value = "";
        apiToken.value = "";
        if (data.connection.passwordSet) pass.placeholder = "保存済み（変更するときだけ入力）";
        showToken(data.connection);
        result.replaceChildren(
          notice("ok", `接続できました（SD-WAN Manager ${data.managerVersion}）。.env に保存しました。`),
          data.managerChanged ? notice("warn", "接続先が変わりました。下の「vManage から収集する」で集め直し、設定適用ページで適用先を選び直してください。") : "");
        toast("接続情報を保存しました", "ok");
        App.refreshStatus();
      } catch (error) {
        result.replaceChildren(notice("err", error.message));
      }
    }));
    return card("接続情報", { step: "1", stepState: c.configured ? "done" : "", sub: `保存先: ${status.envFile}（権限 600、Git 管理外）` },
      h("div", { class: "segmented login-mode", role: "group", "aria-label": "コントローラの種類" }, ...tabs),
      dedicatedForm, cloudForm,
      h("div", { class: "actions form-foot" }, button),
      status.overrides.length ? notice("warn", `環境変数 ${status.overrides.join(", ")} が設定されているため、.env より環境変数が優先されます。`) : null,
      result);
  }

  function renderDiscovery(root, data) {
    const policies = data.policyGroups.flatMap((g) => g.trafficPolicies);
    root.replaceChildren(
      h("div", { class: "stats" },
        stat("SD-WAN Manager", data.managerVersion || "—", `収集: ${fmtTime(data.collectedAt)}`, true),
        stat("Policy Group", String(data.policyGroups.length)),
        stat("WAN Edge", String(data.edges.length), `到達可能 ${data.edges.filter((e) => e.reachability === "reachable").length} 台`),
        stat("Traffic Policy", String(policies.length), `ルール追加可 ${policies.filter((p) => p.canAddRules).length} 件`)),
      card("Policy Group と Traffic Policy", { sub: "MS365 のルールを入れられるのは、方向が service または all の Traffic Policy です" },
        ...data.policyGroups.map((g) => h("div", { class: "group" },
          h("div", { class: "group-head" },
            h("h3", {}, g.name),
            h("span", { class: "counts" }, `App Priority: ${g.appPriorityProfile || "なし"} ／ デバイス ${g.devices.length} 台`),
            g.hasPolicyObjectProfile ? null : badge("policy-object なし", "warn")),
          h("div", { class: "card-body" },
            g.description ? h("p", { class: "hint" }, g.description) : null,
            h("div", { class: "chips" }, g.devices.length
              ? g.devices.map((d) => h("span", { class: "chip" }, `${d.hostName}（site ${d.siteId}）`, " ", d.upToDate ? badge("最新", "ok") : badge("未反映", "warn")))
              : h("span", { class: "hint" }, "関連付けられたデバイスはありません"))),
          g.trafficPolicies.length ? h("div", { class: "table-wrap" }, h("table", {},
            h("thead", {}, h("tr", {}, h("th", {}, "名前"), h("th", {}, "方向"), h("th", {}, "VPN"), h("th", { class: "num" }, "ルール数"), h("th", {}, "状態"))),
            h("tbody", {}, ...g.trafficPolicies.map((p) => h("tr", {},
              h("td", {}, h("b", {}, p.name)),
              h("td", {}, directionBadge(p)),
              h("td", {}, p.vpns.join(", ")),
              h("td", { class: "num" }, String(p.sequenceCount)),
              h("td", {}, h("div", { class: "chips" },
                p.managed ? badge("このツールが作成", "info") : null,
                p.hasOwnRules ? badge("MS365 ルールあり", "info") : null))))))) : h("div", { class: "empty" }, "Traffic Policy はありません")))),
      card("WAN Edge", { sub: "適用先として選べるのは、Policy Group に関連付けられたデバイスです" },
        h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", {}, "ホスト名"), h("th", {}, "System IP"), h("th", {}, "Site"), h("th", {}, "モデル"),
            h("th", {}, "バージョン"), h("th", {}, "到達性"), h("th", {}, "Policy Group"), h("th", {}, "Config Group"))),
          h("tbody", {}, ...data.edges.map((e) => h("tr", {},
            h("td", {}, h("b", {}, e.hostName)), h("td", { class: "mono" }, e.systemIp), h("td", {}, e.siteId),
            h("td", {}, e.model), h("td", {}, e.version),
            h("td", {}, e.reachability === "reachable" ? badge("reachable", "ok") : badge(e.reachability || "?", "err")),
            h("td", {}, e.policyGroup || h("span", { class: "hint" }, "なし")),
            h("td", {}, (e.configGroups || []).join(", ")))))))),
      card("サービス VPN（Configuration Group）", { sub: "専用ポリシーを新規作成するときの VPN 候補です" },
        h("div", { class: "table-wrap" }, h("table", {},
          h("thead", {}, h("tr", {}, h("th", {}, "Configuration Group"), h("th", {}, "サービス VPN"), h("th", { class: "num" }, "デバイス"))),
          h("tbody", {}, ...data.configGroups.map((g) => h("tr", {},
            h("td", {}, g.name), h("td", {}, h("div", { class: "chips" }, g.serviceVpns.map((v) => h("span", { class: "chip" }, v)))),
            h("td", { class: "num" }, String(g.deviceIds.length)))))))));
  }

  async function init() {
    const status = await App.shell("setup", "情報収集（vManage）", "SD-WAN Manager への接続情報を登録し、Policy Group・デバイス・ポリシーを集めます。vManage に接続できる PC で実行してください。");
    if (!status) return;
    const results = h("div", { class: "content" });
    const button = h("button", { class: "btn primary", type: "button" }, App.icon("setup"), "vManage から収集する");
    const info = h("span", { class: "hint" }, status.discovery ? `前回の収集: ${fmtTime(status.discovery.collectedAt)}` : "まだ収集していません");
    button.addEventListener("click", () => busy(button, "収集しています…", async () => {
      try {
        const data = await api("/api/discover", {});
        renderDiscovery(results, data);
        info.textContent = `前回の収集: ${fmtTime(data.collectedAt)}`;
        toast("vManage の情報を収集しました", "ok");
        App.refreshStatus();
      } catch (error) {
        toast(error.message, "err");
      }
    }));
    $("content").replaceChildren(
      connectionCard(status),
      card("vManage から収集", { step: "2", stepState: status.discovery ? "done" : (status.connection.configured ? "" : "idle"),
        sub: "読み取りだけです。vManage の設定は変更しません", right: h("a", { class: "btn", href: "/apply" }, "設定適用へ →") },
        h("div", { class: "actions" }, button, info)),
      results);
    if (status.discovery) {
      try { renderDiscovery(results, await api("/api/discovery")); } catch (error) { toast(error.message, "err"); }
    }
  }
  init();
})();
