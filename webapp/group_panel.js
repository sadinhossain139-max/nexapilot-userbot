/* ============================================================================
 * NexaPilot Per-Group Control Panel & Onboarding UI (Mobile-First Bengali)
 * Shares backend auth via Telegram Mini App initData (`X-Telegram-Init-Data`).
 * ============================================================================ */
(function () {
  "use strict";

  const SECTIONS = [
    { id: "dashboard", label: "📊 ড্যাশবোর্ড" },
    { id: "deals", label: "🤝 ডিলসমূহ" },
    { id: "accounting", label: "💰 হিসাব-নিকাশ" },
    { id: "admins", label: "🛡 অ্যাডমিন" },
    { id: "rules_agent", label: "📜 নিয়ম ও AI" },
    { id: "watchlist", label: "🔔 ওয়াচলিস্ট" },
    { id: "billing", label: "💎 প্ল্যান ও বিলিং" },
    { id: "settings", label: "⚙️ সেটিংস" },
    { id: "audit", label: "🧾 অডিট লগ" },
  ];

  function getInitData() {
    return (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData) || "";
  }

  async function gpFetch(path, options = {}) {
    const headers = Object.assign(
      { "Content-Type": "application/json", "X-Telegram-Init-Data": getInitData() },
      options.headers || {}
    );
    const res = await fetch(`/api/group-panel${path}`, Object.assign({}, options, { headers }));
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        msg = j.detail || msg;
      } catch (_) {}
      throw new Error(msg);
    }
    return res.json();
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function showToast(msg, kind = "ok") {
    const c = document.getElementById("toast-container");
    if (!c) return;
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3200);
  }

  function openSheet(title, html) {
    const backdrop = document.getElementById("sheet-backdrop");
    const stitle = document.getElementById("sheet-title");
    const sbody = document.getElementById("sheet-body");
    if (!backdrop || !stitle || !sbody) return;
    stitle.textContent = title;
    sbody.innerHTML = html;
    backdrop.classList.add("open");
  }

  async function openGroupPanelHome() {
    openSheet("🏠 কেনাবেচা গ্রুপ প্যানেল", `<div class="skeleton" style="height:120px;"></div>`);
    try {
      const data = await gpFetch("/home");
      const viewer = data.viewer || {};
      const viewerName = viewer.first_name || (viewer.username ? `@${viewer.username}` : "ইউজার");
      const groups = data.managed_groups || [];
      const addUrl = (data.add_to_group && data.add_to_group.add_group_url) || "#";

      let groupsHtml = "";
      if (!groups.length) {
        groupsHtml = `
          <div class="card" style="padding:14px; margin-top:12px;">
            <p style="margin:0 0 10px 0; font-size:14px;">আপনার পরিচালিত কোনো গ্রুপ এখনো সিঙ্ক হয়নি। বট ইতিমধ্যে গ্রুপে অ্যাডমিন থাকলে ওই গ্রুপে যেকোনো মেসেজ দিন অথবা নিচের বাটনে চেপে যুক্ত করুন।</p>
          </div>`;
      } else {
        groupsHtml = groups
          .map(
            (g) => `
          <div class="card" style="padding:14px; margin-top:10px; border:1px solid rgba(16,185,129,0.25);">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
              <strong>${esc(g.group_title)}</strong>
              <span class="badge">${esc(g.role_label_bn)}</span>
            </div>
            <div style="font-size:12px; opacity:0.85; margin:6px 0 10px 0;">
              ${g.owner_label ? `ওনার (Master): <b>${esc(g.owner_label)}</b> • ` : ""}
              প্ল্যান: <b>${esc(String(g.plan_code || "trial").toUpperCase())}</b> (${esc(g.plan_status)}) •
              চলমান ডিল: <b>${g.active_deals_count}</b> • আজকের ফি: <b>${g.today_fee_bdt} ৳</b>
            </div>
            ${
              g.needs_claim
                ? `<button class="btn btn-primary" style="width:100%; background:#10B981; margin-bottom:8px;" onclick="window.NexaGroupPanel.claimGroup(${g.group_chat_id}, '${esc(g.group_title)}')">✅ গ্রুপ ক্লেইম ও সেটআপ করুন</button>`
                : ""
            }
            <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px;">
              <button class="btn btn-primary" onclick="window.NexaGroupPanel.openGroup(${g.group_chat_id}, 'dashboard')">প্যানেল খুলুন</button>
              <button class="btn btn-ghost" onclick="window.NexaGroupPanel.openGroup(${g.group_chat_id}, 'accounting')">📊 হিসাব</button>
              <button class="btn btn-ghost" onclick="window.NexaGroupPanel.openGroup(${g.group_chat_id}, 'admins')">🛡 Admin</button>
              <button class="btn btn-ghost" onclick="window.NexaGroupPanel.openGroup(${g.group_chat_id}, 'settings')">⚙️ Settings</button>
            </div>
          </div>`
          )
          .join("");
      }

      const plansHtml = (data.plans || [])
        .map((p) => {
          const price = Number(p.price_bdt) <= 0 ? "ফ্রি" : `${Number(p.price_bdt)} ৳ / ${p.duration_days} দিন`;
          return `<div style="padding:8px 0; border-bottom:1px solid rgba(255,255,255,0.08); font-size:13px;">
            <b>${esc(p.display_name_bn)}</b> — <span style="color:#10B981;">${esc(price)}</span><br/>
            <span style="opacity:0.8;">${p.max_groups} গ্রুপ • ${p.max_escrow_admins} অ্যাডমিন • ${p.monthly_deal_limit} ডিল/মাস</span>
          </div>`;
        })
        .join("");

      openSheet(
        "🏠 কেনাবেচা গ্রুপ প্যানেল",
        `
        <div style="font-size:12px; opacity:0.8; margin-bottom:8px;">👤 লগইন অ্যাকাউন্ট: <b>${esc(viewerName)}</b></div>
        <p style="font-size:13px; line-height:1.5; margin-top:0;">${esc(data.intro_bn)}</p>
        <a href="${esc(addUrl)}" target="_blank" class="btn btn-primary" style="display:block; text-align:center; background:#10B981; border-color:#10B981; margin-bottom:12px;">
          ➕ আমাকে কেনাবেচা গ্রুপে যুক্ত করুন
        </a>
        <h4 style="margin:12px 0 4px 0;">🏠 আমার গ্রুপসমূহ (${groups.length})</h4>
        ${groupsHtml}
        <h4 style="margin:16px 0 4px 0;">💎 গ্রুপ প্ল্যান ও ফি</h4>
        <div class="card" style="padding:12px;">${plansHtml}</div>
      `
      );
    } catch (err) {
      openSheet(
        "🏠 কেনাবেচা গ্রুপ প্যানেল",
        `<p style="color:#ef4444; font-size:14px;">⚠️ ${esc(err.message || "প্যানেল লোড করা যায়নি।")}</p>
         <button class="btn btn-primary" style="width:100%;" onclick="window.NexaGroupPanel.openHome()">🔄 আবার চেষ্টা করুন</button>`
      );
    }
  }

  async function claimGroup(gid, title) {
    try {
      await gpFetch(`/groups/${gid}/claim`, {
        method: "POST",
        body: JSON.stringify({ group_title: title || "" }),
      });
      showToast("✅ গ্রুপ সফলভাবে ক্লেইম ও সিঙ্ক হয়েছে!", "ok");
      openGroup(gid, "dashboard");
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  async function openGroup(gid, section = "dashboard") {
    openSheet("⏳ লোড হচ্ছে...", `<div class="skeleton" style="height:140px;"></div>`);
    try {
      const data = await gpFetch(`/groups/${gid}/section/${section}`);
      const tabsHtml = SECTIONS.map(
        (s) =>
          `<button class="btn ${s.id === section ? "btn-primary" : "btn-ghost"}" style="white-space:nowrap; font-size:12px; padding:6px 10px;" onclick="window.NexaGroupPanel.openGroup(${gid}, '${s.id}')">${s.label}</button>`
      ).join("");

      let bodyHtml = "";
      if (section === "dashboard") {
        const k = data.kpis || {};
        bodyHtml = `
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px;">
            <div class="card" style="padding:10px;"><div style="font-size:11px;opacity:.75;">চলমান ডিল</div><div style="font-size:20px;font-weight:700;">${k.active_deals || 0}</div></div>
            <div class="card" style="padding:10px;"><div style="font-size:11px;opacity:.75;">সম্পন্ন ডিল</div><div style="font-size:20px;font-weight:700;">${k.completed_deals || 0}</div></div>
            <div class="card" style="padding:10px;"><div style="font-size:11px;opacity:.75;">হোল্ড টাকা</div><div style="font-size:18px;font-weight:700;">${k.held_amount_bdt || 0} ৳</div></div>
            <div class="card" style="padding:10px;"><div style="font-size:11px;opacity:.75;">মোট ফি আয়</div><div style="font-size:18px;font-weight:700;color:#10B981;">${k.total_fee_bdt || 0} ৳</div></div>
          </div>
          <div style="display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:12px;">
            <button class="btn btn-ghost" onclick="window.NexaGroupPanel.verifyPerms(${gid})">🔄 পারমিশন যাচাই</button>
            <button class="btn btn-primary" style="background:#10B981;" onclick="window.NexaGroupPanel.activateGroup(${gid})">🚀 গ্রুপ চালু করুন</button>
          </div>`;
      } else if (section === "accounting") {
        bodyHtml = `
          <div class="card" style="padding:12px; margin-top:10px; font-size:13px; line-height:1.7;">
            <div>মোট ডিল: <b>${data.total_deals}</b> (সম্পন্ন: ${data.completed_deals}, ডিসপিউট: ${data.disputed_deals})</div>
            <div>হোল্ড টাকা: <b>${data.held_amount_bdt} ৳</b> | রিলিজড: <b>${data.released_amount_bdt} ৳</b></div>
            <div>মোট ফি: <b>${data.total_fee_bdt} ৳</b> (অ্যাডমিন: ${data.admin_fee_share_bdt} ৳ | ওনার: ${data.owner_fee_share_bdt} ৳)</div>
          </div>
          <button class="btn btn-primary" style="width:100%; margin-top:10px;" onclick="window.NexaGroupPanel.downloadCsv(${gid})">⬇️ CSV রিপোর্ট ডাউনলোড</button>`;
      } else if (section === "admins") {
        const tg = (data.telegram_admins || [])
          .map((a) => `<li>${esc(a.display_name || a.username || a.user_id)} (${a.is_owner ? "Owner/Master" : "Admin"})</li>`)
          .join("");
        const escAdm = (data.escrow_admins || [])
          .map((a) => `<li>@${esc(a.username || a.telegram_user_id)} • ওয়ালেট: ${esc(a.bkash_number || a.nagad_number || "সেট হয়নি")} • লিমিট: ${a.max_deal_amount} ৳</li>`)
          .join("");
        bodyHtml = `
          <div class="card" style="padding:12px; margin-top:10px; font-size:13px;">
            <b>Telegram ওনার ও অ্যাডমিন:</b><ul style="margin:6px 0;">${tg || "<li>সিঙ্ক হয়নি</li>"}</ul>
            <b>রেজিস্টার্ড Escrow অ্যাডমিন:</b><ul style="margin:6px 0;">${escAdm || "<li>এখনো কেউ রেজিস্টার হয়নি</li>"}</ul>
          </div>`;
      } else if (section === "rules_agent") {
        bodyHtml = `
          <div class="card" style="padding:12px; margin-top:10px; font-size:13px;">
            <div><b>বর্তমান নিয়ম (v${data.rules_version || 1}):</b></div>
            <pre style="white-space:pre-wrap; font-family:inherit; margin:6px 0;">${esc(data.rules_text || "এখনো নিয়ম সেট হয়নি।")}</pre>
          </div>
          <div class="card" style="padding:12px; margin-top:10px;">
            <label style="font-size:12px; font-weight:600;">🧪 এজেন্ট টেস্ট বক্স (এজেন্ট কীভাবে উত্তর দেবে দেখুন):</label>
            <input id="gp-test-q" class="input" placeholder="যেমন: এই গ্রুপের নিয়ম কী?" style="margin:8px 0;" />
            <button class="btn btn-primary" style="width:100%;" onclick="window.NexaGroupPanel.testAgent(${gid})">টেস্ট উত্তর দেখুন</button>
            <div id="gp-test-ans" style="margin-top:8px; font-size:13px; white-space:pre-wrap;"></div>
          </div>`;
      } else if (section === "billing") {
        const st = data.plan_status || {};
        bodyHtml = `
          <div class="card" style="padding:12px; margin-top:10px; font-size:13px;">
            <div>বর্তমান প্ল্যান: <b>${esc(String(st.plan_code || "trial").toUpperCase())}</b> (${esc(st.status)})</div>
            <div>মেয়াদ: <b>${esc(String(st.expires_at || "N/A").slice(0, 10))}</b></div>
          </div>
          <div class="card" style="padding:12px; margin-top:10px;">
            <div style="font-size:12px; font-weight:600; margin-bottom:6px;">💳 ম্যানুয়াল TrxID জমা দিন (অ্যাডমিন যাচাই করে চালু করবেন):</div>
            <select id="gp-bill-plan" class="input" style="margin-bottom:6px;">
              <option value="basic">বেসিক প্ল্যান</option>
              <option value="pro">প্রো প্ল্যান</option>
              <option value="business">বিজনেস প্ল্যান</option>
            </select>
            <input id="gp-bill-amt" class="input" type="number" placeholder="টাকার পরিমাণ (যেমন: 299)" style="margin-bottom:6px;" />
            <input id="gp-bill-trx" class="input" placeholder="সঠিক bKash/Nagad TrxID" style="margin-bottom:8px;" />
            <button class="btn btn-primary" style="width:100%; background:#10B981;" onclick="window.NexaGroupPanel.submitBilling(${gid})">TrxID জমা দিন</button>
          </div>`;
      } else {
        bodyHtml = `<div class="card" style="padding:12px; margin-top:10px; font-size:12px;"><pre style="white-space:pre-wrap; margin:0;">${esc(JSON.stringify(data, null, 2).slice(0, 2000))}</pre></div>`;
      }

      openSheet(
        `🏠 ${data.group_title || "গ্রুপ প্যানেল"}`,
        `
        <button class="btn btn-ghost" style="margin-bottom:8px; font-size:12px;" onclick="window.NexaGroupPanel.openHome()">⬅️ আমার গ্রুপসমূহ</button>
        <div style="display:flex; gap:6px; overflow-x:auto; padding-bottom:6px;">${tabsHtml}</div>
        ${bodyHtml}
      `
      );
    } catch (err) {
      openSheet("🚫 অনুমতি নেই / ত্রুটি", `<p style="color:#ef4444;">${esc(err.message)}</p><button class="btn btn-ghost" onclick="window.NexaGroupPanel.openHome()">⬅️ ফিরে যান</button>`);
    }
  }

  async function verifyPerms(gid) {
    try {
      const r = await gpFetch(`/groups/${gid}/verify-perms`, { method: "POST" });
      showToast(r.message_bn || "যাচাই সম্পন্ন!", r.bot_permissions_ok ? "ok" : "warn");
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  async function activateGroup(gid) {
    if (!confirm("আপনি কি নিশ্চিতভাবে এই গ্রুপে NexaPilot চালু করতে চান?")) return;
    try {
      const r = await gpFetch(`/groups/${gid}/activate`, {
        method: "POST",
        body: JSON.stringify({ post_announcement: true }),
      });
      showToast(r.activated ? "✅ গ্রুপ চালু হয়েছে!" : r.message_bn, r.activated ? "ok" : "warn");
      openGroup(gid, "dashboard");
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  async function testAgent(gid) {
    const q = (document.getElementById("gp-test-q") || {}).value || "";
    if (!q.trim()) return;
    const out = document.getElementById("gp-test-ans");
    if (out) out.textContent = "⏳ উত্তর তৈরি হচ্ছে...";
    try {
      const r = await gpFetch(`/groups/${gid}/test-agent`, {
        method: "POST",
        body: JSON.stringify({ question: q }),
      });
      if (out) out.textContent = r.reply_text || "কোনো উত্তর পাওয়া যায়নি।";
    } catch (e) {
      if (out) out.textContent = `⚠️ ${e.message}`;
    }
  }

  async function submitBilling(gid) {
    const plan_code = (document.getElementById("gp-bill-plan") || {}).value || "basic";
    const amount_bdt = Number((document.getElementById("gp-bill-amt") || {}).value || 0);
    const trx_id = ((document.getElementById("gp-bill-trx") || {}).value || "").trim();
    if (!trx_id || amount_bdt <= 0) {
      showToast("সঠিক টাকা ও TrxID দিন।", "err");
      return;
    }
    try {
      await gpFetch(`/groups/${gid}/billing/submit`, {
        method: "POST",
        body: JSON.stringify({ plan_code, payment_method: "bkash", amount_bdt, trx_id }),
      });
      showToast("✅ TrxID জমা হয়েছে! অ্যাডমিন যাচাই করে প্ল্যান চালু করবেন।", "ok");
      openGroup(gid, "billing");
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  async function downloadCsv(gid) {
    try {
      const res = await fetch(`/api/group-panel/groups/${gid}/accounting/csv`, {
        headers: { "X-Telegram-Init-Data": getInitData() },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `nexapilot_group_${Math.abs(gid)}_accounting.csv`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  // Inject quick "🏠 গ্রুপ প্যানেল" button in the top bar for 1-tap access
  function mountTopBarLauncher() {
    const topActions = document.querySelector(".top-actions");
    if (!topActions || document.getElementById("btn-open-group-panel")) return;
    const btn = document.createElement("button");
    btn.id = "btn-open-group-panel";
    btn.type = "button";
    btn.className = "btn btn-primary";
    btn.style.cssText = "padding:6px 10px; font-size:12px; background:#10B981; border-color:#10B981;";
    btn.textContent = "🏠 গ্রুপ প্যানেল";
    btn.addEventListener("click", openGroupPanelHome);
    topActions.prepend(btn);
  }

  window.NexaGroupPanel = {
    openHome: openGroupPanelHome,
    claimGroup,
    openGroup,
    verifyPerms,
    activateGroup,
    testAgent,
    submitBilling,
    downloadCsv,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountTopBarLauncher);
  } else {
    mountTopBarLauncher();
  }
})();
