"use strict";
(() => {
  const { $, h, api, toast, fmtTime, badge, busy, card, notice } = App;
  const COLLAPSE_OVER = 8;

  const state = {
    discovery: null,
    target: null,
    sets: [],
    snapshots: [],
    snapshot: "latest",
    mode: "subset",
    ip: new Set(),
    url: new Set(),
    known: new Set(),
    ipv6: false,
    includesIpv6: true,
  };
  let previewTimer = null;

  // ---- step 1: where -------------------------------------------------------------------
  function selectedGroup() {
    return state.discovery && state.discovery.policyGroups.find((g) => g.name === state.target.policyGroup);
  }

  // Saved values can name another Manager's objects (the connection was switched). They have no
  // row on this page to untick, so drop them here and say so. Returns what was dropped.
  function dropUnknownTarget() {
    if (!state.discovery) return [];
    const t = state.target;
    const dropped = [];
    const groups = state.discovery.policyGroups;
    if (!groups.some((g) => g.name === t.policyGroup)) {
      if (t.policyGroup) dropped.push(`Policy Group ${t.policyGroup}`);
      t.policyGroup = (groups.find((g) => g.devices.some((d) => d.hostName)) || groups.find((g) => g.devices.length) || groups[0] || {}).name || "";
    }
    const group = selectedGroup();
    const known = new Set((group ? group.devices : []).map((d) => d.hostName).filter(Boolean));
    const gone = t.devices.filter((name) => !known.has(name));
    if (gone.length) dropped.push(`デバイス ${gone.join(", ")}`);
    t.devices = t.devices.filter((name) => known.has(name));
    if (t.mode === "existing" && !(group && group.trafficPolicies.some((p) => p.name === t.policyName))) {
      dropped.push(`Traffic Policy ${t.policyName}`);
      t.mode = "dedicated";
      t.policyName = "MS365_DIA";
    }
    return dropped;
  }

  function vpnCandidates(group) {
    const discovery = state.discovery;
    const deviceIds = new Set(group.devices.filter((d) => state.target.devices.includes(d.hostName)).map((d) => d.id));
    const names = new Set();
    for (const cg of discovery.configGroups) {
      if (!deviceIds.size || cg.deviceIds.some((id) => deviceIds.has(id))) cg.serviceVpns.forEach((v) => names.add(v));
    }
    group.trafficPolicies.forEach((p) => p.vpns.forEach((v) => names.add(v)));
    return [...names].sort();
  }

  function renderWhere() {
    const root = $("where");
    if (!state.discovery) {
      root.replaceChildren(notice("warn", "vManage の情報がまだありません。", h("a", { href: "/setup" }, "情報収集ページ"), " で収集してから選んでください。"));
      return;
    }
    const t = state.target;
    const groups = state.discovery.policyGroups;
    const group = selectedGroup();

    const groupOptions = h("div", { class: "options" }, ...groups.map((g) => {
      const usable = g.appPriorityProfile && g.hasPolicyObjectProfile;
      const el = h("label", { class: "option" + (g.name === t.policyGroup ? " selected" : "") + (usable ? "" : " disabled") },
        h("input", { type: "radio", name: "pg", disabled: !usable }),
        h("span", { class: "title" }, g.name),
        h("span", { class: "meta" }, `デバイス ${g.devices.length} 台 ／ App Priority: ${g.appPriorityProfile || "なし"}`),
        usable ? null : h("span", { class: "meta" }, "App Priority または policy-object プロファイルがありません"));
      if (usable) el.addEventListener("click", (event) => {
        event.preventDefault();
        if (t.policyGroup === g.name) return;
        t.policyGroup = g.name;
        t.devices = [];
        t.mode = "dedicated";
        renderWhere();
      });
      return el;
    }));

    const edges = new Map(state.discovery.edges.map((e) => [e.id, e]));
    const deviceRows = group ? group.devices.map((d) => {
      const box = h("input", { type: "checkbox", checked: t.devices.includes(d.hostName), disabled: !d.hostName });
      box.addEventListener("change", () => {
        t.devices = box.checked ? [...new Set([...t.devices, d.hostName])] : t.devices.filter((x) => x !== d.hostName);
        renderWhere();
      });
      const edge = edges.get(d.id) || {};
      return h("tr", { class: d.hostName ? "" : "disabled" },
        h("td", {}, h("label", { class: "check" }, box, h("b", {}, d.hostName || "（ホスト名なし）")),
          d.hostName ? null : h("div", { class: "hint" }, `${d.id} はまだ立ち上がっていないため選べません。ルータが接続されたら情報を取り直してください。`)),
        h("td", { class: "mono" }, d.systemIp), h("td", {}, d.siteId), h("td", {}, edge.model || ""),
        h("td", {}, edge.reachability === "reachable" ? badge("reachable", "ok") : badge(edge.reachability || "?", "err")),
        h("td", {}, d.upToDate ? badge("最新", "ok") : badge("未反映の変更あり", "warn")));
    }) : [];

    const policies = group ? group.trafficPolicies : [];
    const policyOptions = h("div", { class: "options" },
      ...policies.map((p) => {
        const isSelected = t.mode === "existing" && t.policyName === p.name;
        const el = h("label", { class: "option" + (isSelected ? " selected" : "") + (p.canAddRules ? "" : " disabled") },
          h("input", { type: "radio", name: "policy", disabled: !p.canAddRules }),
          h("span", { class: "title" }, p.name, p.managed ? badge("このツールが作成", "info") : null),
          h("span", { class: "meta" }, `方向 ${p.direction} ／ VPN ${p.vpns.join(", ")} ／ ルール ${p.sequenceCount} 件`),
          h("span", { class: "meta" }, p.canAddRules ? "既存のルールの前に MS365 のルールを追加します" : "方向が tunnel のため、NAT DIA のルールは追加できません"));
        if (p.canAddRules) el.addEventListener("click", (event) => {
          event.preventDefault();
          t.mode = "existing";
          t.policyName = p.name;
          renderWhere();
        });
        return el;
      }),
      (() => {
        const el = h("label", { class: "option" + (t.mode === "dedicated" ? " selected" : "") },
          h("input", { type: "radio", name: "policy" }),
          h("span", { class: "title" }, "専用の Traffic Policy を新規作成"),
          h("span", { class: "meta" }, "このツールだけが管理するポリシー（方向 service）を作ります"));
        el.addEventListener("click", (event) => {
          if (event.target.tagName === "INPUT" && event.target.type !== "radio") return;
          event.preventDefault();
          if (t.mode !== "dedicated") {
            t.mode = "dedicated";
            const managed = policies.find((p) => p.managed);
            t.policyName = managed ? managed.name : "MS365_DIA";
            renderWhere();
          }
        });
        return el;
      })());

    let dedicated = null;
    if (t.mode === "dedicated" && group) {
      const name = h("input", { type: "text", value: t.policyName, maxlength: "32" });
      name.addEventListener("input", () => { t.policyName = name.value.trim(); });
      const vpnBoxes = vpnCandidates(group).map((v) => {
        const box = h("input", { type: "checkbox", checked: t.serviceVpns.includes(v) });
        box.addEventListener("change", () => {
          t.serviceVpns = box.checked ? [...new Set([...t.serviceVpns, v])] : t.serviceVpns.filter((x) => x !== v);
        });
        return h("label", { class: "check chip" }, box, v);
      });
      const conflicts = policies.filter((p) => p.canAddRules && !p.managed);
      dedicated = h("div", { class: "card-body" },
        h("div", { class: "form-grid" }, h("label", { class: "field" }, "新しい Traffic Policy の名前", name)),
        h("p", { class: "hint" }, "対象のサービス VPN"),
        h("div", { class: "chips" }, ...vpnBoxes),
        conflicts.length ? notice("warn", `この Policy Group には方向 service/all のポリシー（${conflicts.map((p) => p.name).join(", ")}）があります。同じ VPN を対象にすると vManage が拒否するので、その場合は既存ポリシーへの追加を選んでください。`) : null);
    }

    const leftovers = policies.filter((p) => (p.managed || p.hasOwnRules) && !(p.name === t.policyName));
    const restrict = h("input", { type: "checkbox", checked: t.restrictToSites });
    restrict.addEventListener("change", () => { t.restrictToSites = restrict.checked; });
    const fallback = h("input", { type: "checkbox", checked: t.natFallback });
    fallback.addEventListener("change", () => { t.natFallback = fallback.checked; });
    const dia = h("input", { type: "text", value: t.diaInterfaces.join(","), placeholder: "空欄 = NAT が有効なすべてのインターフェース" });
    dia.addEventListener("input", () => { t.diaInterfaces = dia.value.split(",").map((s) => s.trim()).filter(Boolean); });

    root.replaceChildren(...[
      h("h3", {}, "Policy Group"), groupOptions,
      h("h3", {}, "適用するデバイス"),
      deviceRows.length ? h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", {}, "ホスト名"), h("th", {}, "System IP"), h("th", {}, "Site"), h("th", {}, "モデル"), h("th", {}, "到達性"), h("th", {}, "Policy Group の状態"))),
        h("tbody", {}, ...deviceRows))) : h("div", { class: "empty" }, "この Policy Group に関連付けられたデバイスはありません。"),
      h("h3", {}, "ルールを追加する Traffic Policy"), policyOptions, dedicated,
      leftovers.length ? notice("warn", `${leftovers.map((p) => p.name).join(", ")} には、このツールのルールまたは専用ポリシーが残っています。追加先を変える場合は、重複しないよう vManage で外してください。`) : null,
      h("h3", {}, "オプション"),
      h("div", { class: "actions" },
        h("label", { class: "switch" }, restrict, h("span", { class: "track" }), "選んだデバイスのサイトだけに適用する"),
        h("label", { class: "switch" }, fallback, h("span", { class: "track" }), "DIA が使えないときはオーバーレイに戻す（NAT fallback）")),
      h("div", { class: "form-grid" }, h("label", { class: "field" }, "DIA に使うインターフェース（任意・カンマ区切り）", dia)),
      notice("info", "共用の Policy Group を一部のデバイスにだけデプロイしても、vSmart には Policy Group 全体の最新内容が反映されます。未反映の変更があるデバイスがあれば、事前に確認してください。"),
    ].filter(Boolean));
  }

  function targetBody() {
    const t = state.target;
    return { policyGroup: t.policyGroup, devices: t.devices, mode: t.mode, policyName: t.policyName,
      serviceVpns: t.serviceVpns, restrictToSites: t.restrictToSites, natFallback: t.natFallback, diaInterfaces: t.diaInterfaces };
  }

  // ---- step 2: what --------------------------------------------------------------------
  function lines(text) { return text.split("\n").map((s) => s.trim()).filter(Boolean); }

  function currentSelection() {
    return { mode: state.mode, ip_set_ids: [...state.ip], url_set_ids: [...state.url], known_set_ids: [...state.known],
             extra_prefixes: lines($("extra-prefixes").value), extra_urls: lines($("extra-urls").value), ipv6: state.ipv6 };
  }

  function hasIps(item) { return item.ips.length > 0 || item.ipv6.length > 0; }

  function ipLabel(item) {
    return state.ipv6 ? `IP（IPv4 ${item.ips.length} ／ IPv6 ${item.ipv6.length}）` : `IP（${item.ips.length}）`;
  }

  function ipListText(item) {
    if (!state.ipv6 || !item.ipv6.length) return item.ips.join("\n");
    return [...item.ips, ...item.ipv6].join("\n");
  }

  function applyIpv6() {
    $("ipv6-toggle").checked = state.ipv6;
    $("ipv6-list-box").hidden = !state.ipv6;
    $("ipv6-warn").hidden = !(state.ipv6 && !state.includesIpv6);
  }

  function tristate(box, ids, chosen) {
    const on = ids.filter((id) => chosen.has(id)).length;
    box.checked = ids.length > 0 && on === ids.length;
    box.indeterminate = on > 0 && on < ids.length;
    box.disabled = ids.length === 0;
  }

  function renderGroups() {
    const groups = new Map();
    for (const item of state.sets) {
      if (!groups.has(item.appName)) groups.set(item.appName, []);
      groups.get(item.appName).push(item);
    }
    const root = $("groups");
    root.replaceChildren();
    for (const [name, items] of [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
      const ipIds = items.filter(hasIps).map((s) => s.id);
      const urlIds = items.filter((s) => s.urls.length).map((s) => s.id);
      const ipAll = h("input", { type: "checkbox" });
      const urlAll = h("input", { type: "checkbox" });
      const counts = h("span", { class: "counts" });
      const syncers = [];
      const refresh = () => {
        tristate(ipAll, ipIds, state.ip);
        tristate(urlAll, urlIds, state.url);
        counts.textContent = `IP ${ipIds.filter((id) => state.ip.has(id)).length}/${ipIds.length} ・ URL ${urlIds.filter((id) => state.url.has(id)).length}/${urlIds.length}`;
      };
      const toggleAll = (ids, chosen, box) => () => {
        ids.forEach((id) => (box.checked ? chosen.add(id) : chosen.delete(id)));
        syncers.forEach((sync) => sync());
        refresh();
        schedulePreview();
      };
      ipAll.addEventListener("change", toggleAll(ipIds, state.ip, ipAll));
      urlAll.addEventListener("change", toggleAll(urlIds, state.url, urlAll));

      const tbody = h("tbody");
      for (const item of items) {
        const ipBox = h("input", { type: "checkbox", disabled: !hasIps(item) });
        const urlBox = h("input", { type: "checkbox", disabled: item.urls.length === 0 });
        const sync = () => { ipBox.checked = state.ip.has(item.id); urlBox.checked = state.url.has(item.id); };
        ipBox.addEventListener("change", () => { (ipBox.checked ? state.ip.add(item.id) : state.ip.delete(item.id)); refresh(); schedulePreview(); });
        urlBox.addEventListener("change", () => { (urlBox.checked ? state.url.add(item.id) : state.url.delete(item.id)); refresh(); schedulePreview(); });
        syncers.push(sync);
        sync();
        const isNew = state.known.size > 0 && !state.known.has(item.id);
        const ports = [item.tcpPorts && `TCP ${item.tcpPorts}`, item.udpPorts && `UDP ${item.udpPorts}`].filter(Boolean).join(" / ");
        const unsupported = item.urls.filter((u) => !u.supported).length;
        tbody.append(h("tr", {},
          h("td", {}, h("span", { class: `badge ${item.category}` }, item.category), isNew ? " " : null, isNew ? badge("新規", "err") : null,
            h("div", { class: "hint" }, `ID ${item.id}${item.required ? " ・必須" : ""}${item.expressRoute ? " ・ExpressRoute" : ""}${ports ? " ・" + ports : ""}`),
            item.notes ? h("div", { class: "hint" }, item.notes) : null),
          h("td", {}, h("label", { class: "check" }, ipBox, ipLabel(item)),
            hasIps(item) ? h("details", {}, h("summary", {}, "表示"), h("pre", { class: "list" }, ipListText(item))) : null),
          h("td", {}, h("label", { class: "check" }, urlBox, `URL（${item.urls.length}）`),
            item.urls.length ? h("details", {}, h("summary", {}, "表示"),
              h("pre", { class: "list" }, item.urls.map((u) => u.value + (u.supported ? "" : "  （取り込み不可）")).join("\n"))) : null,
            unsupported ? h("div", { class: "hint" }, `${unsupported} 件は取り込めません`) : null)));
      }
      refresh();
      const table = h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "区分"), h("th", {}, "IP"), h("th", {}, "URL"))), tbody);
      const toggle = h("button", { class: "btn", type: "button" });
      const setOpen = (open) => { table.hidden = !open; toggle.textContent = open ? "閉じる" : `開く（${items.length}）`; };
      toggle.addEventListener("click", () => setOpen(table.hidden));
      setOpen(items.length <= COLLAPSE_OVER);
      root.append(h("div", { class: "group" },
        h("div", { class: "group-head" }, h("h3", {}, name), counts,
          h("label", { class: "check" }, ipAll, "IP すべて"), h("label", { class: "check" }, urlAll, "URL すべて"), toggle),
        h("div", { class: "table-wrap" }, table)));
    }
  }

  function applyMode() {
    $("subset-box").hidden = state.mode !== "subset";
    for (const button of document.querySelectorAll("#mode button")) button.classList.toggle("active", button.dataset.mode === state.mode);
  }

  function schedulePreview() {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(refreshPreview, 250);
  }

  async function refreshPreview() {
    try {
      const result = await api("/api/preview", { selection: currentSelection(), snapshot: state.snapshot });
      const empty = !result.prefixes.length && !result.ipv6Prefixes.length && !result.urls.length;
      $("summary").textContent = `IPv4 ${result.prefixes.length} 件 ／ ` +
        (state.ipv6 ? `IPv6 ${result.ipv6Prefixes.length} 件 ／ ` : "") + `URL ${result.urls.length} 件` +
        (result.skippedUrls.length ? `（取り込めない URL ${result.skippedUrls.length} 件を除く）` : "") + (empty ? " — 何も選ばれていません" : "");
      $("prefix-list").textContent = result.prefixes.join("\n") || "（なし）";
      $("ipv6-list").textContent = result.ipv6Prefixes.join("\n") || "（なし）";
      $("url-list").textContent = result.urls.join("\n") || "（なし）";
      $("skipped-list").textContent = result.skippedUrls.join("\n");
      $("skipped-box").hidden = !result.skippedUrls.length;
    } catch (error) {
      $("summary").textContent = `計算できません: ${error.message}`;
    }
  }

  async function loadCatalog() {
    const box = $("what-body");
    try {
      const data = await api(`/api/catalog?snapshot=${encodeURIComponent(state.snapshot)}`);
      state.sets = data.sets;
      const s = data.selection;
      state.mode = s.mode;
      state.ip = new Set(s.ip_set_ids);
      state.url = new Set(s.url_set_ids);
      state.known = new Set(s.known_set_ids);
      state.ipv6 = Boolean(s.ipv6);
      state.includesIpv6 = Boolean(data.snapshot.includesIpv6);
      $("extra-prefixes").value = s.extra_prefixes.join("\n");
      $("extra-urls").value = s.extra_urls.join("\n");
      $("catalog-info").textContent = `表示中のデータ: ${fmtTime(data.snapshot.fetchedAt)} 取得 ／ バージョン ${data.version} ／ エンドポイントセット ${data.sets.length} 件` +
        (data.saved ? "" : " ／ 選択はまだ保存されていません（.env の条件から表示）");
      box.hidden = false;
      $("no-data").replaceChildren();
      applyMode();
      applyIpv6();
      renderGroups();
      schedulePreview();
    } catch (error) {
      box.hidden = true;
      $("no-data").replaceChildren(notice("warn", error.message, " ", h("a", { href: "/ms365" }, "MS365 取得・一覧へ")));
    }
  }

  function whatCard() {
    const snapshotSelect = h("select", {}, h("option", { value: "latest" }, "最新の保存済みデータ"),
      ...state.snapshots.map((s) => h("option", { value: s.id }, `${fmtTime(s.fetchedAt)} ｜ ${s.version}`)));
    snapshotSelect.addEventListener("change", () => { state.snapshot = snapshotSelect.value; loadCatalog(); });
    const mode = h("div", { class: "segmented", id: "mode" },
      h("button", { type: "button", "data-mode": "all" }, "すべて取り込む"),
      h("button", { type: "button", "data-mode": "subset" }, "一部だけ取り込む"));
    mode.addEventListener("click", (event) => {
      const value = event.target.dataset && event.target.dataset.mode;
      if (!value) return;
      state.mode = value;
      if (value === "subset" && !state.ip.size && !state.url.size) {
        state.sets.forEach((s) => { if (hasIps(s)) state.ip.add(s.id); if (s.urls.length) state.url.add(s.id); });
        renderGroups();
      }
      applyMode();
      schedulePreview();
    });
    const bulk = (key, pick, on) => () => {
      state.sets.filter(pick).forEach((s) => (on ? state[key].add(s.id) : state[key].delete(s.id)));
      renderGroups();
      schedulePreview();
    };
    const ipv6Toggle = h("input", { type: "checkbox", id: "ipv6-toggle" });
    ipv6Toggle.addEventListener("change", () => {
      state.ipv6 = ipv6Toggle.checked;
      applyIpv6();
      renderGroups();
      schedulePreview();
    });
    return card("取り込む範囲", { step: "2", sub: "Microsoft のアプリ名（サービスエリア）と区分ごとに、IP と URL を別々に選びます",
      right: h("label", { class: "field" }, "一覧に使うデータ", snapshotSelect) },
      h("div", { id: "no-data" }),
      h("div", { id: "what-body", hidden: true },
        h("div", { class: "actions" }, mode, h("span", { class: "hint", id: "catalog-info" })),
        h("p", { class: "hint" }, "すべて取り込む: 公開されているものを全部入れます（新しいアプリも自動で入ります）。一部だけ: 下の表で ON にしたものだけを入れます。選択はデータの版に関係なく、エンドポイントセットの ID で保存されます。"),
        h("div", { class: "actions" },
          h("label", { class: "check" }, ipv6Toggle, "IPv6 プレフィックスも取り込む"),
          h("span", { class: "hint" }, "ON にすると、IP を選んだアプリの IPv6 プレフィックスを別の IPv6 用リストに入れ、IPv6 用のルールを追加します。")),
        h("div", { id: "ipv6-warn", hidden: true },
          notice("warn", "表示中のデータは IPv6 に対応する前に取得したもので、IPv6 プレフィックスが入っていません。IPv6 を使うときは MS365 のデータを取得し直してください。")),
        h("div", { id: "subset-box" },
          h("div", { class: "actions" },
            h("button", { class: "btn", type: "button", onclick: bulk("ip", (s) => s.ips.length, true) }, "IP をすべて ON"),
            h("button", { class: "btn", type: "button", onclick: bulk("ip", () => true, false) }, "IP をすべて OFF"),
            h("button", { class: "btn", type: "button", onclick: bulk("url", (s) => s.urls.length, true) }, "URL をすべて ON"),
            h("button", { class: "btn", type: "button", onclick: bulk("url", () => true, false) }, "URL をすべて OFF")),
          h("div", { id: "groups" })),
        h("div", { class: "split" },
          h("label", { class: "field" }, "追加の IP プレフィックス（IPv4 / IPv6、1 行に 1 つ）", h("textarea", { id: "extra-prefixes", rows: "3", spellcheck: "false", oninput: schedulePreview })),
          h("label", { class: "field" }, "追加の URL（先頭のワイルドカードのみ可: *.example.com）", h("textarea", { id: "extra-urls", rows: "3", spellcheck: "false", oninput: schedulePreview }))),
        h("details", {}, h("summary", {}, "IPv4 プレフィックス一覧"), h("pre", { class: "list", id: "prefix-list" })),
        h("details", { id: "ipv6-list-box", hidden: true }, h("summary", {}, "IPv6 プレフィックス一覧"), h("pre", { class: "list", id: "ipv6-list" })),
        h("details", {}, h("summary", {}, "URL 一覧"), h("pre", { class: "list", id: "url-list" })),
        h("details", { id: "skipped-box", hidden: true }, h("summary", {}, "取り込めない URL"), h("pre", { class: "list", id: "skipped-list" }))));
  }

  // ---- step 3: save and check --------------------------------------------------------------
  function checkCard() {
    const output = h("pre", { class: "console" });
    const status = h("div", { class: "status-line" });
    const con = App.console(output, status);
    // What the page shows now; the server checks both parts before saving either.
    const pageValues = () => {
      const body = { snapshot: state.snapshot };
      if (state.discovery) body.target = targetBody();
      if (state.sets.length) body.selection = currentSelection();
      return body;
    };
    const saveAll = () => api("/api/settings", pageValues());
    const save = h("button", { class: "btn primary", type: "button" }, "適用先と範囲を保存");
    save.addEventListener("click", () => busy(save, "保存しています…", async () => {
      try { await saveAll(); toast("保存しました", "ok"); App.refreshStatus(); } catch (error) { toast(error.message, "err"); }
    }));
    const names = h("button", { class: "btn", type: "button" }, "名前の重複チェック（保存しない）");
    names.addEventListener("click", () => busy(names, "確認しています…", async () => {
      try {
        const result = await api("/api/names", pageValues());
        con.clear(); con.write(result.report); con.setStatus("名前の重複はありません。", "ok");
      } catch (error) { con.setStatus(error.message, "err"); }
    }));
    const dry = h("button", { class: "btn", type: "button" }, "保存して試行（変更しない）");
    dry.addEventListener("click", () => busy(dry, "試行中…", async () => {
      try {
        await saveAll();
        await api("/api/run", { kind: "dry_run", source: state.snapshot });
        await con.follow("試行");
      } catch (error) { con.setStatus(error.message, "err"); }
    }));
    return card("保存と確認", { step: "3", sub: "試行は vManage を読むだけで、何も書き込みません。デプロイは「今すぐ実行」ページで行います",
      right: h("a", { class: "btn", href: "/run" }, App.icon("run"), "今すぐ実行へ →") },
      h("div", { class: "actions" }, save, names, dry), status, output);
  }

  async function init() {
    await App.shell("apply", "設定適用", "どこに（Policy Group・デバイス・Traffic Policy）、何を（MS365 のどのアプリの IP / URL）入れるかを決めて保存します。");
    const [target, discovery, snapshots] = await Promise.all([
      api("/api/target"),
      api("/api/discovery").catch(() => null),
      api("/api/snapshots").catch(() => ({ snapshots: [] })),
    ]);
    state.target = target;
    state.discovery = discovery;
    state.snapshots = snapshots.snapshots;
    const names = target.names;
    const dropped = dropUnknownTarget();
    $("content").replaceChildren(
      dropped.length ? notice("warn", `保存済みの適用先のうち、今の接続先にないものを外しました: ${dropped.join(" ／ ")}。適用先を選び直して保存してください。`) : "",
      card("適用先", { step: "1", sub: discovery ? `vManage の情報: ${fmtTime(discovery.collectedAt)} に収集` : "",
        right: h("a", { class: "btn", href: "/setup" }, "情報を取り直す") }, h("div", { id: "where" })),
      whatCard(),
      notice("info", "作成・更新するオブジェクト: ", h("code", {}, names.prefixList), "（IPv4 リスト）、",
        h("code", {}, names.ipv6PrefixList), "（IPv6 リスト。IPv6 を取り込むときだけ）、", h("code", {}, names.customApp),
        "（カスタムアプリ）、", h("code", {}, names.appList), "（アプリリスト）。カスタムアプリ名は built-in や既存のアプリと重複しないことを実行前に確認します。"),
      checkCard(),
      h("div", { class: "sticky-bar" }, h("span", { class: "summary", id: "summary" }, "—"),
        h("span", { class: "hint" }, "選択に基づく見込みです")));
    renderWhere();
    loadCatalog();
  }
  init();
})();
