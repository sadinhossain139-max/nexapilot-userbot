/* NexaPilot Telegram Mini App — Modular Vanilla JS SPA */
(function () {
  "use strict";

  const I = window.NexaIcons.icon;
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;

  // Initialize native Telegram WebApp chrome
  if (tg) {
    try {
      tg.ready();
      tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor("#0B0F19");
      if (tg.setBackgroundColor) tg.setBackgroundColor("#0B0F19");
    } catch (_) {}
  }

  function haptic(type = "light") {
    try {
      if (!tg || !tg.HapticFeedback) return;
      if (type === "success" || type === "error" || type === "warning") {
        tg.HapticFeedback.notificationOccurred(type);
      } else {
        tg.HapticFeedback.impactOccurred(type);
      }
    } catch (_) {}
  }

  // Global App State
  const state = {
    boot: null,
    tab: "dashboard",
    subTab: {
      campaigns: "campaigns",
      templates: "templates",
      plans: "plans",
      agent: "chat",
    },
    skipTrialGate: false,
    loginStep: 1, // 1=phone, 2=otp, 3=2fa
    loginPhone: "",
    loginDelivery: "APP",
    loginHint: "",
    healthResult: null,
    logoutConfirm: false,
    templates: null,
    campaigns: null,
    groups: null,
    schedules: null,
    autoReplies: null,
    plans: null,
    payments: null,
    referrals: null,
    agentData: null,
    agentLogs: null,
    agentMessages: [],
    countdownTimer: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  const esc = (str) =>
    String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  // Toast Notification
  function toast(msg, kind = "info") {
    const host = $("toast-container");
    if (!host) return;
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    const ic = kind === "success" ? I("check", 16) : kind === "error" ? I("alert", 16) : I("bolt", 16);
    el.innerHTML = `<span style="color:${kind === "success" ? "#34D399" : kind === "error" ? "#F87171" : "#60A5FA"}">${ic}</span><span>${esc(msg)}</span>`;
    host.appendChild(el);
    haptic(kind === "success" ? "success" : kind === "error" ? "error" : "light");
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  // Copy to Clipboard
  async function copyText(text, label = "Copied") {
    try {
      await navigator.clipboard.writeText(text);
      toast(`${label} copied to clipboard`, "success");
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(`${label} copied`, "success");
    }
  }

  // Bottom Sheet Modal
  function openSheet(title, html, onBind) {
    $("sheet-title").textContent = title;
    $("sheet-body").innerHTML = html;
    $("sheet-backdrop").classList.add("open");
    haptic("light");
    if (typeof onBind === "function") onBind($("sheet-body"));
  }

  function closeSheet() {
    $("sheet-backdrop").classList.remove("open");
  }

  // Authenticated API Client
  async function api(path, options = {}) {
    const initData = (tg && tg.initData) || "";
    const headers = Object.assign(
      {
        "Content-Type": "application/json",
        "X-Telegram-Init-Data": initData,
      },
      options.headers || {}
    );
    const res = await fetch(`/api/webapp${path}`, {
      method: options.method || "GET",
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = {};
    try {
      data = await res.json();
    } catch (_) {}

    if (!res.ok) {
      const detail = data && data.detail;
      const msg =
        typeof detail === "object" && detail !== null
          ? detail.message || "Action restricted."
          : detail || `Request failed (${res.status})`;
      const err = new Error(msg);
      err.status = res.status;
      err.detail = detail;
      throw err;
    }
    return data;
  }

  // Countdown Formatter
  function formatCountdown(isoStr) {
    if (state.boot && state.boot.entitlement && state.boot.entitlement.effective_plan === "unlimited") {
      return "Never Expires";
    }
    if (!isoStr) return "Inactive";
    const target = Date.parse(isoStr);
    if (Number.isNaN(target)) return "Inactive";
    const diff = Math.max(0, Math.floor((target - Date.now()) / 1000));
    if (diff <= 0) return "Expired";
    const d = Math.floor(diff / 86400);
    const h = Math.floor((diff % 86400) / 3600);
    const m = Math.floor((diff % 3600) / 60);
    const s = diff % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return `${d}d ${pad(h)}h ${pad(m)}m ${pad(s)}s`;
  }

  function startCountdownLoop() {
    if (state.countdownTimer) clearInterval(state.countdownTimer);
    state.countdownTimer = setInterval(() => {
      const el = $("live-countdown");
      if (el && state.boot && state.boot.entitlement) {
        el.textContent = formatCountdown(state.boot.entitlement.expires_at);
      }
    }, 1000);
  }

  // Plan Pill Helper
  function planBadgeHtml(plan) {
    const p = String(plan || "free").toLowerCase();
    if (p === "unlimited") return `<span class="pill pill-admin">${I("crown", 13)} UNLIMITED (ADMIN)</span>`;
    if (p === "ultra") return `<span class="pill pill-gold">${I("crown", 13)} Ultra Premium</span>`;
    if (p === "premium") return `<span class="pill pill-blue">${I("bolt", 13)} Premium</span>`;
    if (p === "trial") return `<span class="pill pill-emerald">${I("gift", 13)} Starter Trial</span>`;
    return `<span class="pill pill-crimson">${I("lock", 13)} Expired / Free</span>`;
  }

  // Render Bottom Navigation
  function renderBottomNav(visible) {
    const nav = $("bottom-nav");
    const inner = $("bottom-nav-inner");
    if (!visible) {
      nav.classList.add("hidden");
      return;
    }
    nav.classList.remove("hidden");
    const tabs = [
      { id: "dashboard", label: "Home", icon: "dashboard" },
      { id: "account", label: "Account", icon: "account" },
      { id: "campaigns", label: "Auto Post", icon: "megaphone" },
      { id: "templates", label: "Messages", icon: "template" },
      { id: "escrow", label: "Escrow", icon: "shield" },
      { id: "plans", label: "Plans", icon: "crown" },
    ];
    inner.innerHTML = tabs
      .map(
        (t) => `<button class="nav-item ${state.tab === t.id ? "active" : ""}" data-tab="${t.id}" type="button">
          ${I(t.icon, 20)}
          <span>${t.label}</span>
        </button>`
      )
      .join("");
    inner.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.getAttribute("data-tab");
        if (next && next !== state.tab) {
          haptic("light");
          state.tab = next;
          render();
        }
      });
    });
  }

  // Bootstrap Loader
  async function loadBootstrap(refresh = false) {
    try {
      const data = await api(`/bootstrap${refresh ? "?refresh=true" : ""}`);
      state.boot = data;
      // Clear cached tab datasets on explicit refresh
      if (refresh) {
        state.templates = null;
        state.campaigns = null;
        state.groups = null;
        state.schedules = null;
        state.autoReplies = null;
        state.plans = null;
        state.payments = null;
        state.referrals = null;
      }
      // Deep-link ?open=admin strictly verified against server is_admin flag
      if (!refresh && data.is_admin === true) {
        const qp = new URLSearchParams(window.location.search);
        if (qp.get("open") === "admin") state.adminMode = true;
      }
      const user = data.user || {};
      $("brand-sub").textContent = user.username ? `@${user.username}` : user.first_name || "Control Center";
      render();
      startCountdownLoop();
    } catch (err) {
      renderBottomNav(false);
      $("app-root").innerHTML = `
        <div class="gate-wrap">
          <div class="gate-card">
            <div class="gate-badge" style="background:var(--crimson-soft);color:#F87171;">${I("shield", 28)}</div>
            <h2 style="margin:0 0 8px;font-size:18px;">Telegram Verification Required</h2>
            <p style="color:var(--text-muted);margin:0 0 18px;font-size:13px;">${esc(err.message)}</p>
            <p style="color:var(--text-dim);margin:0 0 18px;font-size:12px;">Open this Mini App directly from the NexaPilot Telegram Bot using the <strong>Open NexaPilot App</strong> button.</p>
            <button id="btn-retry-boot" class="btn btn-blue btn-full" type="button">${I("refresh", 16)} Retry Connection</button>
          </div>
        </div>`;
      const retry = $("btn-retry-boot");
      if (retry) retry.addEventListener("click", () => loadBootstrap(true));
    }
  }

  // Main Router
  function render() {
    if (!state.boot) return;
    const { force_join, entitlement } = state.boot;

    // Full-screen Zero-Trust Admin Panel workspace (ONLY when server bootstrap confirms is_admin)
    if (state.adminMode && state.boot.is_admin === true && window.NexaAdmin) {
      renderBottomNav(false);
      window.NexaAdmin.mount({
        toast,
        haptic,
        copyText,
        openSheet,
        closeSheet,
        exitAdmin: () => {
          state.adminMode = false;
          loadBootstrap(true);
        },
      });
      return;
    }

    // Gate 1: Force-Join Channel
    if (force_join && force_join.required) {
      renderBottomNav(false);
      renderForceJoinGate(force_join);
      return;
    }

    // Gate 2: Claim 7-Day Free Trial
    if (!entitlement.is_active && !entitlement.trial_claimed && !state.skipTrialGate) {
      renderBottomNav(false);
      renderTrialGate(entitlement);
      return;
    }

    renderBottomNav(true);
    if (state.tab === "dashboard") renderDashboard();
    else if (state.tab === "account") renderAccount();
    else if (state.tab === "campaigns") renderCampaignsTab();
    else if (state.tab === "templates") renderTemplatesTab();
    else if (state.tab === "escrow") renderEscrowTab();
    else if (state.tab === "plans") renderPlansTab();
    else if (state.tab === "agent") renderAgentTab();
  }

  // =========================================================================
  // GATEKEEPERS
  // =========================================================================

  function renderForceJoinGate(fj) {
    $("app-root").innerHTML = `
      <div class="gate-wrap">
        <div class="gate-card">
          <div class="gate-badge" style="background:var(--blue-soft);color:#60A5FA;">${I("shield", 28)}</div>
          <h2 style="margin:0 0 8px;font-size:19px;">Join Official Channel</h2>
          <p style="color:var(--text-muted);margin:0 0 18px;font-size:13px;">
            Join <strong style="color:var(--text);">${esc(fj.channel)}</strong> to unlock NexaPilot automation and claim your free starter trial.
          </p>
          <div style="display:grid;gap:10px;">
            ${fj.join_url ? `<a href="${esc(fj.join_url)}" target="_blank" rel="noopener" class="btn btn-blue btn-full">${I("send", 16)} Join ${esc(fj.channel)}</a>` : ""}
            <button id="btn-verify-fj" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Verify Membership</button>
          </div>
        </div>
      </div>`;

    $("btn-verify-fj").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await api("/verify-channel", { method: "POST" });
        toast("Channel membership verified!", "success");
        await loadBootstrap(true);
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });
  }

  function renderTrialGate() {
    $("app-root").innerHTML = `
      <div class="gate-wrap">
        <div class="gate-card">
          <div class="gate-badge" style="background:var(--emerald-soft);color:#34D399;">${I("gift", 28)}</div>
          <h2 style="margin:0 0 8px;font-size:20px;">Claim Your 7-Day Free Trial</h2>
          <p style="color:var(--text-muted);margin:0 0 18px;font-size:13px;">
            Start auto-posting to your Telegram groups immediately with 1 account, 2 saved messages, 1 Auto Post, and AI Agent helper — zero card required.
          </p>
          <div style="display:grid;gap:10px;">
            <button id="btn-claim-trial" class="btn btn-emerald btn-full" type="button">${I("gift", 17)} Claim 7-Day Starter Trial</button>
            <button id="btn-skip-trial" class="btn btn-ghost btn-full" type="button">${I("crown", 16)} View Premium Plans</button>
          </div>
        </div>
      </div>`;

    $("btn-claim-trial").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await api("/claim-trial", { method: "POST" });
        toast("7-Day Starter Trial activated!", "success");
        await loadBootstrap(true);
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });

    $("btn-skip-trial").addEventListener("click", () => {
      state.skipTrialGate = true;
      state.tab = "plans";
      render();
    });
  }

  // =========================================================================
  // TAB 1: DASHBOARD
  // =========================================================================

  function renderDashboard() {
    const { entitlement, account, counts, timezone } = state.boot;
    const isOnline = Boolean(account && account.is_online);
    const agentBadge = entitlement.can_use_agent_autonomous
      ? { cls: "pill-emerald", text: "Full Auto" }
      : entitlement.can_use_agent_task
      ? { cls: "pill-emerald", text: entitlement.effective_plan === "trial" ? "Trial Active" : "Task Mode" }
      : { cls: "pill-blue", text: "Free Chat Demo" };

    $("app-root").innerHTML = `
      <section class="card card-hero">
        <div class="card-header" style="margin-bottom:8px;">
          ${planBadgeHtml(entitlement.effective_plan)}
          <span class="pill pill-muted">${I("clock", 12)} ${esc(timezone || "UTC")}</span>
        </div>
        <div style="font-size:13px;color:var(--text-muted);">
          ${entitlement.is_active ? "1. Save a message → 2. Pick groups → 3. Tap Start Auto Post." : "Your plan is currently inactive. Chat with our AI Helper or upgrade to resume."}
        </div>
        <div class="countdown-box">
          <div>
            <div class="countdown-label">Subscription Countdown</div>
            <div id="live-countdown" class="countdown-value">${esc(formatCountdown(entitlement.expires_at))}</div>
          </div>
          ${!entitlement.is_active || entitlement.effective_plan === "trial"
            ? `<button id="dash-upgrade" class="btn btn-blue btn-sm" type="button">${I("crown", 14)} Upgrade</button>`
            : `<span class="pill pill-emerald">${I("check", 12)} Active</span>`}
        </div>
      </section>

      <section class="card">
        <div class="card-header" style="margin-bottom:8px;">
          <h3 class="card-title">${I("account", 17)} Connected Account</h3>
          ${account
            ? `<span class="pill ${isOnline ? "pill-emerald" : "pill-crimson"}"><span class="status-dot ${isOnline ? "online" : "offline"}"></span>${isOnline ? "Online" : "Offline"}</span>`
            : `<span class="pill pill-muted">Not Connected</span>`}
        </div>
        ${account
          ? `<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;">
               <div>
                 <div style="font-weight:700;font-size:14.5px;">${account.username ? "@" + esc(account.username) : "User " + esc(account.telegram_user_id)}</div>
                 <div class="mono" style="color:var(--text-muted);">${esc(account.phone_number || "ID: " + account.telegram_user_id)}</div>
               </div>
               <button id="dash-open-acc" class="btn btn-ghost btn-sm" type="button">Manage ${I("chevron", 14)}</button>
             </div>`
          : `<p style="margin:0 0 12px;color:var(--text-muted);font-size:13px;">Connect your Telegram account directly inside the Mini App — no spaced OTP required.</p>
             <button id="dash-connect-acc" class="btn btn-emerald btn-full" type="button">${I("key", 16)} Connect Telegram Account</button>`}
      </section>

      <div class="kpi-grid">
        <div class="kpi-card">
          <div class="kpi-top"><span>Active Auto Posts</span>${I("megaphone", 15)}</div>
          <div class="kpi-val">${counts.active_campaigns}<span style="font-size:13px;color:var(--text-dim);">/${entitlement.max_campaigns}</span></div>
          <div class="kpi-sub">${counts.total_campaigns} total Auto Posts</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span>My Messages</span>${I("template", 15)}</div>
          <div class="kpi-val">${counts.templates}<span style="font-size:13px;color:var(--text-dim);">/${entitlement.max_templates}</span></div>
          <div class="kpi-sub">Saved posts ready to send</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span>Scheduled</span>${I("clock", 15)}</div>
          <div class="kpi-val">${counts.schedules}</div>
          <div class="kpi-sub">${entitlement.can_use_schedules ? "Premium unlocked" : "Requires Premium"}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-top"><span>Auto-Replies</span>${I("bot", 15)}</div>
          <div class="kpi-val">${counts.auto_replies_active}<span style="font-size:13px;color:var(--text-dim);">/3</span></div>
          <div class="kpi-sub">${entitlement.can_use_auto_replies ? "Ultra unlocked" : "Requires Ultra"}</div>
        </div>
      </div>

      ${state.boot.is_admin === true
        ? `<button id="dash-open-admin" class="btn btn-admin-glow btn-full" style="margin-bottom:12px;" type="button">${I("shield", 16)} Open Admin Panel</button>`
        : ""}

      <section class="card card-hero" style="margin-bottom:12px;">
        <div class="card-header" style="margin-bottom:8px;">
          <h3 class="card-title">${I("bot", 18)} AI Agent Assistant</h3>
          <span class="pill ${agentBadge.cls}">${agentBadge.text}</span>
        </div>
        <p style="margin:0 0 12px;font-size:12.5px;color:var(--text-muted);">
          Chat in Bangla, Banglish, or English — ask the Agent to post to your groups or answer questions anytime.
        </p>
        <button id="dash-go-agent" class="btn btn-emerald btn-full" type="button">${I("bot", 16)} Open AI Agent Chat</button>
      </section>

      <div class="btn-row">
        <button id="dash-go-cmp" class="btn btn-blue" type="button">${I("megaphone", 16)} Auto Post</button>
        <button id="dash-go-ref" class="btn btn-ghost" type="button">${I("users", 16)} Refer & Earn</button>
      </div>`;

    const admBtn = $("dash-open-admin");
    if (admBtn) {
      admBtn.addEventListener("click", () => {
        haptic("medium");
        state.adminMode = true;
        render();
      });
    }

    const up = $("dash-upgrade");
    if (up) up.addEventListener("click", () => { state.tab = "plans"; render(); });
    const oa = $("dash-open-acc");
    if (oa) oa.addEventListener("click", () => { state.tab = "account"; render(); });
    const ca = $("dash-connect-acc");
    if (ca) ca.addEventListener("click", () => { state.tab = "account"; render(); });
    $("dash-go-agent").addEventListener("click", () => {
      haptic("light");
      state.tab = "agent";
      render();
    });
    $("dash-go-cmp").addEventListener("click", () => { state.tab = "campaigns"; render(); });
    $("dash-go-ref").addEventListener("click", () => {
      state.tab = "plans";
      state.subTab.plans = "referrals";
      render();
    });
  }

  // =========================================================================
  // TAB 2: ACCOUNT (DIRECT 5-BOX OTP LOGIN, HEALTH PING, 2-STEP REAL LOGOUT)
  // =========================================================================

  function renderAccount() {
    const { account } = state.boot;
    if (account) {
      renderConnectedAccount(account);
    } else {
      renderLoginWizard();
    }
  }

  function renderConnectedAccount(acc) {
    const online = Boolean(acc.is_online);
    const hr = state.healthResult;

    $("app-root").innerHTML = `
      <section class="card card-hero">
        <div class="card-header">
          <h3 class="card-title">${I("account", 18)} Active Userbot Session</h3>
          <span class="pill ${online ? "pill-emerald" : "pill-crimson"}">
            <span class="status-dot ${online ? "online" : "offline"}"></span>
            ${online ? "Online" : "Offline"}
          </span>
        </div>
        <div style="display:grid;gap:6px;margin-bottom:14px;">
          <div style="font-size:16px;font-weight:700;">${acc.username ? "@" + esc(acc.username) : "Telegram Account"}</div>
          <div class="mono" style="color:var(--text-muted);">ID: ${esc(acc.telegram_user_id)} ${acc.phone_number ? " · " + esc(acc.phone_number) : ""}</div>
        </div>
        <button id="btn-ping-health" class="btn btn-blue btn-full" type="button">${I("pulse", 16)} Run Live Health Ping</button>
        ${hr ? `
          <div class="countdown-box" style="margin-top:12px;">
            <div>
              <div class="countdown-label">Telegram DC Response</div>
              <div class="countdown-value" style="font-size:14px;color:${hr.online ? "#34D399" : "#F87171"};">
                ${hr.online ? `Healthy · ${hr.latency_ms} ms` : `Offline (${esc(hr.error || "disconnected")})`}
              </div>
            </div>
            <span class="pill ${hr.online ? "pill-emerald" : "pill-crimson"}">${hr.online ? "OK" : "ERR"}</span>
          </div>` : ""}
      </section>

      <section class="card card-danger">
        <div class="card-header">
          <h3 class="card-title" style="color:#FCA5A5;">${I("logout", 17)} Danger Zone — Real Logout</h3>
        </div>
        <p style="margin:0 0 14px;font-size:12.5px;color:var(--text-muted);">
          Logging out calls Telegram's official <code>log_out()</code> RPC to terminate this device session on Telegram servers and removes it from NexaPilot.
        </p>
        ${!state.logoutConfirm
          ? `<button id="btn-logout-step1" class="btn btn-danger-outline btn-full" type="button">${I("logout", 16)} Logout & Terminate Session</button>`
          : `<div class="btn-row">
               <button id="btn-logout-cancel" class="btn btn-ghost" type="button">Cancel</button>
               <button id="btn-logout-confirm" class="btn btn-crimson" type="button">${I("logout", 16)} Confirm Real Logout</button>
             </div>`}
      </section>`;

    $("btn-ping-health").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        state.healthResult = await api("/account/health");
        toast(
          state.healthResult.online
            ? `Userbot responded in ${state.healthResult.latency_ms} ms`
            : "Userbot is currently offline",
          state.healthResult.online ? "success" : "error"
        );
        renderAccount();
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });

    const s1 = $("btn-logout-step1");
    if (s1) {
      s1.addEventListener("click", () => {
        haptic("warning");
        state.logoutConfirm = true;
        renderAccount();
      });
    }
    const cancel = $("btn-logout-cancel");
    if (cancel) {
      cancel.addEventListener("click", () => {
        state.logoutConfirm = false;
        renderAccount();
      });
    }
    const confirmBtn = $("btn-logout-confirm");
    if (confirmBtn) {
      confirmBtn.addEventListener("click", async (e) => {
        e.currentTarget.disabled = true;
        try {
          const res = await api("/account/logout", { method: "POST" });
          state.logoutConfirm = false;
          state.healthResult = null;
          state.loginStep = 1;
          toast(
            res.telegram_device_terminated
              ? "Session terminated on Telegram & logged out."
              : "Disconnected & removed from NexaPilot.",
            "success"
          );
          await loadBootstrap(true);
        } catch (err) {
          toast(err.message, "error");
          e.currentTarget.disabled = false;
        }
      });
    }
  }

  function renderLoginWizard() {
    const step = state.loginStep;
    let body = "";

    if (step === 1) {
      body = `
        <div class="field">
          <label for="inp-phone">Telegram Phone Number (International Format)</label>
          <input id="inp-phone" class="input mono" type="tel" placeholder="+8801700000000" value="${esc(state.loginPhone)}" autocomplete="tel" />
          <div class="field-hint">Enter your phone number with country code. Direct OTP verification inside the Mini App does not require spaces.</div>
        </div>
        <button id="btn-send-otp" class="btn btn-emerald btn-full" type="button">${I("send", 16)} Send Telegram Login Code</button>`;
    } else if (step === 2) {
      body = `
        <p style="margin:0 0 4px;font-size:12.5px;color:var(--text-muted);text-align:center;">
          Code sent to <strong style="color:var(--text);">${esc(state.loginPhone)}</strong> via <strong>${esc(state.loginDelivery)}</strong>
        </p>
        <div class="otp-single-wrap">
          <input
            id="otp-single-input"
            class="otp-single-input"
            type="text"
            inputmode="numeric"
            pattern="[0-9]*"
            autocomplete="one-time-code"
            maxlength="6"
            placeholder="12345"
          />
        </div>
        <button id="btn-verify-otp" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Verify Code</button>
        <div class="otp-secondary-row">
          <button id="btn-otp-resend" class="btn btn-ghost btn-sm" type="button">${I("refresh", 13)} Resend</button>
          <button id="btn-otp-back" class="btn btn-ghost btn-sm" type="button">Change Phone</button>
        </div>`;
    } else {
      body = `
        <p style="margin:0 0 10px;font-size:13px;color:var(--text-muted);">
          Your Telegram account has Two-Step Verification enabled.
          ${state.loginHint ? `<br/>Password hint: <strong style="color:#FBBF24;">${esc(state.loginHint)}</strong>` : ""}
        </p>
        <div class="field">
          <label for="inp-2fa">2FA Cloud Password</label>
          <input id="inp-2fa" class="input" type="password" placeholder="Enter your Telegram 2FA password" />
        </div>
        <div class="btn-row">
          <button id="btn-2fa-back" class="btn btn-ghost" type="button">Cancel</button>
          <button id="btn-verify-2fa" class="btn btn-emerald" type="button">${I("shield", 16)} Unlock & Connect</button>
        </div>`;
    }

    $("app-root").innerHTML = `
      <section class="card card-hero">
        <div class="card-header">
          <h3 class="card-title">${I("key", 18)} Connect Telegram Account</h3>
          <span class="pill pill-blue">Step ${step} / 3</span>
        </div>
        ${body}
      </section>`;

    if (step === 1) {
      $("btn-send-otp").addEventListener("click", async (e) => {
        const phone = $("inp-phone").value.trim();
        if (phone.length < 6) return toast("Enter a valid phone number with country code.", "error");
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          const res = await api("/account/send-code", { method: "POST", body: { phone_number: phone } });
          state.loginPhone = phone;
          state.loginDelivery = res.delivery_type || "APP";
          state.loginStep = 2;
          toast("OTP code sent to your Telegram app!", "success");
          renderLoginWizard();
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false;
        }
      });
    } else if (step === 2) {
      const otpInput = $("otp-single-input");
      const verifyBtn = $("btn-verify-otp");
      if (otpInput) otpInput.focus();

      const sanitizeOtp = () => {
        if (!otpInput) return;
        const cleaned = otpInput.value.replace(/\D/g, "").slice(0, 6);
        if (otpInput.value !== cleaned) otpInput.value = cleaned;
      };

      const submitOtp = async () => {
        sanitizeOtp();
        const code = (otpInput ? otpInput.value : "").trim();
        if (code.length < 4) return toast("Enter the OTP digits from Telegram.", "error");
        verifyBtn.disabled = true;
        try {
          const res = await api("/account/verify-otp", { method: "POST", body: { code } });
          if (res["2fa_required"]) {
            state.loginHint = res.password_hint || "";
            state.loginStep = 3;
            toast("2FA password required.", "info");
            renderLoginWizard();
          } else {
            state.loginStep = 1;
            toast("Telegram account connected!", "success");
            await loadBootstrap(true);
          }
        } catch (err) {
          toast(err.message, "error");
          verifyBtn.disabled = false;
        }
      };

      otpInput.addEventListener("input", sanitizeOtp);
      otpInput.addEventListener("paste", (ev) => {
        ev.preventDefault();
        const digits = (ev.clipboardData.getData("text") || "").replace(/\D/g, "").slice(0, 6);
        otpInput.value = digits;
      });
      otpInput.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") {
          ev.preventDefault();
          submitOtp();
        }
      });

      verifyBtn.addEventListener("click", submitOtp);

      $("btn-otp-resend").addEventListener("click", async (e) => {
        if (!state.loginPhone) return;
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          const res = await api("/account/send-code", {
            method: "POST",
            body: { phone_number: state.loginPhone },
          });
          state.loginDelivery = res.delivery_type || state.loginDelivery;
          toast("New OTP code sent to Telegram!", "success");
          if (otpInput) {
            otpInput.value = "";
            otpInput.focus();
          }
        } catch (err) {
          toast(err.message, "error");
        } finally {
          btn.disabled = false;
        }
      });

      $("btn-otp-back").addEventListener("click", () => {
        state.loginStep = 1;
        renderLoginWizard();
      });
    } else {
      $("btn-2fa-back").addEventListener("click", () => {
        state.loginStep = 1;
        renderLoginWizard();
      });
      $("btn-verify-2fa").addEventListener("click", async (e) => {
        const password = $("inp-2fa").value;
        if (!password) return toast("Enter your 2FA password.", "error");
        const btn = e.currentTarget;
        btn.disabled = true;
        try {
          await api("/account/verify-2fa", { method: "POST", body: { password } });
          state.loginStep = 1;
          toast("2FA verified & userbot is now online!", "success");
          await loadBootstrap(true);
        } catch (err) {
          toast(err.message, "error");
          btn.disabled = false;
        }
      });
    }
  }

  // =========================================================================
  // TAB 3: AUTO POST (VISUAL GROUP PICKER + SMART DEFAULTS) & SCHEDULES
  // =========================================================================

  const AVATAR_PALETTE = ["#2563EB", "#7C3AED", "#059669", "#D97706", "#DC2626", "#0891B2", "#4F46E5", "#DB2777"];

  function groupInitials(title) {
    const words = String(title || "G").trim().split(/\s+/).filter(Boolean);
    if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
    return String(words[0] || "G").slice(0, 2).toUpperCase();
  }

  function groupAvatarColor(chatId) {
    const n = Math.abs(Number(chatId) || 0);
    return AVATAR_PALETTE[n % AVATAR_PALETTE.length];
  }

  function groupPhotoSrc(photoUrl) {
    const initData = (tg && tg.initData) || "";
    const sep = photoUrl.includes("?") ? "&" : "?";
    return `${photoUrl}${sep}init_data=${encodeURIComponent(initData)}`;
  }

  async function renderCampaignsTab() {
    const sub = state.subTab.campaigns;
    $("app-root").innerHTML = `
      <div class="segmented">
        <button class="seg-btn ${sub === "campaigns" ? "active" : ""}" data-sub="campaigns" type="button">Auto Post</button>
        <button class="seg-btn ${sub === "schedules" ? "active" : ""}" data-sub="schedules" type="button">Schedules</button>
      </div>
      <div id="cmp-pane"><div class="skeleton" style="height:120px;"></div></div>`;

    document.querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.subTab.campaigns = b.getAttribute("data-sub");
        haptic("light");
        renderCampaignsTab();
      });
    });

    if (sub === "campaigns") await loadAndRenderCampaigns();
    else await loadAndRenderSchedules();
  }

  async function loadAndRenderCampaigns() {
    try {
      const [cmpData, tplData] = await Promise.all([
        api("/campaigns"),
        state.templates ? Promise.resolve(state.templates) : api("/templates"),
      ]);
      state.campaigns = cmpData;
      state.templates = tplData;
      const list = cmpData.campaigns || [];
      const maxC = cmpData.max_campaigns || 1;
      const pct = Math.min(100, Math.round((list.length / Math.max(1, maxC)) * 100));

      $("cmp-pane").innerHTML = `
        <div class="card">
          <div class="card-header" style="margin-bottom:6px;">
            <span style="font-weight:700;">Active Auto Posts</span>
            <span class="mono">${list.length} / ${maxC}</span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
          <div class="step-guide" style="margin:10px 0;">
            1. Pick a message &rarr; 2. Select groups &rarr; 3. Tap Start
          </div>
          <button id="btn-new-cmp" class="btn btn-emerald btn-full" type="button">${I("plus", 16)} + New Auto Post</button>
        </div>
        ${list.length === 0
          ? `<div class="empty-state">No Auto Posts yet. Tap <strong>+ New Auto Post</strong> to post to your groups in 3 easy steps.</div>`
          : list.map((c) => {
              const st = String(c.status || "idle").toLowerCase();
              const pill = st === "running" ? "pill-emerald" : st === "paused" ? "pill-gold" : "pill-muted";
              const groupsCount = Array.isArray(c.target_groups) ? c.target_groups.length : 0;
              return `
                <div class="item-card">
                  <div class="item-top">
                    <div>
                      <div class="item-title">${esc(c.name)}</div>
                      <div class="mono" style="color:var(--text-dim);">${esc(c.id)} · Message ${esc(c.template_id)}</div>
                    </div>
                    <span class="pill ${pill}">${esc(st.toUpperCase())}</span>
                  </div>
                  <div class="item-meta">
                    <span>Groups: ${groupsCount}</span>
                    <span>Delay: ${esc(c.delay_seconds)}s</span>
                    <span>Repeat: ${c.repeat_interval_minutes ? esc(c.repeat_interval_minutes) + "m" : "Once"}</span>
                    <span>Sent: ${esc(c.total_sent ?? c.sent_count ?? 0)}</span>
                  </div>
                  <div class="btn-row">
                    ${st === "running"
                      ? `<button class="btn btn-gold btn-sm" data-act="pause" data-id="${esc(c.id)}">${I("pause", 13)} Pause</button>`
                      : `<button class="btn btn-emerald btn-sm" data-act="start" data-id="${esc(c.id)}">${I("play", 13)} Start</button>`}
                    <button class="btn btn-ghost btn-sm" data-edit="${esc(c.id)}">Edit</button>
                    <button class="btn btn-ghost btn-sm" data-act="stop" data-id="${esc(c.id)}">${I("stop", 13)} Stop</button>
                    <button class="btn btn-danger-outline btn-sm" data-del="${esc(c.id)}">${I("trash", 13)}</button>
                  </div>
                </div>`;
            }).join("")}`;

      $("btn-new-cmp").addEventListener("click", () => openAutoPostSheet(null));
      $("cmp-pane").querySelectorAll("[data-edit]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const found = list.find((item) => item.id === btn.dataset.edit);
          if (found) openAutoPostSheet(found);
        });
      });
      $("cmp-pane").querySelectorAll("[data-act]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            await api(`/campaigns/${btn.dataset.id}/${btn.dataset.act}`, { method: "POST" });
            toast(`Auto Post ${btn.dataset.act}ed`, "success");
            await loadAndRenderCampaigns();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      });
      $("cmp-pane").querySelectorAll("[data-del]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            await api(`/campaigns/${btn.dataset.del}`, { method: "DELETE" });
            toast("Auto Post deleted", "success");
            await loadAndRenderCampaigns();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      $("cmp-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function openAutoPostSheet(existing) {
    const isEdit = Boolean(existing);
    const tpls = (state.templates && state.templates.templates) || [];
    const hasTpls = tpls.length > 0;

    let msgMode = hasTpls ? "saved" : "quick";
    let pickMode = isEdit ? "selected" : "all_groups";
    let searchQuery = "";
    let showManual = false;
    let advOpen = false;
    let groupsList = Array.isArray(state.groups) ? state.groups : null;
    let loadingGroups = false;

    const selectedIds = new Set(
      isEdit && Array.isArray(existing.target_groups)
        ? existing.target_groups.map((g) => Number(g.chat_id)).filter((n) => !Number.isNaN(n))
        : []
    );

    const opts = tpls
      .map(
        (t) =>
          `<option value="${esc(t.id)}" ${isEdit && existing.template_id === t.id ? "selected" : ""}>${esc(t.id)} — ${esc(String(t.text || "").replace(/\s+/g, " ").slice(0, 42))}</option>`
      )
      .join("");

    const defaultDelay = isEdit ? Number(existing.delay_seconds || 30) : 30;
    const defaultRepeat = isEdit ? Number(existing.repeat_interval_minutes ?? 15) : 15;
    const defaultMax = isEdit ? Number(existing.max_groups || 0) : 0;
    const defaultName = isEdit ? String(existing.name || "") : "";

    openSheet(
      isEdit ? `Edit Auto Post (${existing.id})` : "New Auto Post",
      `
      <div class="step-guide">1. Pick a message &rarr; 2. Select groups &rarr; 3. Tap ${isEdit ? "Save Changes" : "Start Auto Post"}</div>

      <div class="step-heading">
        <span><span class="step-num">1</span>Choose Message to Post</span>
        ${hasTpls ? `<button id="ap-toggle-msg" class="link-subtle" type="button">Write new message</button>` : ""}
      </div>
      <div id="ap-saved-wrap" class="field ${msgMode === "saved" ? "" : "hidden"}">
        <select id="ap-tpl" class="select">${opts}</select>
      </div>
      <div id="ap-quick-wrap" class="field ${msgMode === "quick" ? "" : "hidden"}">
        <textarea id="ap-quick-text" class="textarea" placeholder="Write the message you want to post to groups..."></textarea>
        <div class="field-hint">This message will be saved automatically to My Messages.</div>
      </div>

      <div class="step-heading">
        <span><span class="step-num">2</span>Select Groups</span>
        <span id="ap-selected-badge" class="pill pill-emerald">Selected: All Groups</span>
      </div>
      <div class="segmented" style="margin-bottom:10px;">
        <button id="ap-mode-all" class="seg-btn ${pickMode === "all_groups" ? "active" : ""}" type="button">Auto Select All Groups</button>
        <button id="ap-mode-pick" class="seg-btn ${pickMode === "selected" ? "active" : ""}" type="button">Pick Specific Groups</button>
      </div>

      <div id="ap-picker-wrap" class="${pickMode === "selected" ? "" : "hidden"}">
        <div class="gp-sticky-bar">
          <input id="ap-search" class="input" placeholder="Search groups (e.g. buy sell)..." />
          <div class="gp-pills">
            <button id="ap-sel-all" class="gp-pill-btn" type="button">${I("check", 12)} Select All</button>
            <button id="ap-clear-all" class="gp-pill-btn" type="button">Clear All</button>
            <button id="ap-refresh-groups" class="gp-pill-btn" type="button">${I("refresh", 12)} Refresh Groups</button>
          </div>
        </div>
        <div id="ap-group-list" class="gp-list"></div>
      </div>

      <div style="margin-top:6px;">
        <button id="ap-toggle-manual" class="link-subtle" type="button">Or paste group @usernames manually</button>
        <div id="ap-manual-wrap" class="field hidden" style="margin-top:6px;">
          <textarea id="ap-manual-input" class="textarea mono" style="min-height:66px;" placeholder="@buysellgroup1, @marketgroup2 (comma or newline separated)"></textarea>
        </div>
      </div>

      <div class="accordion">
        <button id="ap-adv-toggle" class="accordion-trigger" type="button">
          <div>
            <div style="font-weight:700;font-size:13px;">Advanced Settings</div>
            <div class="accordion-sub">Auto-optimized by default (${defaultDelay}s delay · ${defaultRepeat}m repeat) — tap to customize</div>
          </div>
          <span id="ap-adv-arrow" style="color:var(--text-muted);font-size:12px;">&#9662;</span>
        </button>
        <div id="ap-adv-body" class="accordion-body hidden">
          <div class="field" style="margin-top:10px;">
            <label>Auto Post Name (optional)</label>
            <input id="ap-name" class="input" value="${esc(defaultName)}" placeholder="e.g. Daily Buy/Sell Post" />
          </div>
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
            <div class="field">
              <label>Delay Between Groups (sec)</label>
              <input id="ap-delay" class="input mono" type="number" value="${defaultDelay}" min="5" max="3600" />
            </div>
            <div class="field">
              <label>Repeat Cycle (min, 0 = once)</label>
              <input id="ap-repeat" class="input mono" type="number" value="${defaultRepeat}" min="0" />
            </div>
          </div>
          <div class="field" style="margin-bottom:0;">
            <label>Max Groups Limit (0 = all selected)</label>
            <input id="ap-max" class="input mono" type="number" value="${defaultMax}" min="0" />
          </div>
        </div>
      </div>

      <button id="ap-submit" class="btn btn-emerald btn-full" type="button" style="padding:13px 16px;font-size:14.5px;">
        ${I(isEdit ? "check" : "play", 17)} ${isEdit ? "Save Changes" : "Start Auto Post"}
      </button>`,
      () => {
        const updateCounterBadge = () => {
          const badge = $("ap-selected-badge");
          if (!badge) return;
          if (pickMode === "all_groups") {
            const total = groupsList ? groupsList.length : 0;
            badge.textContent = total > 0 ? `Selected: All (${total} Groups)` : "Selected: All Groups";
          } else {
            badge.textContent = `Selected: ${selectedIds.size} Group${selectedIds.size === 1 ? "" : "s"}`;
          }
        };

        const renderGroupRows = () => {
          const listEl = $("ap-group-list");
          if (!listEl) return;
          if (loadingGroups) {
            listEl.innerHTML = `
              <div class="skeleton" style="height:52px;"></div>
              <div class="skeleton" style="height:52px;"></div>
              <div class="skeleton" style="height:52px;"></div>`;
            return;
          }
          if (!groupsList || groupsList.length === 0) {
            listEl.innerHTML = `<div class="empty-state" style="padding:18px 8px;">No groups found on your connected account. Join groups in Telegram or tap <strong>Refresh Groups</strong>.</div>`;
            updateCounterBadge();
            return;
          }

          const q = searchQuery.trim().toLowerCase();
          const filtered = q
            ? groupsList.filter((g) => {
                const t = String(g.title || "").toLowerCase();
                const u = String(g.username || "").toLowerCase();
                return t.includes(q) || u.includes(q) || String(g.index) === q;
              })
            : groupsList;

          if (!filtered.length) {
            listEl.innerHTML = `<div class="empty-state" style="padding:16px 8px;">No groups match "${esc(searchQuery)}".</div>`;
            updateCounterBadge();
            return;
          }

          listEl.innerHTML = filtered
            .map((g) => {
              const cid = Number(g.chat_id);
              const isSel = selectedIds.has(cid);
              const bg = groupAvatarColor(cid);
              const initials = groupInitials(g.title);
              const subParts = [];
              if (g.username) subParts.push(`@${g.username}`);
              if (g.members_count) subParts.push(`${g.members_count} members`);
              const subText = subParts.join(" · ") || "Private Group";
              const imgHtml = g.has_photo
                ? `<img src="${esc(groupPhotoSrc(g.photo_url))}" alt="" loading="lazy" onerror="this.remove()" />`
                : "";
              return `
                <div class="gp-row ${isSel ? "selected" : ""}" data-gid="${cid}">
                  <span class="gp-idx">#${esc(g.index)}</span>
                  <div class="gp-avatar" style="background:${bg};">
                    <span>${esc(initials)}</span>
                    ${imgHtml}
                  </div>
                  <div class="gp-info">
                    <div class="gp-title">${esc(g.title)}</div>
                    <div class="gp-sub">${esc(subText)}</div>
                  </div>
                  <span class="gp-check">${isSel ? I("check", 13) : ""}</span>
                </div>`;
            })
            .join("");

          listEl.querySelectorAll(".gp-row").forEach((row) => {
            row.addEventListener("click", () => {
              const cid = Number(row.getAttribute("data-gid"));
              if (selectedIds.has(cid)) selectedIds.delete(cid);
              else selectedIds.add(cid);
              haptic("light");
              row.classList.toggle("selected", selectedIds.has(cid));
              const chk = row.querySelector(".gp-check");
              if (chk) chk.innerHTML = selectedIds.has(cid) ? I("check", 13) : "";
              updateCounterBadge();
            });
          });
          updateCounterBadge();
        };

        const fetchGroups = async (forceRefresh = false) => {
          if (loadingGroups) return;
          loadingGroups = true;
          renderGroupRows();
          try {
            const res = await api(`/account/groups${forceRefresh ? "?refresh=true" : ""}`);
            groupsList = res.groups || [];
            state.groups = groupsList;
          } catch (err) {
            toast(err.message, "error");
            groupsList = groupsList || [];
          } finally {
            loadingGroups = false;
            renderGroupRows();
          }
        };

        // Preload groups right away so total count & picker are instant
        if (!groupsList) fetchGroups(false);
        else {
          renderGroupRows();
          updateCounterBadge();
        }

        const msgToggle = $("ap-toggle-msg");
        if (msgToggle) {
          msgToggle.addEventListener("click", () => {
            msgMode = msgMode === "saved" ? "quick" : "saved";
            $("ap-saved-wrap").classList.toggle("hidden", msgMode !== "saved");
            $("ap-quick-wrap").classList.toggle("hidden", msgMode !== "quick");
            msgToggle.textContent = msgMode === "saved" ? "Write new message" : "Pick saved message";
          });
        }

        $("ap-mode-all").addEventListener("click", () => {
          pickMode = "all_groups";
          $("ap-mode-all").classList.add("active");
          $("ap-mode-pick").classList.remove("active");
          $("ap-picker-wrap").classList.add("hidden");
          haptic("light");
          updateCounterBadge();
        });

        $("ap-mode-pick").addEventListener("click", () => {
          pickMode = "selected";
          $("ap-mode-pick").classList.add("active");
          $("ap-mode-all").classList.remove("active");
          $("ap-picker-wrap").classList.remove("hidden");
          haptic("light");
          if (!groupsList) fetchGroups(false);
          else renderGroupRows();
        });

        $("ap-search").addEventListener("input", (ev) => {
          searchQuery = ev.target.value || "";
          renderGroupRows();
        });

        $("ap-sel-all").addEventListener("click", () => {
          if (!groupsList) return;
          const q = searchQuery.trim().toLowerCase();
          groupsList.forEach((g) => {
            if (
              !q ||
              String(g.title || "").toLowerCase().includes(q) ||
              String(g.username || "").toLowerCase().includes(q)
            ) {
              selectedIds.add(Number(g.chat_id));
            }
          });
          haptic("light");
          renderGroupRows();
        });

        $("ap-clear-all").addEventListener("click", () => {
          selectedIds.clear();
          haptic("light");
          renderGroupRows();
        });

        $("ap-refresh-groups").addEventListener("click", () => {
          haptic("light");
          fetchGroups(true);
        });

        $("ap-toggle-manual").addEventListener("click", () => {
          showManual = !showManual;
          $("ap-manual-wrap").classList.toggle("hidden", !showManual);
        });

        $("ap-adv-toggle").addEventListener("click", () => {
          advOpen = !advOpen;
          $("ap-adv-body").classList.toggle("hidden", !advOpen);
          $("ap-adv-arrow").innerHTML = advOpen ? "&#9652;" : "&#9662;";
        });

        $("ap-submit").addEventListener("click", async (e) => {
          const quickText = msgMode === "quick" ? ($("ap-quick-text").value || "").trim() : "";
          const tplId = msgMode === "saved" ? ($("ap-tpl") ? $("ap-tpl").value : "") : null;
          if (msgMode === "quick" && !quickText) {
            return toast("Please write a message to post.", "error");
          }
          if (msgMode === "saved" && !tplId) {
            return toast("Please choose a saved message.", "error");
          }

          const manualRaw = ($("ap-manual-input").value || "").trim();
          const manualGroups = manualRaw
            ? manualRaw.split(/[\n,]+/).map((s) => s.trim()).filter(Boolean)
            : [];

          if (pickMode === "selected" && selectedIds.size === 0 && manualGroups.length === 0) {
            return toast("Select at least 1 group or switch to Auto Select All.", "error");
          }

          const btn = e.currentTarget;
          btn.disabled = true;
          try {
            const payload = {
              name: ($("ap-name").value || "").trim(),
              template_id: tplId,
              quick_message_text: quickText || null,
              target_mode: pickMode,
              selected_group_ids: pickMode === "selected" ? Array.from(selectedIds) : [],
              manual_groups: manualGroups,
              delay_seconds: Math.max(5, Number($("ap-delay").value) || 30),
              repeat_interval_minutes: Math.max(0, Number($("ap-repeat").value ?? 15)),
              max_groups: Math.max(0, Number($("ap-max").value) || 0),
              auto_start: !isEdit,
            };
            if (isEdit) {
              await api(`/campaigns/${existing.id}`, { method: "PUT", body: payload });
              toast("Auto Post updated!", "success");
            } else {
              await api("/campaigns", { method: "POST", body: payload });
              toast("Auto Post started!", "success");
            }
            state.templates = null;
            closeSheet();
            await loadAndRenderCampaigns();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      }
    );
  }

  async function loadAndRenderSchedules() {
    try {
      const [scData, tplData] = await Promise.all([
        api("/schedules"),
        state.templates ? Promise.resolve(state.templates) : api("/templates"),
      ]);
      state.schedules = scData;
      state.templates = tplData;

      if (scData.locked) {
        $("cmp-pane").innerHTML = `
          <div class="lock-card">
            <div class="lock-icon-wrap">${I("lock", 24)}</div>
            <h3 style="margin:0 0 6px;font-size:16px;">Scheduled Posts — Premium Feature</h3>
            <p style="margin:0 0 16px;color:var(--text-muted);font-size:13px;">Automate one-time and recurring scheduled posts by upgrading to Premium or Ultra.</p>
            <button id="btn-unlock-sched" class="btn btn-blue" type="button">${I("crown", 16)} Unlock with Premium</button>
          </div>`;
        $("btn-unlock-sched").addEventListener("click", () => { state.tab = "plans"; render(); });
        return;
      }

      const list = scData.schedules || [];
      $("cmp-pane").innerHTML = `
        <button id="btn-new-sched" class="btn btn-blue btn-full" style="margin-bottom:12px;" type="button">${I("plus", 16)} New Scheduled Post</button>
        ${list.length === 0
          ? `<div class="empty-state">No active scheduled posts.</div>`
          : list.map((s) => `
              <div class="item-card">
                <div class="item-top">
                  <div>
                    <div class="item-title">Message ${esc(s.template_id)}</div>
                    <div class="mono" style="color:var(--text-muted);">Chat: ${esc(s.target_chat_id)}</div>
                  </div>
                  <button class="btn btn-danger-outline btn-sm" data-sdel="${esc(s.id)}">${I("trash", 13)}</button>
                </div>
                <div class="item-meta">
                  <span>${s.interval_minutes ? `Every ${s.interval_minutes} min` : `Run at: ${esc(s.run_at)}`}</span>
                </div>
              </div>`).join("")}`;

      $("btn-new-sched").addEventListener("click", openNewScheduleSheet);
      $("cmp-pane").querySelectorAll("[data-sdel]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            await api(`/schedules/${btn.dataset.sdel}`, { method: "DELETE" });
            toast("Scheduled post removed", "success");
            await loadAndRenderSchedules();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      $("cmp-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function openNewScheduleSheet() {
    const tpls = (state.templates && state.templates.templates) || [];
    if (!tpls.length) return toast("Save a Message first.", "error");
    const opts = tpls.map((t) => `<option value="${esc(t.id)}">${esc(t.id)} — ${esc(String(t.text || "").slice(0, 38))}</option>`).join("");
    openSheet(
      "New Scheduled Post",
      `
      <div class="field"><label>Choose Message</label><select id="s-tpl" class="select">${opts}</select></div>
      <div class="field"><label>Target Chat ID (e.g. -1001234567890)</label><input id="s-chat" class="input mono" type="number" placeholder="-1001234567890" /></div>
      <div class="field"><label>Interval Minutes (for recurring) — OR leave empty for one-time</label><input id="s-int" class="input mono" type="number" min="1" placeholder="60" /></div>
      <div class="field"><label>One-Time Run At (YYYY-MM-DD HH:MM)</label><input id="s-run" class="input mono" placeholder="2026-12-01 18:30" /></div>
      <button id="s-submit" class="btn btn-emerald btn-full" type="button">${I("clock", 16)} Save Schedule</button>`,
      () => {
        $("s-submit").addEventListener("click", async (e) => {
          const chatId = Number($("s-chat").value);
          const interval = Number($("s-int").value) || null;
          const runAt = $("s-run").value.trim() || null;
          if (!chatId) return toast("Enter a valid numeric Target Chat ID.", "error");
          e.currentTarget.disabled = true;
          try {
            await api("/schedules", {
              method: "POST",
              body: { template_id: $("s-tpl").value, target_chat_id: chatId, interval_minutes: interval, run_at: runAt },
            });
            closeSheet();
            toast("Scheduled post saved!", "success");
            await loadAndRenderSchedules();
          } catch (err) {
            toast(err.message, "error");
            e.currentTarget.disabled = false;
          }
        });
      }
    );
  }

  // =========================================================================
  // TAB 4: MY MESSAGES & AUTO-REPLIES
  // =========================================================================

  async function renderTemplatesTab() {
    const sub = state.subTab.templates;
    $("app-root").innerHTML = `
      <div class="segmented">
        <button class="seg-btn ${sub === "templates" ? "active" : ""}" data-sub="templates" type="button">My Messages</button>
        <button class="seg-btn ${sub === "autoreplies" ? "active" : ""}" data-sub="autoreplies" type="button">Auto-Replies</button>
      </div>
      <div id="tpl-pane"><div class="skeleton" style="height:120px;"></div></div>`;

    document.querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.subTab.templates = b.getAttribute("data-sub");
        haptic("light");
        renderTemplatesTab();
      });
    });

    if (sub === "templates") await loadAndRenderTemplates();
    else await loadAndRenderAutoReplies();
  }

  async function loadAndRenderTemplates() {
    try {
      const data = await api("/templates");
      state.templates = data;
      const list = data.templates || [];
      const maxT = data.max_templates || 2;
      const pct = Math.min(100, Math.round((list.length / Math.max(1, maxT)) * 100));

      $("tpl-pane").innerHTML = `
        <div class="card">
          <div class="card-header" style="margin-bottom:6px;">
            <span style="font-weight:700;">My Messages</span>
            <span class="mono">${list.length} / ${maxT}</span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
          <button id="btn-new-tpl" class="btn btn-blue btn-full" style="margin-top:10px;" type="button">${I("plus", 16)} + Save New Message</button>
        </div>
        ${list.length === 0
          ? `<div class="empty-state">No saved messages yet. Tap <strong>+ Save New Message</strong> to save a post for Auto Post.</div>`
          : list.map((t) => `
              <div class="item-card">
                <div class="item-top">
                  <span class="pill pill-blue mono">${esc(t.id)}</span>
                  <button class="btn btn-danger-outline btn-sm" data-tdel="${esc(t.id)}">${I("trash", 13)}</button>
                </div>
                <div style="font-size:13px;color:var(--text-muted);white-space:pre-wrap;word-break:break-word;">${esc(String(t.text || "").slice(0, 220))}${String(t.text || "").length > 220 ? "..." : ""}</div>
              </div>`).join("")}`;

      $("btn-new-tpl").addEventListener("click", () => {
        openSheet(
          "Save New Message",
          `<div class="field"><label>Message Text</label><textarea id="t-text" class="textarea" placeholder="Write the message you want to post to groups..."></textarea></div>
           <button id="t-save" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Save Message</button>`,
          () => {
            $("t-save").addEventListener("click", async (e) => {
              const text = $("t-text").value.trim();
              if (!text) return toast("Message text cannot be empty.", "error");
              e.currentTarget.disabled = true;
              try {
                await api("/templates", { method: "POST", body: { text } });
                closeSheet();
                toast("Message saved!", "success");
                await loadAndRenderTemplates();
              } catch (err) {
                toast(err.message, "error");
                e.currentTarget.disabled = false;
              }
            });
          }
        );
      });

      $("tpl-pane").querySelectorAll("[data-tdel]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            await api(`/templates/${btn.dataset.tdel}`, { method: "DELETE" });
            toast("Message deleted", "success");
            await loadAndRenderTemplates();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      $("tpl-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  async function loadAndRenderAutoReplies() {
    try {
      const [arData, tplData] = await Promise.all([
        api("/auto-replies"),
        state.templates ? Promise.resolve(state.templates) : api("/templates"),
      ]);
      state.autoReplies = arData;
      state.templates = tplData;

      if (arData.locked) {
        $("tpl-pane").innerHTML = `
          <div class="lock-card">
            <div class="lock-icon-wrap">${I("crown", 24)}</div>
            <h3 style="margin:0 0 6px;font-size:16px;">Auto-Replies Suite — Ultra Exclusive</h3>
            <p style="margin:0 0 16px;color:var(--text-muted);font-size:13px;">Unlock Mention, Welcome, Offline Auto-Replies, and Keyword Triggers with Ultra Premium.</p>
            <button id="btn-unlock-ar" class="btn btn-gold" type="button">${I("crown", 16)} Upgrade to Ultra</button>
          </div>`;
        $("btn-unlock-ar").addEventListener("click", () => { state.tab = "plans"; render(); });
        return;
      }

      const s = arData.settings || {};
      const kws = arData.keywords || [];
      const tpls = (tplData && tplData.templates) || [];
      const tplOpts = (sel) =>
        `<option value="">— Select Template —</option>` +
        tpls.map((t) => `<option value="${esc(t.id)}" ${t.id === sel ? "selected" : ""}>${esc(t.id)} — ${esc(String(t.text || "").slice(0, 30))}</option>`).join("");

      $("tpl-pane").innerHTML = `
        <div class="card">
          <div class="card-header"><h3 class="card-title">${I("bot", 17)} Smart Auto-Replies</h3></div>
          <div class="toggle-row">
            <div><div style="font-weight:600;">Mention Auto-Reply</div><div style="font-size:11.5px;color:var(--text-dim);">Reply when tagged in groups</div></div>
            <label class="switch"><input id="sw-mention" type="checkbox" ${s.mention_enabled ? "checked" : ""} /><span class="slider"></span></label>
          </div>
          <div class="field" style="margin-top:8px;"><select id="sel-mention" class="select">${tplOpts(s.mention_template_id)}</select></div>

          <div class="toggle-row">
            <div><div style="font-weight:600;">Welcome Auto-Reply</div><div style="font-size:11.5px;color:var(--text-dim);">Greet first-time DM senders</div></div>
            <label class="switch"><input id="sw-welcome" type="checkbox" ${s.welcome_enabled ? "checked" : ""} /><span class="slider"></span></label>
          </div>
          <div class="field" style="margin-top:8px;"><select id="sel-welcome" class="select">${tplOpts(s.welcome_template_id)}</select></div>

          <div class="toggle-row">
            <div><div style="font-weight:600;">Offline Auto-Reply</div><div style="font-size:11.5px;color:var(--text-dim);">Auto-respond while away</div></div>
            <label class="switch"><input id="sw-offline" type="checkbox" ${s.offline_enabled ? "checked" : ""} /><span class="slider"></span></label>
          </div>
          <div class="field" style="margin-top:8px;"><select id="sel-offline" class="select">${tplOpts(s.offline_template_id)}</select></div>

          <button id="btn-save-ar" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Save Auto-Reply Settings</button>
        </div>

        <div class="card">
          <div class="card-header">
            <h3 class="card-title">${I("bolt", 17)} Keyword Rules (${kws.length})</h3>
            <button id="btn-add-kw" class="btn btn-blue btn-sm" type="button">${I("plus", 14)} Add</button>
          </div>
          ${kws.length === 0
            ? `<div class="empty-state" style="padding:14px 0;">No keyword rules yet.</div>`
            : kws.map((k) => `
                <div class="copy-box">
                  <div style="min-width:0;">
                    <div style="font-weight:600;font-size:13px;">"${esc(k.trigger_text)}"</div>
                    <div class="mono" style="color:var(--text-dim);">Reply TPL: ${esc(k.template_id)}</div>
                  </div>
                  <button class="btn btn-danger-outline btn-sm" data-kwdel="${esc(k.id)}">${I("trash", 13)}</button>
                </div>`).join("")}
        </div>`;

      $("btn-save-ar").addEventListener("click", async (e) => {
        e.currentTarget.disabled = true;
        try {
          await api("/auto-replies/settings", {
            method: "POST",
            body: {
              mention_enabled: $("sw-mention").checked,
              mention_template_id: $("sel-mention").value || null,
              welcome_enabled: $("sw-welcome").checked,
              welcome_template_id: $("sel-welcome").value || null,
              offline_enabled: $("sw-offline").checked,
              offline_template_id: $("sel-offline").value || null,
            },
          });
          toast("Auto-reply settings saved!", "success");
          e.currentTarget.disabled = false;
        } catch (err) {
          toast(err.message, "error");
          e.currentTarget.disabled = false;
        }
      });

      $("btn-add-kw").addEventListener("click", () => {
        openSheet(
          "Add Keyword Trigger",
          `<div class="field"><label>Trigger Keyword / Phrase</label><input id="kw-trig" class="input" placeholder="e.g. price" /></div>
           <div class="field"><label>Reply Text</label><textarea id="kw-reply" class="textarea" placeholder="Reply sent when keyword matches..."></textarea></div>
           <button id="kw-save" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Save Rule</button>`,
          () => {
            $("kw-save").addEventListener("click", async (e) => {
              const trigger = $("kw-trig").value.trim();
              const reply = $("kw-reply").value.trim();
              if (!trigger || !reply) return toast("Fill both trigger and reply text.", "error");
              e.currentTarget.disabled = true;
              try {
                await api("/auto-replies/keywords", {
                  method: "POST",
                  body: { trigger_text: trigger, reply_text: reply },
                });
                closeSheet();
                toast("Keyword rule added!", "success");
                await loadAndRenderAutoReplies();
              } catch (err) {
                toast(err.message, "error");
                e.currentTarget.disabled = false;
              }
            });
          }
        );
      });

      $("tpl-pane").querySelectorAll("[data-kwdel]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            await api(`/auto-replies/keywords/${btn.dataset.kwdel}`, { method: "DELETE" });
            toast("Keyword rule deleted", "success");
            await loadAndRenderAutoReplies();
          } catch (err) {
            toast(err.message, "error");
            btn.disabled = false;
          }
        });
      });
    } catch (err) {
      $("tpl-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  // =========================================================================
  // TAB 5: PLANS, PAYMENTS & REFERRALS
  // =========================================================================

  async function renderPlansTab() {
    const sub = state.subTab.plans;
    $("app-root").innerHTML = `
      <div class="segmented">
        <button class="seg-btn ${sub === "plans" ? "active" : ""}" data-sub="plans" type="button">Plans</button>
        <button class="seg-btn ${sub === "history" ? "active" : ""}" data-sub="history" type="button">Payments</button>
        <button class="seg-btn ${sub === "referrals" ? "active" : ""}" data-sub="referrals" type="button">Referrals</button>
      </div>
      <div id="plans-pane"><div class="skeleton" style="height:140px;"></div></div>`;

    document.querySelectorAll(".seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.subTab.plans = b.getAttribute("data-sub");
        haptic("light");
        renderPlansTab();
      });
    });

    if (sub === "plans") await loadAndRenderPlans();
    else if (sub === "history") await loadAndRenderHistory();
    else await loadAndRenderReferrals();
  }

  async function loadAndRenderPlans() {
    try {
      const data = await api("/plans");
      state.plans = data;
      const p = data.plans;
      const cur = data.current_plan;

      $("plans-pane").innerHTML = `
        <div class="plan-card featured">
          <div class="card-header" style="margin-bottom:4px;">
            <h3 class="card-title">${I("bolt", 17)} ${esc(p.premium.name)}</h3>
            ${cur === "premium" ? `<span class="pill pill-emerald">Current</span>` : `<span class="pill pill-blue">Popular</span>`}
          </div>
          <div class="plan-price">৳${p.premium.price_bdt} BDT <span style="font-size:13px;color:var(--text-muted);font-weight:500;">/ $${p.premium.price_usd} USD · ${p.premium.duration_days}d</span></div>
          <ul class="plan-features">
            <li>${I("check", 14)} ${p.premium.max_accounts} Telegram Account</li>
            <li>${I("check", 14)} Up to ${p.premium.max_templates} Saved Messages</li>
            <li>${I("check", 14)} Up to ${p.premium.max_campaigns} Auto Posts</li>
            <li>${I("check", 14)} Scheduled Posts Unlocked</li>
          </ul>
          <button class="btn btn-blue btn-full" data-buy="premium" type="button">${I("wallet", 16)} Upgrade to Premium</button>
        </div>

        <div class="plan-card ultra">
          <div class="card-header" style="margin-bottom:4px;">
            <h3 class="card-title">${I("crown", 17)} ${esc(p.ultra.name)}</h3>
            ${cur === "ultra" ? `<span class="pill pill-emerald">Current</span>` : `<span class="pill pill-gold">Full Suite</span>`}
          </div>
          <div class="plan-price">৳${p.ultra.price_bdt} BDT <span style="font-size:13px;color:var(--text-muted);font-weight:500;">/ $${p.ultra.price_usd} USD · ${p.ultra.duration_days}d</span></div>
          <ul class="plan-features">
            <li>${I("check", 14)} Up to ${p.ultra.max_accounts} Telegram Accounts</li>
            <li>${I("check", 14)} Up to ${p.ultra.max_templates} Messages & ${p.ultra.max_campaigns} Auto Posts</li>
            <li>${I("check", 14)} Scheduled Posts + Full Auto-Replies Suite</li>
            <li>${I("check", 14)} Mention, Welcome, Offline & Keyword Bots</li>
          </ul>
          <button class="btn btn-gold btn-full" data-buy="ultra" type="button">${I("crown", 16)} Upgrade to Ultra Premium</button>
        </div>`;

      $("plans-pane").querySelectorAll("[data-buy]").forEach((btn) => {
        btn.addEventListener("click", () => openCheckoutSheet(btn.dataset.buy));
      });
    } catch (err) {
      $("plans-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function openCheckoutSheet(planKey) {
    const methods = (state.plans && state.plans.payment_methods) || [];
    const plan = state.plans.plans[planKey];
    if (!methods.length) return toast("No payment methods configured by admin yet.", "error");

    let selected = methods[0];
    const renderBody = () => {
      const amt = selected.currency === "BDT" ? `৳${plan.price_bdt} BDT` : `$${plan.price_usd} USD`;
      return `
        <div class="field">
          <label>Select Payment Method</label>
          <select id="pay-method" class="select">
            ${methods.map((m) => `<option value="${esc(m.key)}" ${m.key === selected.key ? "selected" : ""}>${esc(m.label)} (${esc(m.currency)})</option>`).join("")}
          </select>
        </div>
        <div style="font-size:12px;color:var(--text-muted);">Send <strong style="color:var(--text);">${esc(amt)}</strong> to:</div>
        <div class="copy-box">
          <span class="copy-text" id="pay-addr">${esc(selected.details)}</span>
          <button id="btn-copy-addr" class="btn btn-ghost btn-sm" type="button">${I("copy", 14)} Copy</button>
        </div>
        <div class="field" style="margin-top:12px;">
          <label>Transaction ID (TrxID / TxHash)</label>
          <input id="pay-trx" class="input mono" placeholder="Paste TrxID or TxHash here" />
        </div>
        <button id="pay-submit" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Submit Payment Proof</button>`;
    };

    const bind = () => {
      $("pay-method").addEventListener("change", (ev) => {
        selected = methods.find((m) => m.key === ev.target.value) || methods[0];
        $("sheet-body").innerHTML = renderBody();
        bind();
      });
      $("btn-copy-addr").addEventListener("click", () => copyText(selected.details, selected.label));
      $("pay-submit").addEventListener("click", async (e) => {
        const trx = $("pay-trx").value.trim();
        if (trx.length < 2) return toast("Enter your Transaction ID / TxHash.", "error");
        e.currentTarget.disabled = true;
        try {
          await api("/payments/submit", {
            method: "POST",
            body: { plan_type: planKey, payment_method: selected.key, trx_id: trx },
          });
          closeSheet();
          toast("Payment submitted! Admin notified for approval.", "success");
          state.subTab.plans = "history";
          renderPlansTab();
        } catch (err) {
          toast(err.message, "error");
          e.currentTarget.disabled = false;
        }
      });
    };

    openSheet(`Checkout — ${plan.name}`, renderBody(), bind);
  }

  async function loadAndRenderHistory() {
    try {
      const data = await api("/payments/history");
      const rows = data.payments || [];
      $("plans-pane").innerHTML = rows.length === 0
        ? `<div class="empty-state">No payment requests submitted yet.</div>`
        : rows.map((r) => {
            const st = String(r.status || "pending").toLowerCase();
            const cls = st === "approved" ? "pill-emerald" : st === "rejected" ? "pill-crimson" : "pill-gold";
            return `
              <div class="item-card">
                <div class="item-top">
                  <div>
                    <div class="item-title">${esc(String(r.plan_type || "").toUpperCase())} · ${esc(r.amount_display)}</div>
                    <div class="mono" style="color:var(--text-dim);">${esc(r.id)} · ${esc(r.payment_method)}</div>
                  </div>
                  <span class="pill ${cls}">${esc(st.toUpperCase())}</span>
                </div>
                <div class="mono" style="font-size:11.5px;color:var(--text-muted);">TrxID: ${esc(r.trx_id || "—")}</div>
              </div>`;
          }).join("");
    } catch (err) {
      $("plans-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  async function loadAndRenderReferrals() {
    try {
      const d = await api("/referrals");
      const req = Math.max(1, Number(d.referrals_required) || 5);
      const prog = Number(d.referral_count || 0) % req;
      const pct = Math.round((prog / req) * 100);

      $("plans-pane").innerHTML = `
        <div class="card card-hero">
          <div class="card-header">
            <h3 class="card-title">${I("users", 18)} Refer & Earn Free ${esc(String(d.reward_plan || "Premium").toUpperCase())}</h3>
            <span class="pill pill-emerald">+${d.reward_days}d / ${req} refs</span>
          </div>
          <p style="margin:0 0 12px;font-size:13px;color:var(--text-muted);">
            Invite ${req} friends who join our official channel and earn <strong>${d.reward_days} days</strong> of free ${esc(d.reward_plan)} automatically.
          </p>
          <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--text-muted);">
            <span>Current Milestone</span>
            <span class="mono" style="color:var(--text);">${prog} / ${req} verified</span>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${pct}%"></div></div>
          <div style="font-size:11.5px;color:var(--text-dim);margin-bottom:12px;">
            Total Verified Referrals: ${d.referral_count} · Rewards Claimed: ${d.referral_rewards_claimed}
          </div>
          <div class="copy-box">
            <span class="copy-text">${esc(d.referral_link)}</span>
            <button id="btn-copy-ref" class="btn btn-ghost btn-sm" type="button">${I("copy", 14)} Copy</button>
          </div>
          <button id="btn-share-ref" class="btn btn-blue btn-full" style="margin-top:8px;" type="button">${I("share", 16)} Share Invite Link</button>
        </div>`;

      $("btn-copy-ref").addEventListener("click", () => copyText(d.referral_link, "Referral link"));
      $("btn-share-ref").addEventListener("click", () => {
        const shareUrl = `https://t.me/share/url?url=${encodeURIComponent(d.referral_link)}&text=${encodeURIComponent("Automate Telegram with NexaPilot! Join with my link and claim a free 7-day trial:")}`;
        if (tg && tg.openTelegramLink) tg.openTelegramLink(shareUrl);
        else window.open(shareUrl, "_blank");
      });
    } catch (err) {
      $("plans-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  // =========================================================================
  // AI AGENT HUB (CHAT CONSOLE, PERSONA & RULES FORM, 7-PERMISSION MATRIX)
  // =========================================================================

  async function renderAgentTab() {
    const sub = state.subTab.agent || "chat";
    $("app-root").innerHTML = `
      <div class="card-header" style="margin-bottom:10px;">
        <h3 class="card-title">${I("bot", 18)} NexaPilot AI Agent</h3>
        <button id="agent-back-home" class="btn btn-ghost btn-sm" type="button">Dashboard</button>
      </div>
      <div class="segmented">
        <button class="seg-btn ${sub === "chat" ? "active" : ""}" data-asub="chat" type="button">Chat</button>
        <button class="seg-btn ${sub === "jobs" ? "active" : ""}" data-asub="jobs" type="button">Routines</button>
        <button class="seg-btn ${sub === "persona" ? "active" : ""}" data-asub="persona" type="button">Persona</button>
        <button class="seg-btn ${sub === "perms" ? "active" : ""}" data-asub="perms" type="button">Permissions</button>
      </div>
      <div id="agent-pane"><div class="skeleton" style="height:180px;"></div></div>`;

    $("agent-back-home").addEventListener("click", () => {
      state.tab = "dashboard";
      render();
    });
    document.querySelectorAll("[data-asub]").forEach((b) => {
      b.addEventListener("click", () => {
        state.subTab.agent = b.getAttribute("data-asub");
        haptic("light");
        renderAgentTab();
      });
    });

    try {
      const [cfgData, logsData, jobsData] = await Promise.all([
        api("/agent/config"),
        sub === "chat" ? api("/agent/logs?limit=8") : Promise.resolve(state.agentLogs || { logs: [] }),
        sub === "jobs" ? api("/agent/jobs") : Promise.resolve(state.agentJobs || { jobs: [] }),
      ]);
      state.agentData = cfgData;
      if (sub === "chat") state.agentLogs = logsData;
      if (sub === "jobs") state.agentJobs = jobsData;

      if (sub === "chat") renderAgentChatPane(cfgData, logsData.logs || []);
      else if (sub === "jobs") renderAgentJobsPane(jobsData.jobs || []);
      else if (sub === "persona") renderAgentPersonaPane(cfgData);
      else renderAgentPermsPane(cfgData);
    } catch (err) {
      $("agent-pane").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function formatShortTime(isoStr) {
    if (!isoStr) return "—";
    try {
      const d = new Date(isoStr);
      if (Number.isNaN(d.getTime())) return "—";
      return d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    } catch {
      return "—";
    }
  }

  function renderAgentJobsPane(jobs) {
    const activeCount = jobs.filter((j) => j.status === "active").length;
    const listHtml =
      jobs.length === 0
        ? `<div class="empty-state" style="padding:26px 14px;">
             ${I("clock", 26)}<br/>
             <strong>No Scheduled Routines Yet</strong><br/>
             <span style="font-size:12px;color:var(--text-dim);">
               Tell your AI Agent to repeat any forward, group post, or daily bot task (e.g. "Forward https://t.me/Channel/17 to @MyGroup every 10 minutes, not now").
             </span>
           </div>`
        : jobs
            .map((j) => {
              const isDirect = j.execution_mode === "direct_tool";
              const st = String(j.status || "paused").toLowerCase();
              const stCls =
                st === "active"
                  ? "pill-emerald"
                  : st === "paused"
                    ? "pill-blue"
                    : st === "completed"
                      ? "pill-gold"
                      : "pill-crimson";
              const modeBadge = isDirect
                ? `<span class="pill pill-emerald">${I("bolt", 11)} Direct Tool</span>`
                : `<span class="pill pill-blue">${I("bot", 11)} AI Routine</span>`;
              const schedPill = `<span class="pill pill-gold">${I("clock", 11)} ${esc(j.schedule_label || j.schedule_type || "")}</span>`;
              const runs = j.max_runs ? `${j.run_count || 0}/${j.max_runs}` : `${j.run_count || 0}`;
              const nextStr = st === "active" ? formatShortTime(j.next_run_at) : "Paused";
              const errNote = j.last_error
                ? `<div class="job-error-note">${I("alert", 12)} ${esc(j.last_error)}</div>`
                : "";

              const toggleBtn =
                st === "active"
                  ? `<button class="btn btn-blue btn-sm" data-jact="pause" data-jid="${esc(j.id)}" type="button">${I("pause", 13)} Pause</button>`
                  : `<button class="btn btn-emerald btn-sm" data-jact="resume" data-jid="${esc(j.id)}" type="button">${I("play", 13)} Resume</button>`;

              return `
                <div class="item-card job-card">
                  <div class="item-top" style="margin-bottom:6px;">
                    <div style="min-width:0;">
                      <div class="job-title">${esc(j.title || j.id)}</div>
                      <div class="mono" style="font-size:11px;color:var(--text-dim);">${esc(j.id)}${j.tool_name ? ` · ${esc(j.tool_name)}` : ""}</div>
                    </div>
                    <span class="pill ${stCls}">${esc(st.toUpperCase())}</span>
                  </div>
                  <div class="job-badges">
                    ${modeBadge}
                    ${schedPill}
                  </div>
                  <div class="job-meta-row">
                    <span>Runs: <strong>${esc(runs)}</strong></span>
                    <span>Next: <strong>${esc(nextStr)}</strong></span>
                  </div>
                  ${errNote}
                  <div class="job-actions">
                    ${toggleBtn}
                    <button class="btn btn-ghost btn-sm" data-jact="run_now" data-jid="${esc(j.id)}" type="button">${I("bolt", 13)} Run Now</button>
                    <button class="btn btn-crimson btn-sm" data-jact="delete" data-jid="${esc(j.id)}" type="button">${I("trash", 13)} Delete</button>
                  </div>
                </div>`;
            })
            .join("");

    $("agent-pane").innerHTML = `
      <div class="card-header" style="margin-bottom:10px;">
        <span class="pill pill-blue">${I("clock", 12)} ${activeCount} Active · ${jobs.length} Total</span>
        <button id="btn-jobs-refresh" class="btn btn-ghost btn-sm" type="button">${I("refresh", 13)} Refresh</button>
      </div>
      ${listHtml}`;

    const refBtn = $("btn-jobs-refresh");
    if (refBtn) {
      refBtn.addEventListener("click", () => {
        haptic("light");
        renderAgentTab();
      });
    }

    document.querySelectorAll("[data-jact]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const jid = btn.getAttribute("data-jid");
        const act = btn.getAttribute("data-jact");
        if (act === "delete" && !window.confirm(`Delete scheduled routine ${jid}?`)) return;
        btn.disabled = true;
        try {
          const res = await api(`/agent/jobs/${encodeURIComponent(jid)}/${encodeURIComponent(act)}`, {
            method: "POST",
          });
          haptic("medium");
          toast(res.message || `Updated ${jid}`, "success");
          await renderAgentTab();
        } catch (err) {
          toast(err.message || "Action failed", "error");
          btn.disabled = false;
        }
      });
    });
  }

  function renderAgentChatPane(data, logs) {
    const cfg = data.config || {};
    const isDemoMode = !data.is_active || !data.can_use_agent_task;

    const msgsHtml =
      state.agentMessages.length === 0
        ? `<div class="empty-state" style="padding:28px 10px;">
             Chat with <strong>${esc(cfg.agent_name || "Nexa Agent")}</strong> in Bangla, Banglish, or English.<br/>
             <span style="font-size:12px;color:var(--text-dim);">${
               isDemoMode
                 ? `e.g. "NexaPilot কীভাবে কাজ করে?", "Show plans & bKash number", or "How do I start my 7-day Free Trial?"`
                 : `e.g. "এই মেসেজটা বাই-সেল গ্রুপে পাঠাও", "Check my health & Auto Posts", or "Turn on group posting"`
             }</span>
           </div>`
        : state.agentMessages
            .map((m) => {
              const pills = (m.tool_events || [])
                .map(
                  (ev) =>
                    `<span class="tool-pill ${ev.ok ? "" : "denied"}">${ev.ok ? I("check", 11) : I("lock", 11)} ${esc(ev.tool)}</span>`
                )
                .join("");
              return `<div class="chat-bubble ${m.role}">${esc(m.text)}${pills ? `<div class="tool-pills">${pills}</div>` : ""}</div>`;
            })
            .join("");

    $("agent-pane").innerHTML = `
      ${
        isDemoMode
          ? `<div class="demo-banner">
               <div>
                 <strong>Helper &amp; Demo Chat Mode</strong><br/>
                 <span>Chat freely! ${!data.trial_claimed ? "Claim your 7-day Free Trial" : "Upgrade"} to unlock group Auto Posting.</span>
               </div>
               <button id="btn-agent-demo-upgrade" class="btn btn-blue btn-sm" type="button">${!data.trial_claimed ? "Free Trial" : "Plans"}</button>
             </div>`
          : ""
      }
      <div class="card" style="padding:12px;">
        <div class="card-header" style="margin-bottom:8px;">
          <span class="pill ${isDemoMode ? "pill-blue" : "pill-emerald"}">${esc(cfg.agent_name || "Nexa Agent")} · ${isDemoMode ? "Helper Demo" : (data.effective_plan === "trial" ? "Trial Active" : "Ready")}</span>
          <button id="btn-agent-clear" class="btn btn-ghost btn-sm" type="button">${I("trash", 12)} Clear</button>
        </div>
        <div id="agent-feed" class="chat-feed">${msgsHtml}</div>
        <div class="chat-composer">
          <input id="agent-input" class="input" placeholder="${isDemoMode ? "Ask anything about NexaPilot..." : "Tell your AI Agent what to do..."}" />
          <button id="agent-send" class="btn btn-blue btn-icon" type="button" aria-label="Send">${I("send", 16)}</button>
        </div>
      </div>
      <div class="section-label">Recent Agent Action Logs</div>
      ${logs.length === 0
        ? `<div class="empty-state" style="padding:14px;">No tool actions recorded yet.</div>`
        : logs
            .map((l) => {
              const cls = l.status === "success" ? "pill-emerald" : l.status === "denied" ? "pill-crimson" : "pill-gold";
              return `
                <div class="item-card" style="padding:11px 13px;">
                  <div class="item-top" style="margin-bottom:4px;">
                    <span class="mono" style="font-weight:700;color:var(--text);">${esc(l.tool_name)}</span>
                    <span class="pill ${cls}">${esc(String(l.status || "").toUpperCase())}</span>
                  </div>
                  <div style="font-size:12px;color:var(--text-muted);">${esc(l.result_summary || "")}</div>
                </div>`;
            })
            .join("")}`;

    const demoBtn = $("btn-agent-demo-upgrade");
    if (demoBtn) {
      demoBtn.addEventListener("click", () => {
        if (!data.trial_claimed) {
          state.skipTrialGate = false;
          render();
        } else {
          state.tab = "plans";
          render();
        }
      });
    }

    const feed = $("agent-feed");
    if (feed) feed.scrollTop = feed.scrollHeight;

    $("btn-agent-clear").addEventListener("click", async () => {
      await api("/agent/memory/clear", { method: "POST" });
      state.agentMessages = [];
      toast("Agent conversation memory cleared", "success");
      renderAgentChatPane(data, logs);
    });

    const sendNow = async () => {
      const inp = $("agent-input");
      const text = inp.value.trim();
      if (!text) return;
      inp.value = "";
      state.agentMessages.push({ role: "user", text });
      renderAgentChatPane(data, logs);
      const sendBtn = $("agent-send");
      if (sendBtn) sendBtn.disabled = true;
      try {
        const res = await api("/agent/chat", { method: "POST", body: { message: text } });
        state.agentMessages.push({
          role: "assistant",
          text: res.reply || "Done.",
          tool_events: res.tool_events || [],
        });
        const freshLogs = await api("/agent/logs?limit=8");
        state.agentLogs = freshLogs;
        renderAgentChatPane(data, freshLogs.logs || []);
      } catch (err) {
        state.agentMessages.push({ role: "assistant", text: `Error: ${err.message}` });
        renderAgentChatPane(data, logs);
      }
    };

    $("agent-send").addEventListener("click", sendNow);
    $("agent-input").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") sendNow();
    });
  }

  function renderAgentPersonaPane(data) {
    const cfg = data.config || {};
    const excl = Array.isArray(cfg.excluded_chats) ? cfg.excluded_chats.join(", ") : "";
    const sp = cfg.system_prompt || "";
    const cr = cfg.custom_rules || "";

    $("agent-pane").innerHTML = `
      <div class="card">
        <div class="toggle-row" style="padding-top:0;">
          <div>
            <div style="font-weight:700;">Enable AI Agent (Master Switch)</div>
            <div style="font-size:11.5px;color:var(--text-dim);">Allow Agent Task Console & permitted automations</div>
          </div>
          <label class="switch"><input id="ag-enabled" type="checkbox" ${cfg.enabled ? "checked" : ""} /><span class="slider"></span></label>
        </div>
        <div class="toggle-row">
          <div>
            <div style="font-weight:700;">Autonomous Incoming Reply ${data.can_use_agent_autonomous ? "" : '<span class="pill pill-gold" style="margin-left:4px;">Ultra</span>'}</div>
            <div style="font-size:11.5px;color:var(--text-dim);">Auto-reply to incoming DMs & group mentions</div>
          </div>
          <label class="switch"><input id="ag-auto" type="checkbox" ${cfg.auto_reply_enabled ? "checked" : ""} ${data.can_use_agent_autonomous ? "" : "disabled"} /><span class="slider"></span></label>
        </div>
        <div class="toggle-row">
          <div>
            <div style="font-weight:700;">Voice Replies (Edge TTS)</div>
            <div style="font-size:11.5px;color:var(--text-dim);">Synthesize & send Bangla/English voice notes</div>
          </div>
          <label class="switch"><input id="ag-voice" type="checkbox" ${cfg.voice_reply_enabled ? "checked" : ""} /><span class="slider"></span></label>
        </div>
      </div>

      <div class="card">
        <div class="field">
          <label for="ag-name">Agent Name</label>
          <input id="ag-name" class="input" maxlength="60" value="${esc(cfg.agent_name || "Nexa Agent")}" />
        </div>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
          <div class="field">
            <label for="ag-tone">Tone Preset</label>
            <select id="ag-tone" class="select">
              ${["professional", "friendly", "sales", "concise", "custom"]
                .map((t) => `<option value="${t}" ${cfg.tone_style === t ? "selected" : ""}>${t[0].toUpperCase() + t.slice(1)}</option>`)
                .join("")}
            </select>
          </div>
          <div class="field">
            <label for="ag-lang">Response Language</label>
            <select id="ag-lang" class="select">
              <option value="auto" ${cfg.response_language === "auto" ? "selected" : ""}>Auto Match</option>
              <option value="bn" ${cfg.response_language === "bn" ? "selected" : ""}>Bangla</option>
              <option value="en" ${cfg.response_language === "en" ? "selected" : ""}>English</option>
              <option value="banglish" ${cfg.response_language === "banglish" ? "selected" : ""}>Banglish</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label for="ag-tts">TTS Voice (Bangla / English)</label>
          <select id="ag-tts" class="select">
            <option value="bn-BD-PradeepNeural" ${cfg.tts_voice === "bn-BD-PradeepNeural" ? "selected" : ""}>bn-BD-PradeepNeural (Bangla Male)</option>
            <option value="bn-BD-NabanitaNeural" ${cfg.tts_voice === "bn-BD-NabanitaNeural" ? "selected" : ""}>bn-BD-NabanitaNeural (Bangla Female)</option>
            <option value="en-US-AndrewNeural" ${cfg.tts_voice === "en-US-AndrewNeural" ? "selected" : ""}>en-US-AndrewNeural (English Male)</option>
            <option value="en-US-AvaNeural" ${cfg.tts_voice === "en-US-AvaNeural" ? "selected" : ""}>en-US-AvaNeural (English Female)</option>
          </select>
        </div>

        <div class="field">
          <div class="label-row">
            <label for="ag-prompt" style="margin:0;">System Prompt (Persona & Behavior)</label>
            <span id="cnt-prompt" class="char-count">${sp.length} / 3000</span>
          </div>
          <textarea id="ag-prompt" class="textarea" maxlength="3000" style="min-height:130px;" placeholder="Describe who your agent is, how it should greet people, and how it should represent you...">${esc(sp)}</textarea>
        </div>

        <div class="field">
          <div class="label-row">
            <label for="ag-rules" style="margin:0;">Custom Rules, FAQ & Boundaries</label>
            <span id="cnt-rules" class="char-count">${cr.length} / 3000</span>
          </div>
          <textarea id="ag-rules" class="textarea" maxlength="3000" style="min-height:130px;" placeholder="List explicit Do's, Don'ts, product prices, business hours, or escalation rules...">${esc(cr)}</textarea>
        </div>

        <div class="field">
          <label for="ag-excl">Excluded Chats (comma-separated chat IDs or @usernames)</label>
          <input id="ag-excl" class="input mono" value="${esc(excl)}" placeholder="@boss_username, -1001234567890" />
        </div>

        <button id="btn-save-agent" class="btn btn-emerald btn-full" type="button">${I("check", 16)} Save Agent Configuration</button>
      </div>`;

    $("ag-prompt").addEventListener("input", (e) => {
      $("cnt-prompt").textContent = `${e.target.value.length} / 3000`;
    });
    $("ag-rules").addEventListener("input", (e) => {
      $("cnt-rules").textContent = `${e.target.value.length} / 3000`;
    });

    $("btn-save-agent").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const res = await api("/agent/config", {
          method: "POST",
          body: {
            enabled: $("ag-enabled").checked,
            auto_reply_enabled: $("ag-auto").checked,
            voice_reply_enabled: $("ag-voice").checked,
            agent_name: $("ag-name").value.trim(),
            tone_style: $("ag-tone").value,
            response_language: $("ag-lang").value,
            tts_voice: $("ag-tts").value,
            system_prompt: $("ag-prompt").value,
            custom_rules: $("ag-rules").value,
            excluded_chats: $("ag-excl").value,
          },
        });
        state.agentData.config = res.config;
        toast("AI Agent configuration saved!", "success");
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });
  }

  function renderAgentPermsPane(data) {
    const cfg = data.config || {};
    const meta = data.permissions_meta || [];

    $("agent-pane").innerHTML = `
      <div class="card">
        <div class="card-header" style="margin-bottom:6px;">
          <h3 class="card-title">${I("shield", 17)} Security Permissions Matrix</h3>
          <span class="pill pill-blue">Server-Enforced</span>
        </div>
        <p style="margin:0 0 10px;font-size:12px;color:var(--text-muted);">
          Every tool checks these toggles server-side before executing. Changes save instantly.
        </p>
        ${meta
          .map(
            (p) => `
          <div class="toggle-row">
            <div style="padding-right:8px;">
              <div style="font-weight:700;font-size:13.5px;">${esc(p.label)}</div>
              <div style="font-size:11.5px;color:var(--text-dim);">${esc(p.description)}</div>
            </div>
            <label class="switch">
              <input type="checkbox" data-perm="${esc(p.key)}" ${cfg[p.key] ? "checked" : ""} />
              <span class="slider"></span>
            </label>
          </div>`
          )
          .join("")}
      </div>`;

    $("agent-pane").querySelectorAll("[data-perm]").forEach((cb) => {
      cb.addEventListener("change", async () => {
        const key = cb.getAttribute("data-perm");
        const val = cb.checked;
        haptic("light");
        try {
          const res = await api("/agent/config", { method: "POST", body: { [key]: val } });
          state.agentData.config = res.config;
          toast(`${key.replace("perm_", "").replace(/_/g, " ")} -> ${val ? "ON" : "OFF"}`, "success");
        } catch (err) {
          cb.checked = !val;
          toast(err.message, "error");
        }
      });
    });
  }

  // =========================================================================
  // PHASE 2: ESCROW DASHBOARD TAB (Admin Ledger + Owner Summary + SMS Match)
  // =========================================================================

  async function renderEscrowTab() {
    const root = $("app-root");
    root.innerHTML = `<div class="skeleton" style="height:120px;margin-bottom:12px;"></div><div class="kpi-grid"><div class="skeleton" style="height:84px;"></div><div class="skeleton" style="height:84px;"></div></div>`;
    try {
      const data = await api("/escrow/dashboard");
      const role = data.role || "user";
      const adm = data.admin_dashboard || null;
      const own = data.owner_summary || null;
      const daily = data.daily_report || null;
      let html = `<div class="section-head" style="margin-bottom:12px;"><div><h2 style="margin:0;font-size:18px;">Escrow Dashboard</h2><div style="font-size:12px;color:var(--text-muted);">Role: ${esc(role.toUpperCase())} • Fee: ≤1,000৳ = 20৳, &gt;1,000৳ = 2%</div></div><button id="btn-escrow-refresh" class="btn btn-ghost btn-sm" type="button">${I("refresh", 14)} Refresh</button></div>`;

      if (adm) {
        html += `
          <div class="kpi-grid" style="margin-bottom:14px;">
            <div class="kpi-card"><div class="kpi-label">Today's Deals</div><div class="kpi-value">${adm.today_deals || 0}</div><div class="kpi-sub">Total: ${adm.total_deals || 0}</div></div>
            <div class="kpi-card"><div class="kpi-label">Fee Earned</div><div class="kpi-value">${Number(adm.fee_earned || 0).toFixed(0)}৳</div><div class="kpi-sub">Today: ${Number(adm.today_fee_earned || 0).toFixed(0)}৳</div></div>
            <div class="kpi-card"><div class="kpi-label">Funds in Hand</div><div class="kpi-value">${Number(adm.funds_in_hand || 0).toFixed(0)}৳</div><div class="kpi-sub">Limit: ${Number(adm.max_deal_amount || 0).toFixed(0)}৳</div></div>
            <div class="kpi-card"><div class="kpi-label">Pending Deals</div><div class="kpi-value">${adm.pending_deals || 0}</div><div class="kpi-sub">Trust: ${adm.trust_score || 50}/100 ★${adm.avg_rating || 0}</div></div>
          </div>
          <div class="card" style="margin-bottom:14px;">
            <div style="font-weight:700;margin-bottom:8px;">SMS / Notification Payment Matcher</div>
            <div style="font-size:12px;color:var(--text-muted);margin-bottom:8px;">Forward or paste bKash/Nagad SMS text to match a pending deal. Final Approve is always manual.</div>
            <textarea id="escrow-sms-input" class="input" rows="2" placeholder="Paste bKash/Nagad SMS (TrxID + Tk amount)..."></textarea>
            <button id="btn-escrow-sms-match" class="btn btn-blue btn-full" style="margin-top:8px;" type="button">Match Payment SMS</button>
            <div id="escrow-sms-result" style="margin-top:8px;font-size:12px;"></div>
          </div>`;

        const pendingList = adm.pending_deals_list || [];
        html += `<div class="card" style="margin-bottom:14px;"><div style="font-weight:700;margin-bottom:8px;">Pending Deals (${pendingList.length})</div>`;
        if (!pendingList.length) {
          html += `<div style="font-size:12px;color:var(--text-muted);">No pending deals right now.</div>`;
        } else {
          html += pendingList.map((d) => `
            <div style="padding:8px 0;border-bottom:1px solid var(--border);">
              <div style="display:flex;justify-content:space-between;font-weight:600;font-size:13px;">
                <span>${esc(d.id)} • ${esc(d.item_description || "")}</span>
                <span>${Number(d.buyer_total_payable || d.amount || 0).toFixed(0)}৳</span>
              </div>
              <div style="font-size:11px;color:var(--text-muted);">Status: ${esc(d.status)} • Fee: ${Number(d.fee_amount || 0).toFixed(0)}৳ (${esc(d.fee_payer || "seller")})${d.payment_trx_id ? ` • TrxID: ${esc(d.payment_trx_id)}` : ""}</div>
            </div>`).join("");
        }
        html += `</div>`;
      }

      if (own) {
        html += `
          <div class="card" style="margin-bottom:14px;">
            <div style="font-weight:700;margin-bottom:10px;">Owner Summary (All Admins)</div>
            <div class="kpi-grid">
              <div class="kpi-card"><div class="kpi-label">Total Volume</div><div class="kpi-value">${Number(own.total_volume || 0).toFixed(0)}৳</div><div class="kpi-sub">Done: ${own.completed_deals || 0}</div></div>
              <div class="kpi-card"><div class="kpi-label">Owner Fee Share</div><div class="kpi-value">${Number(own.total_owner_fee_share || 0).toFixed(0)}৳</div><div class="kpi-sub">Total Fee: ${Number(own.total_fees || 0).toFixed(0)}৳</div></div>
              <div class="kpi-card"><div class="kpi-label">Total Held</div><div class="kpi-value">${Number(own.total_funds_in_hand || 0).toFixed(0)}৳</div><div class="kpi-sub">Disputes: ${own.disputed_deals || 0}</div></div>
              <div class="kpi-card"><div class="kpi-label">Online Admins</div><div class="kpi-value">${own.online_admins || 0}/${own.total_admins || 0}</div><div class="kpi-sub">Scam Blocks: ${own.scammer_blocked_deals || 0}</div></div>
            </div>
            ${daily ? `<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);font-size:12px;color:var(--text-muted);">Today (${esc(daily.date)}): Created ${daily.deals_created} • Completed ${daily.deals_completed} • Volume ${Number(daily.completed_volume || 0).toFixed(0)}৳ • Fees ${Number(daily.total_fees || 0).toFixed(0)}৳</div>` : ""}
          </div>
          <div class="card" style="margin-bottom:14px;">
            <div style="font-weight:700;margin-bottom:8px;">Per-Admin Breakdown</div>
            ${(own.admins || []).map((a) => `
              <div style="padding:8px 0;border-bottom:1px solid var(--border);font-size:12px;">
                <div style="display:flex;justify-content:space-between;font-weight:600;">
                  <span>${esc(a.display_name || a.username || a.admin_id)} (${esc(a.status)})</span>
                  <span>Held: ${Number(a.funds_in_hand || 0).toFixed(0)}৳</span>
                </div>
                <div style="color:var(--text-muted);">Today: ${a.today_deals || 0} • Pending: ${a.pending_deals || 0} • Fee: ${Number(a.fee_earned || 0).toFixed(0)}৳ • Trust: ${a.trust_score || 50}</div>
              </div>`).join("") || `<div style="font-size:12px;color:var(--text-muted);">No escrow admins registered yet.</div>`}
          </div>`;
      }

      if (!adm && !own) {
        const trust = data.trust || {};
        const deals = data.my_deals || [];
        html += `
          <div class="kpi-grid" style="margin-bottom:14px;">
            <div class="kpi-card"><div class="kpi-label">Trust Score</div><div class="kpi-value">${trust.trust_score ?? 50}/100</div><div class="kpi-sub">Tier: ${esc(trust.tier || "new")}</div></div>
            <div class="kpi-card"><div class="kpi-label">Rating</div><div class="kpi-value">★ ${trust.avg_rating ?? 0}</div><div class="kpi-sub">${trust.ratings_count || 0} reviews</div></div>
          </div>
          <div class="card">
            <div style="font-weight:700;margin-bottom:8px;">My Deals (${deals.length})</div>
            ${deals.map((d) => `<div style="padding:7px 0;border-bottom:1px solid var(--border);font-size:12px;"><strong>${esc(d.id)}</strong> • ${esc(d.item_description)} • ${Number(d.amount || 0).toFixed(0)}৳ <span style="color:var(--text-muted);">(${esc(d.status)})</span></div>`).join("") || `<div style="font-size:12px;color:var(--text-muted);">No escrow deals yet. Use /deal in group to start safely.</div>`}
          </div>`;
      }

      root.innerHTML = html;
      const btnRef = $("btn-escrow-refresh");
      if (btnRef) btnRef.addEventListener("click", () => renderEscrowTab());
      const btnSms = $("btn-escrow-sms-match");
      if (btnSms) {
        btnSms.addEventListener("click", async () => {
          const raw = ($("escrow-sms-input")?.value || "").trim();
          if (!raw) return toast("Paste SMS text first", "error");
          try {
            const res = await api("/escrow/payment-suggest", { method: "POST", body: { raw_text: raw } });
            const box = $("escrow-sms-result");
            if (box) {
              const md = res.matched_deal;
              box.innerHTML = md
                ? `<div style="padding:8px;border-radius:8px;background:rgba(16,185,129,0.12);color:#34D399;">Match: <strong>${esc(md.id)}</strong> (${esc(res.match_status)}) • Extracted TrxID: ${esc(res.extracted?.trx_id || "-")} • Amount: ${res.extracted?.amount ?? "-"}৳. <em>Manual Approve required.</em></div>`
                : `<div style="padding:8px;border-radius:8px;background:rgba(245,158,11,0.12);color:#FBBF24;">No pending deal matched (TrxID: ${esc(res.extracted?.trx_id || "-")}, Amount: ${res.extracted?.amount ?? "-"}৳).</div>`;
            }
          } catch (err) {
            toast(err.message, "error");
          }
        });
      }
    } catch (err) {
      root.innerHTML = `<div class="card"><div style="font-weight:700;margin-bottom:6px;">Escrow Dashboard Unavailable</div><div style="font-size:12px;color:var(--text-muted);">${esc(err.message)}</div></div>`;
    }
  }

  // Static Shell Bindings & Boot
  $("brand-logo").innerHTML = I("logo", 32);
  $("btn-top-refresh").innerHTML = I("refresh", 17);
  $("sheet-close").innerHTML = I("close", 17);

  $("btn-top-refresh").addEventListener("click", () => {
    haptic("light");
    loadBootstrap(true);
    toast("Synced with server", "info");
  });
  $("sheet-close").addEventListener("click", closeSheet);
  $("sheet-backdrop").addEventListener("click", (ev) => {
    if (ev.target === $("sheet-backdrop")) closeSheet();
  });

  loadBootstrap(false);
})();
