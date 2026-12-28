(() => {
  const csrf = document.querySelector('meta[name="wf-csrf"]').content;
  const defaultWorkMeta = document.querySelector('meta[name="wf-default-work"]').content;
  let worksList = [];
  let currentWork = defaultWorkMeta || "";
  let currentView = "all";
  let currentFeedbackStatus = "open";
  let lastOverviewData = null;
  let openDrawerTarget = null;
  let drawerHistory = [];
  let pendingQuote = "";
  let pendingSelectionText = "";

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };
  const clear = (node) => { while (node.firstChild) node.removeChild(node.firstChild); };
  const toast = (msg) => {
    const t = $("toast");
    t.textContent = msg;
    t.classList.add("open");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { t.classList.remove("open"); }, 3200);
  };

  async function apiGet(path) {
    try {
      const res = await fetch(path, { headers: { "Accept": "application/json" } });
      return await res.json();
    } catch (_err) {
      return { ok: false, error: { code: "NETWORK_ERROR", message: "网络异常或服务未返回合法 JSON" } };
    }
  }

  async function apiPost(path, body) {
    try {
      const res = await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-WF-Token": csrf },
        body: JSON.stringify(body),
      });
      return await res.json();
    } catch (_err) {
      return { ok: false, error: { code: "NETWORK_ERROR", message: "网络异常或服务未返回合法 JSON" } };
    }
  }

  function dotClassFor(state) {
    if (state === "done" || state === "confirmed" || state === "pass" || state === "published" || state === "resolved") return "dot dot-done";
    if (state === "ready" || state === "active") return "dot dot-ready";
    if (state === "stalled" || state === "failed" || state === "fail" || state === "error") return "dot dot-bad";
    if (state === "blocked" || state === "draft" || state === "pending" || state === "open" || state === "reviewing" || state === "observing") return "dot dot-warn";
    return "dot dot-muted";
  }

  function badgeClassFor(state) {
    if (state === "done" || state === "confirmed" || state === "pass" || state === "published" || state === "resolved") return "badge b-done";
    if (state === "ready" || state === "active") return "badge b-ready";
    if (state === "stalled" || state === "failed" || state === "fail" || state === "error") return "badge b-bad";
    if (state === "blocked" || state === "draft" || state === "pending" || state === "open" || state === "reviewing" || state === "observing") return "badge b-warn";
    return "badge b-neutral";
  }

  function resolveRefTarget(rawRef) {
    if (typeof rawRef !== "string") return null;
    const trimmed = rawRef.trim();
    const atIdx = trimmed.indexOf("@");
    const baseId = atIdx >= 0 ? trimmed.slice(0, atIdx) : trimmed;
    const verStr = atIdx >= 0 ? trimmed.slice(atIdx + 1) : "";
    const version = /^[1-9][0-9]*$/.test(verStr) ? Number(verStr) : null;
    if (/^TASK-[a-f0-9]{12}$/.test(baseId)) return { kind: "task", id: baseId, version: null };
    if (/^PLAN-[a-f0-9]{12}$/.test(baseId)) return { kind: "plan", id: baseId, version };
    if (/^VER-[a-f0-9]{12}$/.test(baseId)) return { kind: "verify", id: baseId, version: null };
    if (/^CASE-[a-f0-9]{12}$/.test(baseId)) return { kind: "case", id: baseId, version };
    if (/^IDEA-[a-f0-9]{12}$/.test(baseId)) return { kind: "idea", id: baseId, version: null };
    if (/^ISS-[a-f0-9]{12}$/.test(baseId)) return { kind: "issue", id: baseId, version: null };
    return null;
  }

  function makeRefChip(rawRef, labelText, fromDrawer) {
    const target = resolveRefTarget(rawRef);
    const chip = el("button", "chip-link", labelText || rawRef);
    chip.type = "button";
    if (target) {
      chip.addEventListener("click", (ev) => {
        ev.stopPropagation();
        openDetail(target.kind, target.id, { version: target.version, pushHistory: Boolean(fromDrawer) });
      });
    } else {
      chip.disabled = true;
    }
    return chip;
  }

  function makeRowClickable(node, handler) {
    node.tabIndex = 0;
    node.addEventListener("click", handler);
    node.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        handler();
      }
    });
  }

  function hideSelectionBubble() {
    $("selBubble").classList.remove("open");
    pendingSelectionText = "";
  }

  function setModalQuote(quoteText) {
    pendingQuote = (quoteText || "").trim();
    if (pendingQuote) {
      $("fbQuoteText").textContent = pendingQuote;
      $("fbQuoteBox").classList.remove("hidden");
    } else {
      $("fbQuoteText").textContent = "";
      $("fbQuoteBox").classList.add("hidden");
    }
  }

  function openFeedbackModal(prefillLink, quoteText, lockLink) {
    hideSelectionBubble();
    const linkVal = (prefillLink || "").trim();
    $("fbLink").value = linkVal;
    if (lockLink && linkVal) {
      $("fbLinkLocked").textContent = "关联对象 · " + linkVal;
      $("fbLinkLocked").classList.remove("hidden");
      $("fbLink").classList.add("hidden");
    } else {
      $("fbLinkLocked").textContent = "";
      $("fbLinkLocked").classList.add("hidden");
      $("fbLink").classList.remove("hidden");
    }
    setModalQuote(quoteText || "");
    $("fbModalMask").classList.add("open");
    setTimeout(() => $("fbTitle").focus(), 20);
  }

  function closeFeedbackModal() {
    $("fbModalMask").classList.remove("open");
    setModalQuote("");
  }

  function updateDrawerBackButton() {
    $("drawerBack").classList.toggle("hidden", drawerHistory.length === 0);
  }

  function closeDrawer() {
    hideSelectionBubble();
    openDrawerTarget = null;
    drawerHistory = [];
    updateDrawerBackButton();
    $("drawerMask").classList.remove("open");
  }

  function shortTime(iso) {
    if (!iso || typeof iso !== "string") return "";
    return iso.replace("T", " ").slice(0, 16);
  }

  function shortDigest(d) {
    if (typeof d !== "string" || d.length <= 16) return d || "";
    return d.slice(0, 10) + "…" + d.slice(-6);
  }

  function renderAnnotationBody(container, rawBody) {
    const wrap = el("div", "ann-body");
    const lines = String(rawBody || "").replace(/\r\n/g, "\n").split("\n");
    let quoteBuf = [];
    const flushQuote = () => {
      if (quoteBuf.length) {
        wrap.appendChild(el("div", "quote-block", quoteBuf.join("\n")));
        quoteBuf = [];
      }
    };
    for (const line of lines) {
      if (line.startsWith("> ")) {
        quoteBuf.push(line.slice(2));
      } else if (line === ">") {
        quoteBuf.push("");
      } else {
        flushQuote();
        if (line.trim()) wrap.appendChild(el("p", "md-p", line));
      }
    }
    flushQuote();
    if (wrap.firstChild) container.appendChild(wrap);
  }

  async function archiveFeedbackItem(fbId, btn) {
    if (btn) btn.disabled = true;
    const res = await apiPost("/api/action/feedback-archive", { work: currentWork, id: fbId });
    if (btn) btn.disabled = false;
    toast(res.ok ? "已归档批注 " + fbId : ((res.error && res.error.message) || "归档失败"));
    if (!res.ok) return;
    await loadOverview();
    if (currentView === "feedback") await loadFeedbackView();
    if (openDrawerTarget) {
      const fbRes = await apiGet("/api/feedback?work=" + encodeURIComponent(currentWork)
                                 + "&status=all&link=" + encodeURIComponent(openDrawerTarget.id));
      const annSec = $("drawerAnnotations");
      if (annSec && fbRes.ok) renderDrawerAnnotations(annSec, fbRes.items || []);
    }
  }

  function renderDrawerAnnotations(sec, items) {
    clear(sec);
    const head = el("div", "chip-row");
    head.appendChild(el("span", "drawer-sec-label", "关联批注 · ANNOTATIONS"));
    head.appendChild(el("span", "badge b-neutral", String(items.length)));
    sec.appendChild(head);
    if (!items.length) {
      sec.appendChild(el("div", "hint-note", "暂无批注，可直接划选下方正文文字添加选区批注。"));
      return;
    }
    const list = el("div", "ann-list");
    items.forEach((fb) => {
      const card = el("div", "ann-item");
      const top = el("div", "ann-head");
      const left = el("span", "ann-title");
      left.appendChild(el("span", fb.status === "open" ? "dot dot-warn" : "dot dot-muted"));
      left.appendChild(el("span", "", fb.title || fb.id));
      top.appendChild(left);
      const right = el("span", "row-meta");
      right.appendChild(el("span", fb.status === "open" ? "badge b-warn" : "badge b-neutral", fb.status || "open"));
      if (fb.updated) right.appendChild(el("span", "ann-time", shortTime(fb.updated)));
      if (fb.status === "open") {
        const abtn = el("button", "btn btn-quiet btn-sm", "归档");
        abtn.type = "button";
        abtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          archiveFeedbackItem(fb.id, abtn);
        });
        right.appendChild(abtn);
      }
      top.appendChild(right);
      card.appendChild(top);
      if (fb.body) renderAnnotationBody(card, fb.body);
      list.appendChild(card);
    });
    sec.appendChild(list);
  }

  function handleDrawerSelection() {
    if (!openDrawerTarget) { hideSelectionBubble(); return; }
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      hideSelectionBubble();
      return;
    }
    const range = sel.getRangeAt(0);
    const anchor = range.commonAncestorContainer;
    const baseNode = anchor.nodeType === 1 ? anchor : anchor.parentElement;
    if (!baseNode || !baseNode.closest || !baseNode.closest("#drawerBody .annotatable-body")) {
      hideSelectionBubble();
      return;
    }
    const raw = sel.toString().replace(/\r\n/g, "\n").trim();
    if (!raw) { hideSelectionBubble(); return; }
    pendingSelectionText = raw.length > 500 ? raw.slice(0, 500) + "..." : raw;
    const rect = range.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) { hideSelectionBubble(); return; }
    const bubble = $("selBubble");
    bubble.classList.add("open");
    const bw = bubble.offsetWidth || 104;
    const left = Math.min(Math.max(12, rect.left + rect.width / 2 - bw / 2), window.innerWidth - bw - 12);
    const top = Math.max(12, rect.top - 38);
    bubble.style.left = left + "px";
    bubble.style.top = top + "px";
  }

  function renderSafeMarkdown(container, rawText, annotatable) {
    const box = el("div", annotatable ? "md-box annotatable-body" : "md-box");
    const lines = String(rawText || "").replace(/\r\n/g, "\n").split("\n");
    let inFence = false;
    let fenceBuf = [];
    let listEl = null;
    const flushList = () => { if (listEl) { box.appendChild(listEl); listEl = null; } };
    for (const line of lines) {
      if (line.trim().startsWith("```")) {
        flushList();
        if (inFence) {
          box.appendChild(el("pre", "md-pre", fenceBuf.join("\n")));
          fenceBuf = [];
          inFence = false;
        } else {
          inFence = true;
        }
        continue;
      }
      if (inFence) {
        fenceBuf.push(line);
        continue;
      }
      if (!line.trim()) {
        flushList();
        continue;
      }
      if (line.startsWith("### ")) {
        flushList();
        box.appendChild(el("div", "md-h md-h3", line.slice(4).trim()));
      } else if (line.startsWith("## ")) {
        flushList();
        box.appendChild(el("div", "md-h md-h2", line.slice(3).trim()));
      } else if (line.startsWith("# ")) {
        flushList();
        box.appendChild(el("div", "md-h md-h1", line.slice(2).trim()));
      } else if (line.startsWith("- ") || line.startsWith("* ")) {
        if (!listEl) listEl = el("ul", "md-ul");
        listEl.appendChild(el("li", "", line.slice(2).trim()));
      } else {
        flushList();
        box.appendChild(el("p", "md-p", line));
      }
    }
    flushList();
    if (inFence && fenceBuf.length) box.appendChild(el("pre", "md-pre", fenceBuf.join("\n")));
    container.appendChild(box);
  }

  function renderTaskCheckCard(container, rec, checkResp) {
    if (!checkResp) return;
    if (!checkResp.ok) {
      const errCard = el("div", "gate-card state-blocked");
      const h = el("div", "gate-card-head");
      h.appendChild(el("span", "gate-card-title", "交付门禁与签收核验"));
      h.appendChild(el("span", "badge b-bad", "核验失败"));
      errCard.appendChild(h);
      const b = el("div", "gate-card-body");
      b.appendChild(el("div", "hint-note", (checkResp.error && checkResp.error.message) || "无法获取门禁核验信息"));
      errCard.appendChild(b);
      container.appendChild(errCard);
      return;
    }

    const chk = checkResp.check || {};
    const signoff = checkResp.signoff || {};
    const gaps = Array.isArray(chk.gaps) ? chk.gaps : [];
    const diags = Array.isArray(chk.diagnostics) ? chk.diagnostics : [];
    const isClosed = rec.status === "done" || rec.status === "cancelled";

    let stateCls = "state-blocked";
    let statusBadgeCls = "badge b-warn";
    let statusText = gaps.length ? ("存在 " + gaps.length + " 项缺口") : "未就绪";
    let dotCls = "dot dot-warn";

    if (signoff.status === "signed") {
      stateCls = "state-signed";
      statusBadgeCls = "badge b-done";
      statusText = "已签收";
      dotCls = "dot dot-done";
    } else if (signoff.status === "ready_to_signoff" && !isClosed) {
      stateCls = "state-signoff";
      statusBadgeCls = "badge b-ready";
      statusText = "待人工签收";
      dotCls = "dot dot-ready";
    } else if (chk.ready) {
      stateCls = "state-signed";
      statusBadgeCls = "badge b-done";
      statusText = "门禁已通过";
      dotCls = "dot dot-done";
    } else if (gaps.some((g) => String(g).includes("failed") || String(g).includes("blocked"))) {
      dotCls = "dot dot-bad";
      statusBadgeCls = "badge b-bad";
    }

    const card = el("div", "gate-card " + stateCls);
    const head = el("div", "gate-card-head");
    const titleWrap = el("span", "gate-card-title");
    titleWrap.appendChild(el("span", dotCls));
    titleWrap.appendChild(el("span", "", "交付门禁与签收核验"));
    head.appendChild(titleWrap);
    head.appendChild(el("span", statusBadgeCls, statusText));
    card.appendChild(head);

    const body = el("div", "gate-card-body");

    if (chk.code_review && typeof chk.code_review === "object") {
      const cr = chk.code_review;
      const kv = el("div", "gate-kv");
      kv.appendChild(el("span", "gate-kv-label", "盲审状态"));
      const passed = Number(cr.passed || 0);
      const required = Number(cr.required || 0);
      const blocked = Number(cr.blocked || 0);
      kv.appendChild(el("span", cr.ready ? "badge b-done" : (blocked > 0 ? "badge b-bad" : "badge b-warn"),
                        cr.ready ? ("通过 " + passed + "/" + required) : ("未通过 " + passed + "/" + required)));
      if (blocked > 0) kv.appendChild(el("span", "badge b-bad", "阻塞 " + blocked));
      body.appendChild(kv);
    }

    const gateEntries = chk.gates && typeof chk.gates === "object" ? Object.entries(chk.gates) : [];
    if (gateEntries.length) {
      const kv = el("div", "gate-kv");
      kv.appendChild(el("span", "gate-kv-label", "本地门禁"));
      gateEntries.forEach(([repoAlias, verId]) => {
        if (typeof verId === "string" && verId) {
          kv.appendChild(makeRefChip(verId, repoAlias + " · " + verId, true));
        }
      });
      body.appendChild(kv);
    }

    const evEntries = chk.evidence && typeof chk.evidence === "object" ? Object.entries(chk.evidence) : [];
    if (evEntries.length) {
      const kv = el("div", "gate-kv");
      kv.appendChild(el("span", "gate-kv-label", "验收证据"));
      evEntries.forEach(([caseRef, verId]) => {
        kv.appendChild(makeRefChip(caseRef, caseRef, true));
        if (typeof verId === "string" && verId) {
          kv.appendChild(makeRefChip(verId, verId, true));
        }
      });
      body.appendChild(kv);
    }

    if (diags.length || gaps.length) {
      const ul = el("ul", "gap-list");
      const items = diags.length ? diags : gaps.map((g) => ({ gap: g, reason: String(g) }));
      items.forEach((d) => {
        const isSignoffGap = typeof d.gap === "string" && (d.gap.endsWith(":needs_confirmation") || d.gap.endsWith(":invalid_signoff"));
        const isSevere = typeof d.gap === "string" && (d.gap.includes("failed") || d.gap.includes("blocked"));
        const li = el("li", "gap-item" + (isSevere ? " bad" : ""));
        const ghead = el("div", "gap-item-head");
        ghead.appendChild(el("span", "mono", d.gap || d.code || "gap"));
        if (isSignoffGap) ghead.appendChild(el("span", "badge b-ready", "人工签收"));
        li.appendChild(ghead);
        if (d.reason) li.appendChild(el("div", "", d.reason));
        const relatedIds = [];
        if (d.target && resolveRefTarget(d.target)) relatedIds.push(d.target);
        if (d.nearest && d.nearest.id && resolveRefTarget(d.nearest.id)) relatedIds.push(d.nearest.id);
        if (relatedIds.length) {
          const rrow = el("div", "chip-row");
          relatedIds.forEach((rid) => rrow.appendChild(makeRefChip(rid, rid, true)));
          li.appendChild(rrow);
        }
        ul.appendChild(li);
      });
      body.appendChild(ul);
    }

    // Anti-blind-signoff rule: ONLY render signoff trigger when can_signoff === true, valid digest, task not closed
    if (signoff.can_signoff === true && !isClosed && chk.review_digest && chk.rev) {
      const bar = el("div", "signoff-bar");
      bar.appendChild(el("span", "hint-note mono", "digest " + shortDigest(chk.review_digest) + " · rev " + chk.rev));
      const signBtn = el("button", "btn btn-done", "确认人工签收");
      signBtn.type = "button";
      bar.appendChild(signBtn);
      body.appendChild(bar);

      const confirmBox = el("div", "signoff-confirm-box hidden");
      confirmBox.appendChild(el("div", "", "请确认已核对上方门禁与验收证据，准备对 rev " + chk.rev + "（" + shortDigest(chk.review_digest) + "）写入人工签收凭据？"));
      const cActions = el("div", "signoff-confirm-actions");
      const cancelBtn = el("button", "btn btn-sm", "取消");
      cancelBtn.type = "button";
      const okBtn = el("button", "btn btn-done btn-sm", "确认签署");
      okBtn.type = "button";
      cancelBtn.addEventListener("click", () => {
        confirmBox.classList.add("hidden");
        signBtn.classList.remove("hidden");
      });
      okBtn.addEventListener("click", async () => {
        okBtn.disabled = true;
        cancelBtn.disabled = true;
        const res = await apiPost("/api/action/task-signoff", {
          work: currentWork,
          id: rec.id,
          rev: chk.rev,
          digest: chk.review_digest,
        });
        toast(res.ok ? ("已完成人工签收 " + rec.id) : ((res.error && res.error.message) || "签收失败"));
        if (res.ok) {
          await loadOverview();
          await openDetail("task", rec.id, { pushHistory: false });
        } else {
          okBtn.disabled = false;
          cancelBtn.disabled = false;
        }
      });
      cActions.appendChild(cancelBtn);
      cActions.appendChild(okBtn);
      confirmBox.appendChild(cActions);
      body.appendChild(confirmBox);

      signBtn.addEventListener("click", () => {
        signBtn.classList.add("hidden");
        confirmBox.classList.remove("hidden");
      });
    } else if (signoff.status === "signed") {
      const bar = el("div", "signoff-bar");
      bar.appendChild(el("span", "badge b-done", "已签收 · review_digest 已绑定"));
      if (chk.review_digest) bar.appendChild(el("span", "hint-note mono", shortDigest(chk.review_digest)));
      body.appendChild(bar);
    }

    card.appendChild(body);
    container.appendChild(card);
  }

  function renderKvSummary(container, pairs) {
    const valid = pairs.filter(([, v]) => v !== undefined && v !== null && v !== "");
    if (!valid.length) return;
    const grid = el("div", "kv-grid");
    valid.forEach(([k, v]) => {
      const item = el("div", "kv-card");
      item.appendChild(el("span", "kv-k", k));
      item.appendChild(el("span", "kv-v", String(v)));
      grid.appendChild(item);
    });
    container.appendChild(grid);
  }

  async function openDetail(kind, id, opts) {
    const options = opts || {};
    hideSelectionBubble();
    if (options.pushHistory && openDrawerTarget && (openDrawerTarget.id !== id || openDrawerTarget.kind !== kind)) {
      drawerHistory.push({
        kind: openDrawerTarget.kind,
        id: openDrawerTarget.id,
        version: openDrawerTarget.version || null,
      });
    } else if (!options.pushHistory && !options.isBack && !options.preserveHistory) {
      if (!openDrawerTarget || openDrawerTarget.id !== id || openDrawerTarget.kind !== kind) {
        drawerHistory = [];
      }
    }
    openDrawerTarget = { kind, id, version: options.version || null };
    updateDrawerBackButton();

    const mask = $("drawerMask");
    const body = $("drawerBody");
    $("drawerId").textContent = options.version ? (id + "@" + options.version) : id;
    $("drawerStatus").textContent = kind.toUpperCase();
    $("drawerStatus").className = "badge b-neutral";
    clear(body);
    body.appendChild(el("div", "empty-note", "加载中..."));
    mask.classList.add("open");

    let recUrl = "/api/record?work=" + encodeURIComponent(currentWork)
      + "&kind=" + encodeURIComponent(kind)
      + "&id=" + encodeURIComponent(id);
    if (options.version && (kind === "case" || kind === "plan")) {
      recUrl += "&version=" + encodeURIComponent(String(options.version));
    }

    const reqs = [
      apiGet(recUrl),
      apiGet("/api/feedback?work=" + encodeURIComponent(currentWork)
             + "&status=all&link=" + encodeURIComponent(id)),
    ];
    if (kind === "task") {
      reqs.push(apiGet("/api/task-check?work=" + encodeURIComponent(currentWork)
                       + "&id=" + encodeURIComponent(id)));
    }
    const [data, fbData, checkResp] = await Promise.all(reqs);
    if (!openDrawerTarget || openDrawerTarget.id !== id || openDrawerTarget.kind !== kind) return;

    clear(body);
    if (!data.ok) {
      body.appendChild(el("div", "badge b-bad", (data.error && data.error.message) || "读取失败"));
      return;
    }
    const rec = data.record || {};
    $("drawerStatus").textContent = rec.status || kind;
    $("drawerStatus").className = badgeClassFor(rec.status || "");

    body.appendChild(el("div", "drawer-title", rec.title || id));

    const metaRow = el("div", "chip-row");
    metaRow.appendChild(el("span", "badge b-neutral", kind));
    if (rec.rev !== undefined) metaRow.appendChild(el("span", "badge b-neutral", "rev " + rec.rev));
    if (rec.level) metaRow.appendChild(el("span", "badge b-neutral", rec.level));
    if (rec.type) metaRow.appendChild(el("span", "badge b-neutral", rec.type));
    if (rec.priority) metaRow.appendChild(el("span", "badge b-warn", rec.priority));
    if (rec.version) metaRow.appendChild(el("span", "badge b-neutral", "v" + rec.version));
    if (Array.isArray(rec.repos) && rec.repos.length) {
      metaRow.appendChild(el("span", "badge b-neutral", rec.repos.join(", ")));
    }
    if (rec.updated) metaRow.appendChild(el("span", "ann-time", shortTime(rec.updated)));
    body.appendChild(metaRow);

    if (kind === "task" && checkResp) {
      renderTaskCheckCard(body, rec, checkResp);
    }

    const actions = el("div", "drawer-actions");
    if (kind === "plan" && rec.status === "draft" && rec.rev) {
      const cbtn = el("button", "btn btn-primary", "确认方案");
      cbtn.type = "button";
      cbtn.addEventListener("click", async () => {
        const res = await apiPost("/api/action/plan-confirm", { work: currentWork, id: rec.id, rev: rec.rev });
        toast(res.ok ? "已确认方案 " + rec.id : ((res.error && res.error.message) || "确认失败"));
        if (res.ok) {
          await loadOverview();
          await openDetail("plan", rec.id, { preserveHistory: true });
        }
      });
      actions.appendChild(cbtn);
    }
    const fbtn = el("button", "btn", "对此项留批注");
    fbtn.type = "button";
    fbtn.addEventListener("click", () => openFeedbackModal(rec.id || id, "", true));
    actions.appendChild(fbtn);
    body.appendChild(actions);

    if (kind === "verify") {
      renderKvSummary(body, [
        ["Runner", rec.runner],
        ["Source", rec.source],
        ["Env", rec.env],
        ["Branch", rec.branch],
        ["Candidate", rec.candidate ? String(rec.candidate).slice(0, 16) : ""],
        ["Executed", shortTime(rec.executed)],
      ]);
      if (rec.passed && typeof rec.passed === "object" && Object.keys(rec.passed).length) {
        const psec = el("div", "drawer-sec");
        psec.appendChild(el("div", "drawer-sec-label", "通过统计 · Passed"));
        const prow = el("div", "chip-row");
        Object.entries(rec.passed).forEach(([k, v]) => {
          prow.appendChild(el("span", "badge b-done", k + ": " + v));
        });
        psec.appendChild(prow);
        body.appendChild(psec);
      }
      if (rec.results && typeof rec.results === "object" && Object.keys(rec.results).length) {
        const rsec = el("div", "drawer-sec");
        rsec.appendChild(el("div", "drawer-sec-label", "用例结果 · Results"));
        const rlist = el("div", "ann-list");
        Object.entries(rec.results).forEach(([cref, val]) => {
          const item = el("div", "ann-item");
          const top = el("div", "ann-head");
          top.appendChild(makeRefChip(cref, cref, true));
          const st = (val && typeof val === "object" && val.status) ? val.status : "done";
          top.appendChild(el("span", badgeClassFor(st), st));
          item.appendChild(top);
          if (val && typeof val === "object" && val.summary) {
            item.appendChild(el("div", "hint-note", val.summary));
          }
          rlist.appendChild(item);
        });
        rsec.appendChild(rlist);
        body.appendChild(rsec);
      }
    }

    if (kind === "case" && rec.rules && typeof rec.rules === "object") {
      renderKvSummary(body, Object.entries(rec.rules).map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : v]));
    }

    const addRelationChips = (label, entries) => {
      if (!Array.isArray(entries) || !entries.length) return;
      const sec = el("div", "drawer-sec");
      sec.appendChild(el("div", "drawer-sec-label", label));
      const row = el("div", "chip-row");
      entries.forEach((entry) => {
        const refId = typeof entry === "string" ? entry : (entry && entry.id);
        if (!refId) return;
        const suffix = typeof entry === "object" && entry && entry.status ? (" · " + entry.status) : "";
        row.appendChild(makeRefChip(refId, refId + suffix, true));
      });
      if (row.firstChild) {
        sec.appendChild(row);
        body.appendChild(sec);
      }
    };

    if (kind === "plan") {
      if (rec.dag_summary && Array.isArray(rec.dag_summary.nodes) && rec.dag_summary.nodes.length) {
        renderPlanProgressChain(body, rec.dag_summary);
      }
      if (rec.body) {
        const sec = el("div", "drawer-sec");
        sec.appendChild(el("div", "drawer-sec-label", "方案正文（划选文字可快速批注）"));
        renderSafeMarkdown(sec, rec.body, true);
        body.appendChild(sec);
      }
      if (rec.reason) {
        const sec = el("div", "drawer-sec");
        sec.appendChild(el("div", "drawer-sec-label", "说明 / 原因"));
        renderSafeMarkdown(sec, rec.reason, true);
        body.appendChild(sec);
      }
      const annSec = el("div", "drawer-sec");
      annSec.id = "drawerAnnotations";
      renderDrawerAnnotations(annSec, (fbData && fbData.ok && Array.isArray(fbData.items)) ? fbData.items : []);
      body.appendChild(annSec);

      addRelationChips("关联记录", rec.links);
      const chainTaskIds = new Set(
        ((rec.dag_summary && Array.isArray(rec.dag_summary.nodes)) ? rec.dag_summary.nodes : []).map((n) => n.id)
      );
      const nonChainRefs = Array.isArray(rec.referenced_by)
        ? rec.referenced_by.filter((r) => !(r && chainTaskIds.has(r.id)))
        : [];
      addRelationChips("其他引用", nonChainRefs);
      return;
    }

    if (kind === "verify" && rec.task) addRelationChips("所属任务", [rec.task]);
    addRelationChips("前置依赖", rec.depends_on);
    addRelationChips("阻塞上游", rec.blocked_by);
    addRelationChips("下游任务", rec.dependents);
    addRelationChips("关联记录", rec.links);
    addRelationChips("被引用", rec.referenced_by);

    if (rec.acceptance) {
      const sec = el("div", "drawer-sec");
      sec.appendChild(el("div", "drawer-sec-label", "验收条件"));
      renderSafeMarkdown(sec, rec.acceptance, true);
      body.appendChild(sec);
    }
    if (rec.conclusion) {
      const sec = el("div", "drawer-sec");
      sec.appendChild(el("div", "drawer-sec-label", "交付结论"));
      renderSafeMarkdown(sec, rec.conclusion, true);
      body.appendChild(sec);
    }
    if (rec.reason) {
      const sec = el("div", "drawer-sec");
      sec.appendChild(el("div", "drawer-sec-label", "说明 / 原因"));
      renderSafeMarkdown(sec, rec.reason, true);
      body.appendChild(sec);
    }

    if (kind === "issue" && Array.isArray(rec.observations) && rec.observations.length) {
      const sec = el("div", "drawer-sec");
      const ohead = el("div", "chip-row");
      ohead.appendChild(el("span", "drawer-sec-label", "观测记录 · Observations"));
      ohead.appendChild(el("span", "badge b-neutral", String(rec.observations_total || rec.observations.length)));
      sec.appendChild(ohead);
      const olist = el("div", "ann-list");
      rec.observations.forEach((obs) => {
        const card = el("div", "ann-item");
        const top = el("div", "ann-head");
        top.appendChild(el("span", "ann-title", (obs && (obs.env || obs.source || "observation")) || "observation"));
        if (obs && (obs.at || obs.time)) top.appendChild(el("span", "ann-time", shortTime(obs.at || obs.time)));
        card.appendChild(top);
        const summary = obs && (obs.summary || obs.note || obs.message);
        if (summary) card.appendChild(el("div", "ann-body", summary));
        olist.appendChild(card);
      });
      sec.appendChild(olist);
      body.appendChild(sec);
    }

    const annSec = el("div", "drawer-sec");
    annSec.id = "drawerAnnotations";
    renderDrawerAnnotations(annSec, (fbData && fbData.ok && Array.isArray(fbData.items)) ? fbData.items : []);
    body.appendChild(annSec);

    if (rec.body) {
      const sec = el("div", "drawer-sec");
      sec.appendChild(el("div", "drawer-sec-label", "正文（划选文字可快速批注）"));
      renderSafeMarkdown(sec, rec.body, true);
      body.appendChild(sec);
    }
  }

  function formatBlockedLabels(blockedBy, nodeIndexById) {
    if (!Array.isArray(blockedBy) || !blockedBy.length) return [];
    const labels = [];
    const pushUnique = (lbl) => {
      if (lbl && !labels.includes(lbl)) labels.push(lbl);
    };
    blockedBy.forEach((b) => {
      if (!b || typeof b !== "object") return;
      if (b.reason === "plan_unconfirmed") {
        pushUnique("等方案确认");
      } else if (b.reason === "upstream_cancelled") {
        pushUnique("上游已取消");
      } else if (b.reason === "missing_dependency") {
        pushUnique("缺前置依赖");
      } else {
        const title = String(b.title || "").trim();
        const m = title.match(/^(T\d+)\b/i);
        if (m) {
          pushUnique("等 " + m[1].toUpperCase());
        } else if (nodeIndexById && nodeIndexById.has(b.id)) {
          pushUnique("等 #" + nodeIndexById.get(b.id));
        } else if (b.id) {
          pushUnique("等 " + b.id);
        }
      }
    });
    return labels;
  }

  function renderPlanProgressChain(container, ds) {
    if (!ds || !Array.isArray(ds.nodes) || !ds.nodes.length) return;
    const nodes = ds.nodes;
    const nodeIndexById = new Map();
    nodes.forEach((n, idx) => { if (n && n.id) nodeIndexById.set(n.id, idx + 1); });

    let doneCnt = 0;
    let readyCnt = 0;
    let blockedCnt = 0;
    let stalledCnt = 0;
    nodes.forEach((n) => {
      const st = n.dag_state || n.status || "";
      if (st === "done") doneCnt += 1;
      else if (st === "ready") readyCnt += 1;
      else if (st === "stalled") stalledCnt += 1;
      else if (st === "blocked") blockedCnt += 1;
    });
    const total = nodes.length;
    const pct = total > 0 ? Math.round((doneCnt / total) * 100) : 0;

    const card = el("div", "chain-card");
    const head = el("div", "chain-head");
    head.appendChild(el("span", "drawer-sec-label", "任务进度链"));
    const parts = [doneCnt + "/" + total + " 已完成"];
    if (readyCnt > 0) parts.push(readyCnt + " 就绪");
    if (blockedCnt > 0) parts.push(blockedCnt + " 等待");
    if (stalledCnt > 0) parts.push(stalledCnt + " 停滞");
    head.appendChild(el("span", "chain-summary", parts.join(" · ")));
    card.appendChild(head);

    const pWrap = el("div", "chain-progress-wrap");
    const pTrack = el("div", "chain-progress-track");
    const pFill = el("div", "chain-progress-fill");
    pFill.style.width = pct + "%";
    pTrack.appendChild(pFill);
    pWrap.appendChild(pTrack);
    card.appendChild(pWrap);

    const list = el("div", "chain-list");
    nodes.forEach((n) => {
      const st = n.dag_state || n.status || "blocked";
      const item = el("button", "chain-item state-" + st);
      item.type = "button";
      item.addEventListener("click", () => openDetail("task", n.id, { pushHistory: true }));

      let iconChar = "○";
      let iconCls = "chain-icon ic-blocked";
      if (st === "done") { iconChar = "✓"; iconCls = "chain-icon ic-done"; }
      else if (st === "ready") { iconChar = "●"; iconCls = "chain-icon ic-ready"; }
      else if (st === "stalled") { iconChar = "●"; iconCls = "chain-icon ic-stalled"; }
      else if (st === "cancelled") { iconChar = "×"; iconCls = "chain-icon ic-cancelled"; }
      item.appendChild(el("span", iconCls, iconChar));

      const main = el("div", "chain-main");
      main.appendChild(el("div", "chain-title", n.title || n.id));
      main.appendChild(el("div", "chain-sub", n.id));
      item.appendChild(main);

      const meta = el("div", "chain-meta");
      if (st === "done") {
        meta.appendChild(el("span", "badge b-done", "已完成"));
      } else if (st === "ready") {
        meta.appendChild(el("span", "badge b-ready", "当前可执行"));
      } else if (st === "stalled") {
        const sLbl = Array.isArray(n.stall_reasons) && n.stall_reasons.length ? n.stall_reasons.join(", ") : "已阻塞";
        meta.appendChild(el("span", "badge b-bad", sLbl));
      } else if (st === "cancelled") {
        meta.appendChild(el("span", "badge b-neutral", "已取消"));
      } else {
        const waitLabels = formatBlockedLabels(n.blocked_by, nodeIndexById);
        if (waitLabels.length) {
          waitLabels.slice(0, 2).forEach((lbl) => meta.appendChild(el("span", "badge b-neutral", lbl)));
        } else {
          meta.appendChild(el("span", "badge b-neutral", "等待前置"));
        }
      }
      item.appendChild(meta);
      list.appendChild(item);
    });
    card.appendChild(list);
    container.appendChild(card);
  }

  function getStandaloneTasks(data) {
    const dag = (data && data.dag) || {};
    const isStandalone = (t) => t && (!Array.isArray(t.plan_ids) || t.plan_ids.length === 0);
    const stalledIds = new Set((dag.stalled_tasks || []).map((t) => t.id));
    const ready = (dag.ready_tasks || []).filter(isStandalone);
    const blocked = (dag.blocked_tasks || []).filter((t) => isStandalone(t) && !stalledIds.has(t.id));
    return { ready, blocked, total: ready.length + blocked.length };
  }

  function applyViewFilter() {
    const isAll = currentView === "all";
    const isPlans = currentView === "plans";
    const isTasks = currentView === "tasks";
    const isIdeas = currentView === "ideas";
    const isIssues = currentView === "issues";
    const isFb = currentView === "feedback";

    $("secSummary").classList.toggle("hidden", !isAll);
    $("secPlans").classList.toggle("hidden", !(isAll || isPlans));
    $("secIdeas").classList.toggle("hidden", !isIdeas);
    $("secIssues").classList.toggle("hidden", !isIssues);
    $("secFeedback").classList.toggle("hidden", !isFb);

    if (!isAll) {
      $("secAttention").classList.add("hidden");
      $("secDraftPlans").classList.add("hidden");
      $("secTasks").classList.toggle("hidden", !isTasks);
    } else if (lastOverviewData) {
      const att = lastOverviewData.attention || {};
      const attTotal = (att.stalled_tasks || []).length + (att.pending_signoff || []).length;
      $("secAttention").classList.toggle("hidden", attTotal === 0);
      const standalone = getStandaloneTasks(lastOverviewData);
      $("secTasks").classList.toggle("hidden", standalone.total === 0);
      const draftCount = (lastOverviewData.plans || []).filter((p) => p.status === "draft").length;
      $("secDraftPlans").classList.toggle("hidden", draftCount === 0);
    } else {
      $("secTasks").classList.add("hidden");
      $("secDraftPlans").classList.add("hidden");
    }

    document.querySelectorAll('[data-view]').forEach((btn) => {
      btn.classList.toggle("active", btn.getAttribute("data-view") === currentView);
    });

    if (lastOverviewData && (isAll || isPlans)) {
      renderPlansSection(lastOverviewData);
    }
    if (lastOverviewData && isAll) {
      renderDraftPlansSection(lastOverviewData);
    }
    if (lastOverviewData && (isAll || isTasks)) {
      renderTasksSection(lastOverviewData);
    }
  }

  function makePlanConfirmButton(p) {
    const cbtn = el("button", "btn btn-sm draft-confirm-btn", "确认方案");
    cbtn.type = "button";
    cbtn.addEventListener("click", async (ev) => {
      ev.stopPropagation();
      cbtn.disabled = true;
      const res = await apiPost("/api/action/plan-confirm", { work: currentWork, id: p.id, rev: p.rev });
      cbtn.disabled = false;
      toast(res.ok ? "已确认方案 " + p.id : ((res.error && res.error.message) || "确认失败"));
      if (res.ok) loadOverview();
    });
    return cbtn;
  }

  function renderPlanCard(p, showConfirmBtn) {
    const isDraft = p.status === "draft";
    const grp = el("div", "plan-group" + (isDraft ? " is-draft" : ""));
    makeRowClickable(grp, () => openDetail("plan", p.id));

    const head = el("div", "plan-head");
    head.appendChild(el("span", isDraft ? "dot dot-muted" : dotClassFor(p.status)));
    head.appendChild(el("span", "row-id", p.id));
    head.appendChild(el("span", "plan-title", p.title || p.id));
    const meta = el("div", "row-meta");
    if (isDraft && p.dag_progress && p.dag_progress.total > 0) {
      const unlockCnt = Math.max(0, (p.dag_progress.total || 0) - (p.dag_progress.done || 0));
      if (unlockCnt > 0) meta.appendChild(el("span", "draft-meta-note", unlockCnt + " 项任务待解锁"));
    }
    if (p.version && !isDraft) meta.appendChild(el("span", "badge b-neutral", "v" + p.version));
    meta.appendChild(el("span", isDraft ? "badge b-neutral" : badgeClassFor(p.status), isDraft ? "草稿" : (p.status || "plan")));
    if (showConfirmBtn && isDraft && p.rev) {
      meta.appendChild(makePlanConfirmButton(p));
    }
    head.appendChild(meta);
    grp.appendChild(head);

    if (!isDraft && p.dag_progress && p.dag_progress.total > 0) {
      const prog = p.dag_progress;
      const total = Number(prog.total || 0);
      const done = Number(prog.done || 0);
      const pct = total > 0 ? Math.round((done / total) * 100) : 0;

      const pRow = el("div", "plan-progress");
      const track = el("div", "plan-progress-track");
      const fill = el("div", "plan-progress-fill");
      fill.style.width = pct + "%";
      track.appendChild(fill);
      pRow.appendChild(track);
      pRow.appendChild(el("span", "plan-progress-text num", done + "/" + total + " 已完成"));

      if (prog.stalled > 0) {
        pRow.appendChild(el("span", "badge b-bad", prog.stalled + " 停滞"));
      }
      if (prog.current && prog.current.id) {
        const focus = el("span", "plan-focus-pill");
        focus.appendChild(el("span", "dot dot-ready"));
        focus.appendChild(el("span", "plan-focus-text", "当前：" + (prog.current.title || prog.current.id)));
        pRow.appendChild(focus);
      } else if (done >= total) {
        pRow.appendChild(el("span", "badge b-done", "全部完成"));
      } else if (prog.blocked > 0) {
        pRow.appendChild(el("span", "badge b-neutral", prog.blocked + " 项排队"));
      }
      grp.appendChild(pRow);
    }
    return grp;
  }

  function renderDraftPlansSection(data) {
    const plans = Array.isArray(data.plans) ? data.plans : [];
    const draftPlans = plans.filter((p) => p.status === "draft");
    const sec = $("secDraftPlans");
    const box = $("listDraftPlans");
    clear(box);
    if (currentView !== "all" || !draftPlans.length) {
      sec.classList.add("hidden");
      return;
    }
    sec.classList.remove("hidden");
    $("cntDraftPlans").textContent = String(draftPlans.length);
    draftPlans.forEach((p) => {
      const row = el("div", "row draft-row");
      makeRowClickable(row, () => openDetail("plan", p.id));
      row.appendChild(el("span", "dot dot-muted"));
      row.appendChild(el("span", "row-id", p.id));
      row.appendChild(el("span", "row-title", p.title || p.id));
      const meta = el("div", "row-meta");
      if (p.dag_progress && p.dag_progress.total > 0) {
        const unlockCnt = Math.max(0, (p.dag_progress.total || 0) - (p.dag_progress.done || 0));
        if (unlockCnt > 0) meta.appendChild(el("span", "draft-meta-note", unlockCnt + " 项任务待解锁"));
      }
      meta.appendChild(el("span", "badge b-neutral", "草稿"));
      if (p.rev) {
        meta.appendChild(makePlanConfirmButton(p));
      }
      row.appendChild(meta);
      box.appendChild(row);
    });
  }

  function renderPlansSection(data) {
    const plans = Array.isArray(data.plans) ? data.plans : [];
    const confirmedPlans = plans.filter((p) => p.status === "confirmed");
    const draftPlans = plans.filter((p) => p.status === "draft");
    const otherPlans = plans.filter((p) => p.status !== "confirmed" && p.status !== "draft");
    const planBox = $("listPlans");
    clear(planBox);

    const allPlansBtn = $("btnAllPlans");
    if (currentView === "plans") {
      if (allPlansBtn) allPlansBtn.classList.add("hidden");
      $("secPlansTitle").textContent = "全部方案（已确认 + 草稿）";
      $("cntPlans").textContent = String(plans.length);
      if (!plans.length) {
        const emptyWrap = el("div", "surface");
        emptyWrap.appendChild(el("div", "empty-note", "当前 Work 暂无活跃方案。"));
        planBox.appendChild(emptyWrap);
        return;
      }
      if (confirmedPlans.length) {
        if (draftPlans.length) planBox.appendChild(el("div", "plans-subhead", "正在推进 · " + confirmedPlans.length));
        confirmedPlans.forEach((p) => planBox.appendChild(renderPlanCard(p, false)));
      }
      if (draftPlans.length) {
        if (confirmedPlans.length) planBox.appendChild(el("div", "plans-subhead", "待确认草稿 · " + draftPlans.length));
        draftPlans.forEach((p) => planBox.appendChild(renderPlanCard(p, true)));
      }
      if (otherPlans.length) {
        otherPlans.forEach((p) => planBox.appendChild(renderPlanCard(p, false)));
      }
      return;
    }

    // Overview ("all"): hero confirmed plans with progress bar + focus task
    $("secPlansTitle").textContent = "正在推进 · 活跃主线方案";
    $("cntPlans").textContent = String(confirmedPlans.length);
    if (!confirmedPlans.length) {
      const emptyWrap = el("div", "surface");
      emptyWrap.appendChild(el("div", "empty-note", "当前暂无已确认的主线方案。"));
      planBox.appendChild(emptyWrap);
    } else {
      confirmedPlans.forEach((p) => planBox.appendChild(renderPlanCard(p, false)));
    }
    if (allPlansBtn) {
      if (draftPlans.length) {
        allPlansBtn.textContent = "全部方案 (" + plans.length + ") →";
        allPlansBtn.classList.remove("hidden");
      } else {
        allPlansBtn.classList.add("hidden");
      }
    }
  }

  function renderSummaryGrid(data) {
    const grid = $("summaryGrid");
    if (!grid) return;
    clear(grid);

    const plans = Array.isArray(data.plans) ? data.plans : [];
    const confirmedCount = plans.filter((p) => p.status === "confirmed").length;
    const draftCount = plans.filter((p) => p.status === "draft").length;
    const dag = data.dag || {};
    const readyCount = (dag.ready_tasks || []).length;
    const blockedCount = (dag.blocked_tasks || []).length;
    const stalledCount = (dag.stalled_tasks || []).length;
    const doneCount = (data.done_tasks || []).length;
    const ideaCount = Number(data.idea_count || 0);
    const issueCount = Number(data.issue_count || 0);
    const fbCount = Number(data.open_feedback_count || 0);

    const cards = [
      {
        label: "方案",
        value: plans.length,
        sub: confirmedCount + " 活跃 · " + draftCount + " 草稿",
        dot: confirmedCount ? "dot dot-done" : "dot dot-muted",
        view: "plans",
      },
      {
        label: "当前可执行",
        value: readyCount,
        sub: blockedCount + " 排队 · " + doneCount + " 已完成",
        dot: readyCount ? "dot dot-ready" : (stalledCount ? "dot dot-bad" : "dot dot-muted"),
        view: "tasks",
      },
      {
        label: "想法",
        value: ideaCount,
        sub: "灵感与备选",
        dot: ideaCount ? "dot dot-ready" : "dot dot-muted",
        view: "ideas",
      },
      {
        label: "问题",
        value: issueCount,
        sub: "异常与追踪",
        dot: issueCount ? "dot dot-bad" : "dot dot-muted",
        view: "issues",
      },
      {
        label: "待处理批注",
        value: fbCount,
        sub: "未归档反馈",
        dot: fbCount ? "dot dot-warn" : "dot dot-muted",
        view: "feedback",
      },
    ];

    cards.forEach((c) => {
      const btn = el("button", "summary-card");
      btn.type = "button";
      const top = el("div", "summary-card-top");
      top.appendChild(el("span", c.dot));
      top.appendChild(el("span", "summary-label", c.label));
      btn.appendChild(top);
      btn.appendChild(el("div", "summary-val", String(c.value)));
      btn.appendChild(el("div", "summary-sub", c.sub));
      btn.addEventListener("click", () => switchView(c.view));
      grid.appendChild(btn);
    });
  }

  function renderTasksSection(data) {
    const dag = data.dag || {};
    const ready = dag.ready_tasks || [];
    const blocked = dag.blocked_tasks || [];
    const stalled = dag.stalled_tasks || [];
    const done = data.done_tasks || [];
    const taskBox = $("listTasks");
    clear(taskBox);

    const isOverview = currentView === "all";
    const allTasksBtn = $("btnAllTasks");

    const appendTaskGroup = (label, items, stateKey) => {
      if (!items.length) return;
      taskBox.appendChild(el("div", "subhead", label + " · " + items.length));
      items.forEach((t) => {
        const row = el("div", "row");
        makeRowClickable(row, () => openDetail("task", t.id));
        const rowDot = stateKey === "blocked" ? "dot dot-muted" : dotClassFor(stateKey);
        row.appendChild(el("span", rowDot));
        row.appendChild(el("span", "row-id", t.id));
        row.appendChild(el("span", "row-title", t.title || t.id));
        const meta = el("div", "row-meta");
        if (stateKey === "stalled") {
          const reasonText = Array.isArray(t.stall_reasons) && t.stall_reasons.length ? t.stall_reasons.join(", ") : "已阻塞";
          meta.appendChild(el("span", "badge b-bad", reasonText));
        } else if (stateKey === "blocked") {
          const waitLabels = formatBlockedLabels(t.blocked_by, null);
          if (waitLabels.length) {
            waitLabels.slice(0, 2).forEach((lbl) => meta.appendChild(el("span", "badge b-neutral", lbl)));
          } else {
            meta.appendChild(el("span", "badge b-neutral", "等待前置"));
          }
        } else if (stateKey === "ready") {
          if (t.status && t.status !== "active" && t.status !== "done") {
            meta.appendChild(el("span", "badge b-warn", t.status));
          }
          meta.appendChild(el("span", "badge b-ready", "当前可执行"));
        } else if (stateKey === "done") {
          meta.appendChild(el("span", "badge b-done", "已完成"));
        }
        row.appendChild(meta);
        taskBox.appendChild(row);
      });
    };

    if (isOverview) {
      const standalone = getStandaloneTasks(data);
      if (standalone.total === 0) {
        $("secTasks").classList.add("hidden");
        return;
      }
      $("secTasks").classList.remove("hidden");
      $("secTasksTitle").textContent = "独立任务";
      $("cntTasks").textContent = String(standalone.total);
      if (allTasksBtn) {
        const allTotal = ready.length + blocked.length + done.length;
        if (allTotal > standalone.total) {
          allTasksBtn.textContent = "全部任务 (" + allTotal + ") →";
          allTasksBtn.classList.remove("hidden");
        } else {
          allTasksBtn.classList.add("hidden");
        }
      }
      appendTaskGroup("当前可执行", standalone.ready, "ready");
      appendTaskGroup("等待前置", standalone.blocked, "blocked");
      return;
    }

    const stalledIds = new Set(stalled.map((t) => t.id));
    const blockedOnly = blocked.filter((t) => !stalledIds.has(t.id));
    const allTotal = stalled.length + ready.length + blockedOnly.length + done.length;

    $("secTasksTitle").textContent = "全部任务队列";
    $("cntTasks").textContent = String(allTotal);
    if (allTasksBtn) allTasksBtn.classList.add("hidden");

    appendTaskGroup("阻塞停滞", stalled, "stalled");
    appendTaskGroup("当前可执行", ready, "ready");
    appendTaskGroup("等待前置", blockedOnly, "blocked");
    appendTaskGroup("已完成", done, "done");
    if (!taskBox.firstChild) {
      taskBox.appendChild(el("div", "empty-note", "当前 Work 暂无活跃或已完成任务。"));
    }
  }

  async function loadSimpleRecordsView(kind) {
    if (!currentWork) return;
    const isIdea = kind === "idea";
    const box = $(isIdea ? "listIdeas" : "listIssues");
    const cnt = $(isIdea ? "cntIdeas" : "cntIssues");
    clear(box);
    box.appendChild(el("div", "empty-note", "加载中..."));
    const data = await apiGet("/api/records?work=" + encodeURIComponent(currentWork) + "&kind=" + encodeURIComponent(kind));
    clear(box);
    if (!data.ok) {
      cnt.textContent = "0";
      box.appendChild(el("div", "empty-note", (data.error && data.error.message) || "加载失败"));
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    cnt.textContent = String(items.length);
    if (!items.length) {
      box.appendChild(el("div", "empty-note", isIdea ? "当前工作空间暂无想法记录。" : "当前工作空间暂无问题记录。"));
      return;
    }
    items.forEach((item) => {
      const row = el("div", "row");
      makeRowClickable(row, () => openDetail(kind, item.id));
      row.appendChild(el("span", dotClassFor(item.status)));
      row.appendChild(el("span", "row-id", item.id));
      row.appendChild(el("span", "row-title", item.title || item.id));
      const meta = el("div", "row-meta");
      if (item.priority) meta.appendChild(el("span", "badge b-warn", item.priority));
      if (Array.isArray(item.repos) && item.repos.length) {
        meta.appendChild(el("span", "badge b-neutral", item.repos.join(",")));
      }
      meta.appendChild(el("span", badgeClassFor(item.status), item.status || kind));
      if (item.updated) meta.appendChild(el("span", "ann-time", shortTime(item.updated)));
      row.appendChild(meta);
      box.appendChild(row);
    });
  }

  function updateFeedbackFilterUi() {
    const isOpen = currentFeedbackStatus === "open";
    $("fbFilterOpen").classList.toggle("active", isOpen);
    $("fbFilterOpen").setAttribute("aria-selected", isOpen ? "true" : "false");
    $("fbFilterAll").classList.toggle("active", !isOpen);
    $("fbFilterAll").setAttribute("aria-selected", !isOpen ? "true" : "false");
  }

  async function loadFeedbackView() {
    if (!currentWork) return;
    updateFeedbackFilterUi();
    const box = $("listFeedback");
    clear(box);
    box.appendChild(el("div", "empty-note", "加载中..."));
    const data = await apiGet("/api/feedback?work=" + encodeURIComponent(currentWork)
                              + "&status=" + encodeURIComponent(currentFeedbackStatus));
    clear(box);
    if (!data.ok) {
      box.appendChild(el("div", "empty-note", (data.error && data.error.message) || "加载批注失败"));
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    $("cntFeedback").textContent = String(items.length);
    if (!items.length) {
      box.appendChild(el("div", "empty-note", currentFeedbackStatus === "open"
        ? "当前 Work 暂无待处理批注。"
        : "当前 Work 暂无批注记录，点击左下角或划选详情正文即可添加。"));
      return;
    }
    items.forEach((fb) => {
      const row = el("div", "fb-row");
      const top = el("div", "fb-row-top");
      const left = el("div", "fb-row-left");
      left.appendChild(el("span", fb.status === "open" ? "dot dot-warn" : "dot dot-muted"));
      left.appendChild(el("span", "row-id", fb.id));
      left.appendChild(el("span", "row-title", fb.title || fb.id));
      top.appendChild(left);
      const meta = el("div", "row-meta");
      meta.appendChild(el("span", fb.status === "open" ? "badge b-warn" : "badge b-neutral", fb.status || "open"));
      if (fb.updated) meta.appendChild(el("span", "ann-time", shortTime(fb.updated)));
      if (fb.status === "open") {
        const abtn = el("button", "btn btn-quiet btn-sm", "归档");
        abtn.type = "button";
        abtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          archiveFeedbackItem(fb.id, abtn);
        });
        meta.appendChild(abtn);
      }
      top.appendChild(meta);
      row.appendChild(top);
      if (Array.isArray(fb.links) && fb.links.length) {
        const lrow = el("div", "chip-row");
        fb.links.forEach((lnk) => lrow.appendChild(makeRefChip(lnk, lnk, false)));
        row.appendChild(lrow);
      }
      if (fb.body) renderAnnotationBody(row, fb.body);
      box.appendChild(row);
    });
  }

  function switchView(nextView) {
    currentView = nextView || "all";
    applyViewFilter();
    if (currentView === "feedback") {
      loadFeedbackView();
    } else if (currentView === "ideas") {
      loadSimpleRecordsView("idea");
    } else if (currentView === "issues") {
      loadSimpleRecordsView("issue");
    } else {
      loadOverview();
    }
  }

  function renderWorkNav() {
    const nav = $("workNav");
    clear(nav);
    worksList.forEach((w) => {
      const btn = el("button", "nav-item" + (w.name === currentWork ? " active" : ""));
      btn.type = "button";
      btn.appendChild(el("span", "", w.name));
      btn.appendChild(el("span", "pack-pill", w.pack || "coding"));
      btn.addEventListener("click", () => {
        if (currentWork === w.name) return;
        currentWork = w.name;
        closeDrawer();
        renderWorkNav();
        loadOverview();
        if (currentView === "feedback") loadFeedbackView();
        else if (currentView === "ideas") loadSimpleRecordsView("idea");
        else if (currentView === "issues") loadSimpleRecordsView("issue");
      });
      nav.appendChild(btn);
    });
    const curObj = worksList.find((w) => w.name === currentWork);
    $("workHeading").textContent = currentWork || "-";
    $("workPack").textContent = (curObj && curObj.pack) || "coding";
  }

  function renderOverview(data) {
    lastOverviewData = data;
    const esc = Boolean(data.escalation_needed);
    $("healthDot").className = "health-dot" + (esc ? " bad" : "");
    $("healthDot").title = esc ? "存在阻塞/急刹项需处理" : "运行正常";
    $("navFbCount").textContent = String(data.open_feedback_count || 0);
    $("navIdeasCount").textContent = String(data.idea_count || 0);
    $("navIssuesCount").textContent = String(data.issue_count || 0);

    const dag = data.dag || {};
    const ready = dag.ready_tasks || [];
    const blocked = dag.blocked_tasks || [];
    const stalled = dag.stalled_tasks || [];
    const att = data.attention || {};
    const pendingSignoff = att.pending_signoff || [];
    const plans = data.plans || [];
    const draftCount = plans.filter((p) => p.status === "draft").length;
    const done = data.done_tasks || [];

    const strip = $("statsStrip");
    clear(strip);
    const addStat = (dotCls, text) => {
      const chip = el("span", "stat-chip");
      chip.appendChild(el("span", dotCls));
      chip.appendChild(el("span", "num", text));
      strip.appendChild(chip);
    };
    if (esc) addStat("dot dot-bad", stalled.length + " 停滞");
    if (pendingSignoff.length) addStat("dot dot-ready", pendingSignoff.length + " 待签收");
    addStat("dot dot-ready", ready.length + " 可执行");
    if (blocked.length) addStat("dot dot-muted", blocked.length + " 排队");
    if (draftCount) addStat("dot dot-muted", draftCount + " 草稿");
    addStat("dot dot-done", plans.length + " 方案 · " + done.length + " 完成");

    // 0. Overview summary metric cards
    renderSummaryGrid(data);

    // 1. Attention section: ONLY true alarms (stalled_tasks + pending_signoff)
    const attTotal = stalled.length + pendingSignoff.length;
    const secAtt = $("secAttention");
    const attBox = $("listAttention");
    clear(attBox);
    if (attTotal === 0) {
      secAtt.classList.add("hidden");
    } else {
      secAtt.classList.remove("hidden");
      $("cntAttention").textContent = String(attTotal);
      $("attDot").className = esc ? "dot dot-bad" : "dot dot-ready";
      attBox.className = "surface att" + (esc ? " esc" : "");

      if (stalled.length) {
        attBox.appendChild(el("div", "subhead", "阻塞停滞 · " + stalled.length));
        stalled.forEach((t) => {
          const row = el("div", "row");
          makeRowClickable(row, () => openDetail("task", t.id));
          row.appendChild(el("span", "dot dot-bad"));
          row.appendChild(el("span", "row-id", t.id));
          row.appendChild(el("span", "row-title", t.title || t.id));
          const meta = el("div", "row-meta");
          meta.appendChild(el("span", "badge b-bad", (t.stall_reasons || []).join(", ") || "stalled"));
          if (t.impacted_downstream_count) {
            meta.appendChild(el("span", "badge b-warn", "波及 " + t.impacted_downstream_count));
          }
          row.appendChild(meta);
          attBox.appendChild(row);
        });
      }

      if (pendingSignoff.length) {
        attBox.appendChild(el("div", "subhead", "待人工签收 · " + pendingSignoff.length));
        pendingSignoff.forEach((t) => {
          const row = el("div", "row");
          makeRowClickable(row, () => openDetail("task", t.id));
          row.appendChild(el("span", "dot dot-ready"));
          row.appendChild(el("span", "row-id", t.id));
          row.appendChild(el("span", "row-title", t.title || t.id));
          const meta = el("div", "row-meta");
          meta.appendChild(el("span", "badge b-ready", t.status || "reviewing"));
          meta.appendChild(el("span", "badge b-neutral", "查看证据"));
          row.appendChild(meta);
          attBox.appendChild(row);
        });
      }
    }

    // 2. Hero confirmed plans (overview) or all plans (Plans tab)
    renderPlansSection(data);

    // 3. Standalone tasks (conditional on overview) or full ascending task queue (Tasks tab)
    renderTasksSection(data);

    // 4. Restrained draft plans below hero plans (overview only)
    renderDraftPlansSection(data);

    applyViewFilter();
  }

  async function loadOverview() {
    if (!currentWork) return;
    const data = await apiGet("/api/overview?work=" + encodeURIComponent(currentWork));
    if (!data.ok) {
      toast((data.error && data.error.message) || "加载失败");
      return;
    }
    renderOverview(data);
  }

  async function init() {
    $("refreshBtn").addEventListener("click", () => {
      loadOverview();
      if (currentView === "feedback") loadFeedbackView();
      else if (currentView === "ideas") loadSimpleRecordsView("idea");
      else if (currentView === "issues") loadSimpleRecordsView("issue");
    });
    $("openFbBtn").addEventListener("click", () => openFeedbackModal("", "", false));
    $("topFbBtn").addEventListener("click", () => openFeedbackModal("", "", false));
    $("fbClearQuote").addEventListener("click", () => setModalQuote(""));
    $("selBubble").addEventListener("mousedown", (ev) => ev.preventDefault());
    $("selBubble").addEventListener("click", () => {
      const targetId = openDrawerTarget ? openDrawerTarget.id : "";
      const q = pendingSelectionText;
      openFeedbackModal(targetId, q, Boolean(targetId));
    });
    $("drawerBody").addEventListener("mouseup", () => setTimeout(handleDrawerSelection, 0));
    $("drawerBody").addEventListener("keyup", () => setTimeout(handleDrawerSelection, 0));
    $("drawerBody").addEventListener("scroll", hideSelectionBubble);
    $("drawerBack").addEventListener("click", () => {
      if (!drawerHistory.length) return;
      const prev = drawerHistory.pop();
      updateDrawerBackButton();
      openDetail(prev.kind, prev.id, { version: prev.version, isBack: true });
    });
    $("drawerClose").addEventListener("click", closeDrawer);
    $("drawerMask").addEventListener("click", (ev) => { if (ev.target === $("drawerMask")) closeDrawer(); });
    $("fbModalClose").addEventListener("click", closeFeedbackModal);
    $("fbCancelBtn").addEventListener("click", closeFeedbackModal);
    $("fbModalMask").addEventListener("click", (ev) => { if (ev.target === $("fbModalMask")) closeFeedbackModal(); });
    $("fbFilterOpen").addEventListener("click", () => {
      if (currentFeedbackStatus === "open") return;
      currentFeedbackStatus = "open";
      loadFeedbackView();
    });
    $("fbFilterAll").addEventListener("click", () => {
      if (currentFeedbackStatus === "all") return;
      currentFeedbackStatus = "all";
      loadFeedbackView();
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        hideSelectionBubble();
        closeFeedbackModal();
        closeDrawer();
      }
    });
    document.querySelectorAll('[data-view]').forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.getAttribute("data-view") || "all"));
    });
    if ($("btnAllPlans")) {
      $("btnAllPlans").addEventListener("click", () => switchView("plans"));
    }
    if ($("btnAllTasks")) {
      $("btnAllTasks").addEventListener("click", () => switchView("tasks"));
    }
    $("fbForm").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const userBody = $("fbBody").value.trim();
      let mergedBody = userBody;
      if (pendingQuote) {
        const quotedLines = pendingQuote.split("\n").map((l) => "> " + l).join("\n");
        mergedBody = userBody ? (quotedLines + "\n\n" + userBody) : quotedLines;
      }
      const res = await apiPost("/api/action/feedback", {
        work: currentWork,
        title: $("fbTitle").value,
        body: mergedBody,
        link: $("fbLink").value.trim(),
      });
      if (res.ok) {
        $("fbTitle").value = "";
        $("fbBody").value = "";
        $("fbLink").value = "";
        closeFeedbackModal();
        toast("批注已落盘，Agent 下次读取上下文即可感知");
        await loadOverview();
        if (currentView === "feedback") await loadFeedbackView();
        if (openDrawerTarget) {
          const fbRes = await apiGet("/api/feedback?work=" + encodeURIComponent(currentWork)
                                     + "&status=all&link=" + encodeURIComponent(openDrawerTarget.id));
          const annSec = $("drawerAnnotations");
          if (annSec && fbRes.ok) renderDrawerAnnotations(annSec, fbRes.items || []);
        }
      } else {
        toast((res.error && res.error.message) || "提交失败");
      }
    });

    const ws = await apiGet("/api/works");
    if (ws.ok && Array.isArray(ws.works)) {
      worksList = ws.works;
      if (!currentWork || !worksList.some((w) => w.name === currentWork)) {
        currentWork = ws.default_work || (worksList[0] ? worksList[0].name : "");
      }
      renderWorkNav();
      await loadOverview();
    } else {
      toast((ws.error && ws.error.message) || "无法加载 Work 列表");
    }
  }
  init();
})();
