(function () {
  "use strict";

  var VIEW_META = {
    dispatch: {
      title: "派单调度中心",
      sub: "评估机构调度员创建上门评估任务、指派评估员并配置固定/便捷设备形态与失智豁免"
    },
    my_tasks: {
      title: "我的上门任务",
      sub: "现场评估员专属视图：实名定位+NFC 签到、设备采集 5 项门禁自检并提交质控初审（防串通隔离）"
    },
    home: {
      title: "评估工作台",
      sub: "聚焦反假评估跨机构流转与双维核验：查评估师上门过程 + 查参保人走后演戏反差"
    },
    orders: {
      title: "评估单稽核",
      sub: "按机构权限范围审理评估工单，支持流转状态筛选、处置留痕与 SHA-256 电子凭证打印"
    },
    live: {
      title: "真机评估督导",
      sub: "直连现网 MI1602 无隐私纯人像与 K6 心肺活体对账，支持医保穿透督导与一键出证"
    },
    subjects: {
      title: "评估对象与终端",
      sub: "按户管理脱敏参保人申报等级、认知重度失智豁免及固定款 / 便捷款 / 双机组合绑定"
    }
  };

  var WORKFLOW_TONES = {
    assigned: "info",
    in_progress: "warn",
    pending_qc: "warn",
    pending_med: "info",
    approved: "pass",
    rejected: "fail",
    blind_reassess: "warn",
    returned: "fail"
  };

  var state = {
    user: null,
    demoAccounts: [],
    activeView: "home",
    boardOpen: false,
    deviceSku: "fixed_dual_modal",
    sourceTab: "ALL",
    filterWorkflow: "ALL",
    filterSku: "ALL",
    filterVerdict: "ALL",
    overview: null,
    allCases: [],
    filteredCases: [],
    beneficiaries: [],
    assessors: [],
    devicesHealth: null,
    liveStatus: null,
    radarPoints: [],
    selectedOrderCode: null,
    ws: null,
    wsReconnectTimer: null,
    lastFrameBlobUrl: null,
    clockTimer: null,
    radarTimer: null
  };

  function $(id) {
    return document.getElementById(id);
  }

  function escHtml(v) {
    return String(v === undefined || v === null ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hasPerm(key) {
    return !!(state.user && state.user.permissions && state.user.permissions[key]);
  }

  function showToast(msg, ms) {
    var el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
    if (showToast._t) clearTimeout(showToast._t);
    showToast._t = setTimeout(function () {
      el.classList.add("hidden");
    }, ms || 3400);
  }

  function handleUnauthorized() {
    disconnectLiveWs();
    state.user = null;
    closeCaseDrawer();
    $("adminShell").classList.add("hidden");
    $("boardOverlay").classList.add("hidden");
    $("loginScreen").classList.remove("hidden");
  }

  function apiGet(path) {
    return fetch(path, { cache: "no-store", credentials: "same-origin" }).then(function (resp) {
      return resp.text().then(function (text) {
        var parsed = null;
        try {
          parsed = text ? JSON.parse(text) : {};
        } catch (e) {
          parsed = { error: text };
        }
        if (resp.status === 401 && path.indexOf("api/auth/") !== 0) {
          handleUnauthorized();
        }
        if (!resp.ok) {
          throw new Error((parsed && parsed.error) || text || ("HTTP " + resp.status));
        }
        return parsed;
      });
    });
  }

  function apiPost(path, payload) {
    return fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {})
    }).then(function (resp) {
      return resp.text().then(function (text) {
        var parsed = null;
        try {
          parsed = text ? JSON.parse(text) : {};
        } catch (e) {
          parsed = { error: text };
        }
        if (resp.status === 401 && path.indexOf("api/auth/") !== 0) {
          handleUnauthorized();
        }
        if (!resp.ok) {
          throw new Error((parsed && parsed.error) || text || ("HTTP " + resp.status));
        }
        return parsed;
      });
    });
  }

  function verdictTone(v) {
    if (v === "DETERMINISTIC_PASS" || v === "PASS") return "pass";
    if (v === "DETERMINISTIC_FAIL" || v === "FAIL") return "fail";
    if (v === "REVIEW_REQUIRED" || v === "WARN") return "warn";
    if (v === "PENDING_CAPTURE") return "info";
    return "neutral";
  }

  function verdictText(v, label) {
    if (label) return label;
    if (v === "DETERMINISTIC_PASS") return "确定性合规";
    if (v === "DETERMINISTIC_FAIL") return "确定性违规";
    if (v === "REVIEW_REQUIRED") return "风险存疑·复核";
    if (v === "INCONCLUSIVE") return "证据不足·补采";
    if (v === "PENDING_CAPTURE") return "待上门采集";
    return v || "待判定";
  }

  function workflowTone(wf) {
    return WORKFLOW_TONES[wf] || "neutral";
  }

  // ---- Login Portal ----
  function renderDemoAccounts(accounts) {
    state.demoAccounts = accounts || [];
    var grid = $("demoAccountsGrid");
    if (!grid) return;
    var html = "";
    for (var i = 0; i < state.demoAccounts.length; i++) {
      var a = state.demoAccounts[i];
      html += '<button type="button" class="demo-acc-card" data-username="' + escHtml(a.username) + '">';
      html += '<div class="demo-acc-left"><strong>' + escHtml(a.display_name) + " · " + escHtml(a.role_label) + "</strong>";
      html += "<span>" + escHtml(a.org_name) + "（账号：" + escHtml(a.username) + "）</span></div>";
      html += '<span class="pill info">一键登录</span>';
      html += "</button>";
    }
    grid.innerHTML = html;

    var cards = grid.querySelectorAll(".demo-acc-card");
    for (var c = 0; c < cards.length; c++) {
      cards[c].addEventListener("click", function () {
        var uname = this.getAttribute("data-username");
        $("loginUsername").value = uname;
        $("loginPassword").value = "sanjia2026";
        submitLogin(uname, "sanjia2026");
      });
    }
  }

  function submitLogin(username, password) {
    var errEl = $("loginError");
    var btn = $("btnLoginSubmit");
    errEl.classList.add("hidden");
    btn.disabled = true;
    btn.textContent = "身份认证中…";
    apiPost("api/auth/login", { username: username, password: password })
      .then(function (res) {
        if (res && res.user) {
          enterSession(res.user);
          showToast("已登录：" + res.user.display_name + "（" + res.user.role_label + "）");
        }
      })
      .catch(function (err) {
        errEl.textContent = err.message || "登录失败";
        errEl.classList.remove("hidden");
      })
      .finally(function () {
        btn.disabled = false;
        btn.textContent = "登录进入对应工作台";
      });
  }

  function logout() {
    disconnectLiveWs();
    if (state.radarTimer) {
      clearInterval(state.radarTimer);
      state.radarTimer = null;
    }
    apiPost("api/auth/logout", {}).catch(function () {}).finally(function () {
      handleUnauthorized();
      $("loginPassword").value = "";
      showToast("已安全退出当前机构账号");
    });
  }

  function enterSession(user) {
    state.user = user;
    state.sourceTab = "ALL";
    state.filterWorkflow = "ALL";
    state.filterSku = "ALL";
    state.filterVerdict = "ALL";
    $("filterWorkflow").value = "ALL";
    $("filterSku").value = "ALL";
    $("filterVerdict").value = "ALL";

    $("loginScreen").classList.add("hidden");
    $("sbOrgName").textContent = user.org_name || "多机构协同底座";
    $("sbRoleBadge").textContent = user.role_label || user.role;
    $("userDisplayName").textContent = user.display_name + "（" + user.staff_code + "）";
    $("userOrgRole").textContent = user.org_name + " · " + user.role_label;
    $("boardUserTag").textContent = user.display_name + " · " + user.role_label;

    var mods = user.enabled_modules || ["assessment"];
    var modMap = { assessment: "反假评估", disability: "反假失能", service: "反假服务" };
    var modLabels = [];
    for (var m = 0; m < mods.length; m++) {
      modLabels.push(modMap[mods[m]] || mods[m]);
    }
    $("sbModuleBadge").textContent = modLabels.join(" + ");

    // Executive read-only role lands directly on 16:9 Executive Dashboard
    if (user.role === "executive") {
      $("adminShell").classList.add("hidden");
      $("btnExitBoard").textContent = "退出登录";
      toggleBoard(true);
      initLiveIfPermitted();
      refreshAllData();
      return;
    }

    $("adminShell").classList.remove("hidden");
    $("boardOverlay").classList.add("hidden");
    state.boardOpen = false;
    $("btnExitBoard").textContent = "返回管理系统";
    $("btnEnterBoard").classList.toggle("hidden", !hasPerm("can_view_board"));

    // Show ONLY allowed sidebar views
    var allowed = user.allowed_views || [];
    var navBtns = $("sidebarNav").querySelectorAll(".nav-item");
    for (var i = 0; i < navBtns.length; i++) {
      var v = navBtns[i].getAttribute("data-view");
      navBtns[i].classList.toggle("hidden", allowed.indexOf(v) === -1);
    }

    // Toggle Home right-side widget based on live penetration permission
    var canLive = hasPerm("can_live_penetrate");
    $("homeLiveWidget").classList.toggle("hidden", !canLive);
    $("homeQcWidget").classList.toggle("hidden", canLive);
    $("tabRealDevice").classList.toggle("hidden", user.role !== "med_auditor");
    $("btnResetDrill").classList.toggle("hidden", !hasPerm("can_med_audit"));

    // Reset source tab active UI
    var tabBtns = $("sourceTabBar").querySelectorAll(".tab-btn");
    for (var t = 0; t < tabBtns.length; t++) {
      tabBtns[t].classList.toggle("active", tabBtns[t].getAttribute("data-source") === "ALL");
    }

    if (hasPerm("can_dispatch")) {
      loadAssessors();
    }

    initLiveIfPermitted();
    switchView(user.default_view || allowed[0] || "home");
    refreshAllData();
  }

  function initLiveIfPermitted() {
    if (!hasPerm("can_live_penetrate") && !hasPerm("can_view_board")) {
      disconnectLiveWs();
      return;
    }
    var frameUrl = "api/live/frame.jpg?ts=" + Date.now();
    var imgIds = ["liveCanvasImg", "homeMiniImg", "boardCanvasImg"];
    for (var i = 0; i < imgIds.length; i++) {
      var el = $(imgIds[i]);
      if (el) el.src = frameUrl;
    }
    Promise.all([
      apiGet("api/live/status"),
      apiGet("api/devices/health")
    ]).then(function (res) {
      renderLiveStatus(res[0]);
      state.devicesHealth = res[1];
      renderHomeDevices();
      loadRadarToday();
      connectLiveWs();
    }).catch(function () {});

    if (state.radarTimer) clearInterval(state.radarTimer);
    state.radarTimer = setInterval(loadRadarToday, 30000);
  }

  // ---- Navigation & View Switching ----
  function switchView(viewId) {
    if (!VIEW_META[viewId]) return;
    if (state.user && state.user.allowed_views && state.user.allowed_views.indexOf(viewId) === -1) {
      showToast("当前岗位无权访问该模块");
      return;
    }
    state.activeView = viewId;
    var navBtns = $("sidebarNav").querySelectorAll(".nav-item");
    for (var i = 0; i < navBtns.length; i++) {
      navBtns[i].classList.toggle("active", navBtns[i].getAttribute("data-view") === viewId);
    }
    var panes = ["dispatch", "my_tasks", "home", "orders", "live", "subjects"];
    for (var p = 0; p < panes.length; p++) {
      var el = $("view-" + panes[p]);
      if (el) el.classList.toggle("hidden", panes[p] !== viewId);
    }
    $("pageTitle").textContent = VIEW_META[viewId].title;
    $("pageSubtitle").textContent = VIEW_META[viewId].sub;

    if (viewId === "orders") {
      loadFilteredCases();
    } else if (viewId === "subjects") {
      loadBeneficiaries();
    } else if (viewId === "live") {
      loadRadarToday();
    } else if (viewId === "dispatch") {
      loadAssessors();
    }
  }

  function toggleBoard(open) {
    state.boardOpen = !!open;
    $("boardOverlay").classList.toggle("hidden", !state.boardOpen);
    if (state.boardOpen) {
      renderBoard();
      drawRadarCanvas("boardRadarCanvas", state.radarPoints, true);
    }
  }

  // ---- Shared KPI Renderer ----
  function renderKpiCards(containerId, kpis) {
    var el = $(containerId);
    if (!el) return;
    var html = "";
    for (var i = 0; i < (kpis || []).length; i++) {
      var kp = kpis[i];
      html += '<div class="kpi-box tone-' + escHtml(kp.tone || "navy") + '">';
      html += '<div class="kpi-label">' + escHtml(kp.label) + "</div>";
      html += '<div class="kpi-value">' + escHtml(kp.value) + "</div>";
      html += '<div class="kpi-sub">' + escHtml(kp.sub) + "</div>";
      html += "</div>";
    }
    el.innerHTML = html;
  }

  // ---- View A: Dispatcher ----
  function loadAssessors() {
    apiGet("api/assessors").then(function (res) {
      state.assessors = (res && res.assessors) || [];
      var sel = $("dispAssessor");
      if (!sel) return;
      var html = "";
      for (var i = 0; i < state.assessors.length; i++) {
        var a = state.assessors[i];
        html += '<option value="' + escHtml(a.username) + '">' + escHtml(a.display_name + " (" + a.staff_code + ")") + "</option>";
      }
      sel.innerHTML = html;
    }).catch(function () {});
  }

  function renderDispatchView() {
    if (!state.overview) return;
    renderKpiCards("dispatchKpiGrid", state.overview.kpis || []);
    var tbody = $("dispatchTableBody");
    if (!tbody) return;
    var items = state.allCases || [];
    var html = "";
    for (var i = 0; i < items.length; i++) {
      var c = items[i];
      html += "<tr>";
      html += "<td><div class='cell-title'>" + escHtml(c.order_code) + "</div>";
      html += "<div class='cell-sub'>" + escHtml(c.masked_name) + " · " + escHtml(c.disability_label) + "</div></td>";
      html += "<td><span class='pill neutral'>" + escHtml(c.device_sku_label || c.device_sku) + "</span>";
      html += "<div class='cell-sub'>终端 " + escHtml(c.device_id) + (c.cognitive_exempt ? " · 已启失智豁免" : "") + "</div></td>";
      html += "<td><div class='cell-title'>" + escHtml(c.staff_code || "--") + "</div>";
      html += "<div class='cell-sub'>" + escHtml(c.assessor_username || "常驻监测") + "</div></td>";
      html += "<td><div class='cell-sub'>" + escHtml(c.checkin_at ? (c.checkin_method + " · " + c.checkin_at.slice(11, 19)) : "尚未签到") + "</div>";
      html += "<div class='cell-sub'>" + escHtml(c.checkin_location || c.scheduled_window) + "</div></td>";
      html += "<td><span class='pill " + workflowTone(c.workflow_state) + "'>" + escHtml(c.workflow_state_label || c.workflow_state) + "</span></td>";
      html += "</tr>";
    }
    tbody.innerHTML = html || "<tr><td colspan='5' class='muted' style='text-align:center;padding:20px'>暂无已派发任务</td></tr>";
  }

  // ---- View B: Field Assessor (Strict Anti-Collusion Isolation) ----
  function renderAssessorView() {
    if (!state.overview) return;
    renderKpiCards("assessorKpiGrid", state.overview.kpis || []);
    var items = state.allCases || [];
    $("navMyTasksCount").textContent = String(items.length);

    var container = $("assessorTaskList");
    if (!container) return;
    if (!items.length) {
      container.innerHTML = '<div class="panel"><p class="muted" style="margin:0">当前暂无派发给您的上门评估任务。</p></div>';
      return;
    }

    var html = "";
    for (var i = 0; i < items.length; i++) {
      var c = items[i];
      var canCheckin = c.workflow_state === "assigned" || c.workflow_state === "returned";
      var canSubmit = c.workflow_state === "in_progress";
      var gates = c.capture_gates || [];

      html += '<div class="task-card">';
      html += '<div class="task-card-head">';
      html += '<div><div class="cell-title">' + escHtml(c.order_code) + " · " + escHtml(c.masked_name) + "</div>";
      html += '<div class="cell-sub">' + escHtml(c.title) + "</div></div>";
      html += '<span class="pill ' + workflowTone(c.workflow_state) + '">' + escHtml(c.workflow_state_label) + "</span>";
      html += "</div>";

      html += '<div class="task-meta-grid">';
      html += "<div><span>申报失能等级</span><strong>" + escHtml(c.disability_label) + "</strong></div>";
      html += "<div><span>片区与预约时段</span><strong>" + escHtml(c.region_tag) + " · " + escHtml(c.scheduled_window) + "</strong></div>";
      html += "<div><span>绑定设备与形态</span><strong>" + escHtml(c.device_id) + " · " + escHtml(c.device_sku_label) + "</strong></div>";
      html += "<div><span>实名签到记录</span><strong>" + escHtml(c.checkin_at ? (c.checkin_method + " (" + c.checkin_at.slice(0, 19).replace("T", " ") + ")") : "待到达现场签到") + "</strong></div>";
      html += "</div>";

      if (gates.length > 0) {
        html += '<div><div class="small muted" style="margin-bottom:6px;font-weight:700">采集 5 项数据门禁回执（绿灯 ' + escHtml(c.gates_passed) + "/" + escHtml(c.gates_total) + " · 不暴露稽核结论）</div>";
        html += '<div class="gates-row">';
        for (var g = 0; g < gates.length; g++) {
          var gt = gates[g];
          html += '<div class="gate-chip ' + (gt.status === "PASS" ? "pass" : "fail") + '">';
          html += '<div class="gate-code">' + escHtml(gt.clause_id) + "</div>";
          html += '<div class="gate-name">' + escHtml(gt.title) + "</div>";
          html += '<div class="gate-detail">' + escHtml(gt.status === "PASS" ? "绿灯" : "需补采") + "</div>";
          html += "</div>";
        }
        html += "</div></div>";
      }

      if (canCheckin) {
        html += '<div class="task-action-row">';
        html += '<input type="text" class="input assessor-loc-input" data-order="' + escHtml(c.order_code) + '" value="' + escHtml(c.region_tag + "（实名定位距离 8m）") + '" />';
        html += '<button type="button" class="btn primary small btn-assessor-checkin" data-order="' + escHtml(c.order_code) + '">① 实名定位 + NFC 签到</button>';
        html += "</div>";
      } else if (canSubmit) {
        html += '<div class="task-action-row">';
        html += '<input type="text" class="input assessor-note-input" data-order="' + escHtml(c.order_code) + '" placeholder="可选填写现场查体备注（勿填手机号）" />';
        html += '<button type="button" class="btn success small btn-assessor-submit" data-order="' + escHtml(c.order_code) + '">② 完成采集 · 提交质控初审</button>';
        html += "</div>";
      } else {
        html += '<div class="small muted">任务已提交后台进入质控/医保审核流程，本端无权查看后续演戏反差与裁定结果。</div>';
      }

      html += "</div>";
    }
    container.innerHTML = html;

    var ckBtns = container.querySelectorAll(".btn-assessor-checkin");
    for (var b = 0; b < ckBtns.length; b++) {
      ckBtns[b].addEventListener("click", function () {
        var code = this.getAttribute("data-order");
        var locEl = container.querySelector('.assessor-loc-input[data-order="' + code + '"]');
        var loc = (locEl && locEl.value) || "";
        apiPost("api/cases/" + encodeURIComponent(code) + "/checkin", {
          location: loc,
          method: "实名定位 + NFC 打卡"
        }).then(function () {
          showToast("实名签到成功，请启动设备完成近床查体采集");
          refreshAllData();
        }).catch(function (err) {
          showToast("签到失败：" + err.message);
        });
      });
    }

    var subBtns = container.querySelectorAll(".btn-assessor-submit");
    for (var s = 0; s < subBtns.length; s++) {
      subBtns[s].addEventListener("click", function () {
        var btn = this;
        var code = btn.getAttribute("data-order");
        var noteEl = container.querySelector('.assessor-note-input[data-order="' + code + '"]');
        var note = (noteEl && noteEl.value) || "";
        btn.disabled = true;
        btn.textContent = "正在回传门禁回执…";
        apiPost("api/cases/" + encodeURIComponent(code) + "/submit", { note: note })
          .then(function (res) {
            var c = res && res.case;
            showToast("提交成功！5 项门禁绿灯 " + ((c && c.gates_passed) || 0) + "/" + ((c && c.gates_total) || 5) + "，已流转至质控初审");
            refreshAllData();
          })
          .catch(function (err) {
            showToast("提交失败：" + err.message);
            btn.disabled = false;
            btn.textContent = "② 完成采集 · 提交质控初审";
          });
      });
    }
  }

  // ---- View 1: Home Workbench (QC Reviewer & Med Auditor) ----
  function renderOverviewAndHome() {
    var ov = state.overview;
    if (!ov || !state.user) return;
    var role = state.user.role;

    if (role === "dispatcher") {
      renderDispatchView();
      return;
    }
    if (role === "assessor") {
      renderAssessorView();
      return;
    }

    var counts = ov.counts || {};
    $("navOrdersCount").textContent = String(counts.total || 0);
    $("countAllTab").textContent = String(counts.total || 0);
    $("countRealTab").textContent = String(counts.real_device || 0);
    $("countSimTab").textContent = String(counts.simulation || 0);

    renderKpiCards("homeKpiGrid", ov.kpis || []);

    if (role === "qc_reviewer") {
      $("homeQueueTitle").textContent = "本机构待质控初审与重点工单";
      $("homeQueueSub").textContent = "仅展示本机构（" + state.user.org_name + "）所属工单；请优先处理「待质控初审」任务";
    } else {
      $("homeQueueTitle").textContent = "跨机构待医保终审与重点拦截工单";
      $("homeQueueSub").textContent = "置顶真机实测与待终审异常单，点击任意单进入抽屉执行终审裁定与导出 PDF";
    }

    var sorted = (state.allCases || []).slice().sort(function (a, b) {
      var targetWf = role === "qc_reviewer" ? "pending_qc" : "pending_med";
      var aScore = (a.workflow_state === targetWf ? 0 : 1) + (a.source_type === "real_device" ? 0 : 0.5);
      var bScore = (b.workflow_state === targetWf ? 0 : 1) + (b.source_type === "real_device" ? 0 : 0.5);
      return aScore - bScore;
    });
    var priority = sorted.slice(0, 7);

    var tbody = $("homePriorityBody");
    var html = "";
    for (var j = 0; j < priority.length; j++) {
      var c = priority[j];
      var ac = c.assessment_checks || {};
      var adl = c.adl_benchmark || {};
      var srcBadge = c.source_type === "real_device"
        ? '<span class="pill info">真机实测</span>'
        : '<span class="pill neutral">流转/演练</span>';

      html += '<tr data-order="' + escHtml(c.order_code) + '">';
      html += "<td><div class='cell-title'>" + escHtml(c.order_code) + " " + srcBadge + "</div>";
      html += "<div class='cell-sub'>" + escHtml(c.masked_name) + " · " + escHtml(c.org_name) + "</div></td>";
      html += "<td><span class='pill " + workflowTone(c.workflow_state) + "'>" + escHtml(c.workflow_state_label) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(c.device_sku_label) + "</div></td>";
      html += "<td><span class='pill " + verdictTone(ac.assessor_status) + "'>" + escHtml(ac.assessor_status === "NEUTRAL" ? "基线/待采" : ac.assessor_status) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(ac.assessor_summary || "") + "</div></td>";
      html += "<td><span class='pill " + (ac.staged_rebound_detected ? "fail" : (adl.consistency_status === "CONTRADICTION" ? "fail" : (c.cognitive_exempt || c.fall_confirmed ? "pass" : "neutral"))) + "'>" +
        escHtml(ac.staged_rebound_detected ? "检出走后演戏" : (c.fall_confirmed ? "跌倒豁免" : (c.cognitive_exempt ? "失智豁免" : (adl.applicable ? ("ADL " + adl.mobility_total + "/30") : "待采/免定级")))) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(ac.staged_rebound_detected ? ac.rebound_summary : (adl.consistency_label || "")) + "</div></td>";
      html += "<td><span class='pill " + verdictTone(c.overall_verdict) + "'>" + escHtml(verdictText(c.overall_verdict, c.overall_verdict_label)) + "</span></td>";
      html += "</tr>";
    }
    tbody.innerHTML = html;
    bindOrderRowClicks(tbody);

    if (state.boardOpen) renderBoard();
  }

  function renderHomeDevices() {
    var listEl = $("homeDeviceList");
    if (!listEl) return;
    var dh = state.devicesHealth;
    var devs = (dh && dh.devices) || [];
    if (!devs.length && state.liveStatus) {
      devs = (state.liveStatus.available_devices || []).map(function (id) {
        return { device_id: id, stream_state: "standby", online: false, oss_last_bjt: "" };
      });
    }
    var html = "";
    for (var i = 0; i < devs.length; i++) {
      var d = devs[i];
      var isLive = d.stream_state === "live";
      var pillCls = isLive ? "pass" : (d.stream_state === "stale_cache" ? "warn" : "neutral");
      var pillTxt = isLive ? "实时在线" : (d.stream_state === "stale_cache" ? ("待机 · " + (d.oss_last_bjt || "有缓存")) : "离线待机");
      html += '<div class="device-row" data-dev="' + escHtml(d.device_id) + '">';
      html += "<div><div class='cell-title'>" + escHtml(d.device_id) + "</div>";
      html += "<div class='cell-sub'>" + (d.bed_calibrated ? "床区已就绪 · 固定双模" : "支持固定/便捷双形态") + "</div></div>";
      html += '<span class="pill ' + pillCls + '">' + escHtml(pillTxt) + "</span>";
      html += "</div>";
    }
    listEl.innerHTML = html;

    var rows = listEl.querySelectorAll(".device-row");
    for (var r = 0; r < rows.length; r++) {
      rows[r].addEventListener("click", function () {
        var dev = this.getAttribute("data-dev");
        if (dev && hasPerm("can_live_penetrate")) {
          switchLiveDevice(dev);
          switchView("live");
        }
      });
    }
  }

  // ---- View 2: Orders Audit Table ----
  function renderOrdersTable() {
    var tbody = $("ordersTableBody");
    var empty = $("ordersEmpty");
    var items = state.filteredCases || [];

    if (!items.length) {
      tbody.innerHTML = "";
      empty.classList.remove("hidden");
      $("ordersEmptyText").textContent = "当前筛选条件下暂无符合权限范围的评估单。";
      return;
    }

    empty.classList.add("hidden");
    var html = "";
    for (var i = 0; i < items.length; i++) {
      var c = items[i];
      var ac = c.assessment_checks || {};
      var adl = c.adl_benchmark || {};
      var tone = verdictTone(c.overall_verdict);
      var srcBadge = c.source_type === "real_device"
        ? '<span class="pill info">真机实测</span>'
        : '<span class="pill neutral">流转/演练</span>';

      html += '<tr data-order="' + escHtml(c.order_code) + '">';
      html += "<td><div class='cell-title'>" + escHtml(c.order_code) + " " + srcBadge + "</div>";
      html += "<div class='cell-sub'>" + escHtml(c.masked_name) + " · " + escHtml(c.disability_label) + "</div>";
      html += "<div class='cell-sub'>机构：" + escHtml(c.org_name) + " · " + escHtml(c.staff_code) + "</div></td>";

      html += "<td><span class='pill " + workflowTone(c.workflow_state) + "'>" + escHtml(c.workflow_state_label) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(c.checkin_at ? ("已签到 " + c.checkin_at.slice(11, 16)) : (c.checkin_method || "未签到")) + "</div></td>";

      html += "<td><span class='pill neutral'>" + escHtml(c.device_sku_label || c.device_sku) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(c.device_id) + "</div></td>";

      html += "<td><span class='pill " + verdictTone(ac.assessor_status) + "'>" + escHtml(ac.assessor_status === "NEUTRAL" ? "基线/待采" : ac.assessor_status) + "</span>";
      html += "<div class='cell-sub'>" + escHtml(ac.assessor_summary || "") + "</div></td>";

      html += "<td>";
      if (ac.staged_rebound_detected) {
        html += '<span class="pill fail">走后瞬间演戏</span>';
        html += "<div class='cell-sub'>" + escHtml(ac.rebound_summary) + "</div>";
      } else if (c.fall_confirmed) {
        html += '<span class="pill pass">真实跌倒硬豁免</span>';
      } else if (c.cognitive_exempt) {
        html += '<span class="pill pass">认知重度失智豁免</span>';
      } else if (adl.applicable) {
        html += '<span class="pill ' + (adl.consistency_status === "CONTRADICTION" ? "fail" : (adl.consistency_status === "REVIEW" ? "warn" : "pass")) + '">ADL ' + escHtml(adl.mobility_total) + "/30</span>";
        html += "<div class='cell-sub'>" + escHtml(adl.reference_grade) + "</div>";
      } else {
        html += '<span class="pill neutral">' + escHtml(c.overall_verdict === "PENDING_CAPTURE" ? "待上门采集" : "便携初评") + "</span>";
      }
      html += "</td>";

      html += "<td><span class='pill " + tone + "'>" + escHtml(verdictText(c.overall_verdict, c.overall_verdict_label)) + "</span>";
      html += "<div class='cell-sub'>门禁 " + escHtml(c.gates_passed) + "/" + escHtml(c.gates_total) + "</div></td>";

      html += "<td><button type='button' class='btn secondary small'>审核 / 凭证</button></td>";
      html += "</tr>";
    }
    tbody.innerHTML = html;
    bindOrderRowClicks(tbody);
  }

  function bindOrderRowClicks(tbody) {
    var rows = tbody.querySelectorAll("tr");
    for (var i = 0; i < rows.length; i++) {
      rows[i].addEventListener("click", function () {
        var code = this.getAttribute("data-order");
        if (code) openCaseDrawer(code);
      });
    }
  }

  // ---- View 4: Subjects & Devices Ledger ----
  function renderSubjectsTable() {
    var tbody = $("subjectsTableBody");
    var items = state.beneficiaries || [];
    var canEdit = hasPerm("can_edit_beneficiary");
    var canAudit = hasPerm("can_view_rebound_and_audit");
    var html = "";
    for (var i = 0; i < items.length; i++) {
      var b = items[i];
      var srcBadge = b.source_type === "real_device"
        ? '<span class="pill info">真机实户</span>'
        : '<span class="pill neutral">档案</span>';

      html += "<tr>";
      html += "<td><div class='cell-title'>" + escHtml(b.case_code) + " " + srcBadge + "</div>";
      html += "<div class='cell-sub'>" + escHtml(b.masked_name) + " · 累计评估 " + escHtml(b.orders_count) + " 次</div></td>";
      html += "<td><div class='cell-title'>" + escHtml(b.device_id) + "</div>";
      html += "<div class='cell-sub'>" + escHtml(b.region_tag) + "</div></td>";
      html += "<td><span class='pill neutral'>" + escHtml(b.device_sku_label || b.device_sku) + "</span></td>";
      html += "<td>" + escHtml(b.disability_label) + "</td>";
      html += "<td><label class='checkbox-label'><input type='checkbox' class='subj-cog-toggle' data-case='" + escHtml(b.case_code) + "'" + (b.cognitive_exempt ? " checked" : "") + (canEdit ? "" : " disabled") + " /><span>" + (b.cognitive_exempt ? "已启失智豁免" : "未开启") + "</span></label></td>";
      html += "<td>";
      if (canAudit) {
        html += "<span class='pill " + verdictTone(b.latest_verdict) + "'>" + escHtml(verdictText(b.latest_verdict, b.latest_verdict_label)) + "</span>";
      } else {
        html += "<span class='pill neutral'>权限隔离隐藏</span>";
      }
      html += "</td><td>";
      if (canAudit && b.latest_order_code) {
        html += "<button type='button' class='btn secondary small btn-subj-order' data-order='" + escHtml(b.latest_order_code) + "'>查看最新评估</button>";
      } else {
        html += "<span class='muted small'>--</span>";
      }
      html += "</td></tr>";
    }
    tbody.innerHTML = html;

    var chks = tbody.querySelectorAll(".subj-cog-toggle");
    for (var c = 0; c < chks.length; c++) {
      chks[c].addEventListener("change", function () {
        var cc = this.getAttribute("data-case");
        var checked = this.checked;
        apiPost("api/beneficiaries/" + encodeURIComponent(cc), { cognitive_exempt: checked })
          .then(function () {
            showToast(checked ? "已为该评估对象开启认知重度失智豁免" : "已关闭该评估对象失智豁免");
            refreshAllData();
            loadBeneficiaries();
          })
          .catch(function (err) {
            showToast("更新失败：" + err.message);
          });
      });
    }

    var btns = tbody.querySelectorAll(".btn-subj-order");
    for (var k = 0; k < btns.length; k++) {
      btns[k].addEventListener("click", function () {
        var code = this.getAttribute("data-order");
        if (code) openCaseDrawer(code);
      });
    }
  }

  // ---- View 3: Live Supervision ----
  function renderLiveStatus(st) {
    if (!st) return;
    state.liveStatus = st;
    state.deviceSku = st.device_sku || "fixed_dual_modal";

    $("sbEngineBadge").textContent = st.engine_backend === "ml" ? "轻量 ONNX 内核" : "确定性内核(v1)";
    $("navLiveBadge").textContent = st.stream_state === "live" ? "实时" : "待机";

    var sel = $("selectDevice");
    var devs = st.available_devices || [];
    if (sel && sel.options.length !== devs.length) {
      var optHtml = "";
      for (var i = 0; i < devs.length; i++) {
        optHtml += '<option value="' + escHtml(devs[i]) + '">' + escHtml(devs[i]) + "</option>";
      }
      sel.innerHTML = optHtml;
    }
    if (sel && st.device_id && sel.value !== st.device_id) sel.value = st.device_id;

    var skuBtns = $("skuSwitcher").querySelectorAll(".seg-mini-btn");
    for (var s = 0; s < skuBtns.length; s++) {
      skuBtns[s].classList.toggle("active", skuBtns[s].getAttribute("data-sku") === state.deviceSku);
    }
    var vmBtns = $("viewModeGroup").querySelectorAll(".seg-mini-btn");
    for (var v = 0; v < vmBtns.length; v++) {
      vmBtns[v].classList.toggle("active", vmBtns[v].getAttribute("data-view") === st.view_mode);
    }

    if (st.disability_level && $("selectLiveDisability").value !== st.disability_level) {
      $("selectLiveDisability").value = st.disability_level;
    }
    $("chkCognitiveExempt").checked = !!st.cognitive_exempt;

    var badge = $("liveStreamBadge");
    if (st.stream_state === "live") {
      badge.textContent = "真机实时在线 · " + st.device_id;
      badge.className = "status-pill live";
    } else if (st.stream_state === "stale_cache") {
      badge.textContent = "终端待机（最近回传 " + (st.oss_last_bjt || "缓存") + "）";
      badge.className = "status-pill standby";
    } else {
      badge.textContent = "终端离线待机 · " + st.device_id;
      badge.className = "status-pill";
    }

    var pCount = st.person_count || 0;
    var bedMap = {
      IN_BED: "在床卧姿",
      BED_EDGE: "床沿起坐",
      OUT_OF_BED: "已离床活动",
      EMPTY: "房间空置",
      ZERO_ROI_SEPARATION: "零标定人床分离",
      NO_BED_ROI: "待自动拟合床区"
    };
    var bedTxt = bedMap[st.bed_state] || st.bed_state || "就绪";
    $("stageStatusText").textContent = "当前识别：" + pCount + " 人 · " + bedTxt;
    $("stageMetaRight").textContent = state.deviceSku === "portable_ir_service"
      ? "便捷纯红外 · 零标定评估取证"
      : "固定双模 · 零人脸 · 零房间可见光";
    $("homeMiniStatus").textContent = st.device_id + " · " + pCount + " 人 · " + bedTxt;

    var isPortable = state.deviceSku === "portable_ir_service";
    $("radarPanel").classList.toggle("hidden", isPortable);
    $("portableNotice").classList.toggle("hidden", !isPortable);

    var r = st.radar || {};
    var fu = st.fusion || {};
    if (!isPortable) {
      $("radarHr").textContent = (r.available && r.hr) ? (r.hr + " 次/分") : "--";
      $("radarBr").textContent = (r.available && r.br) ? (r.br + " 次/分") : "--";
      $("radarBed").textContent = r.available ? (r.is_bed ? "在床活体" : "离床/无人") : "待接入";
      $("fusionLiveness").textContent = fu.liveness_label || "等待对账";
      var fcBadge = $("fusionConsistencyBadge");
      fcBadge.textContent = fu.consistency_label || "等待对账";
      fcBadge.className = "pill " + (fu.spoof_suspected ? "fail" : (r.available ? "pass" : "neutral"));
      var td = r.today || {};
      $("radarTodayStats").textContent = "今日在床 " + (td.in_bed_pct || 0) + "% · 离床 " + (td.off_bed_episodes || 0) + " 次";
      $("homeMiniRadar").textContent = (r.available && r.hr) ? ("K6 心率 " + r.hr + " / 呼吸 " + (r.br || "--")) : "K6 雷达待机";
    } else {
      $("homeMiniRadar").textContent = "便捷纯红外（无雷达）";
    }

    var gates = st.gates || [];
    var gHtml = "";
    for (var g = 0; g < gates.length; g++) {
      var gt = gates[g];
      gHtml += '<div class="gate-chip ' + verdictTone(gt.status) + '">';
      gHtml += '<div class="gate-code">' + escHtml(gt.id) + "</div>";
      gHtml += '<div class="gate-name">' + escHtml(gt.name) + "</div>";
      gHtml += '<div class="gate-detail">' + escHtml(gt.detail) + "</div>";
      gHtml += "</div>";
    }
    $("liveGatesRow").innerHTML = gHtml;
    $("liveUpdatedAt").textContent = st.oss_last_bjt ? ("最近帧 " + st.oss_last_bjt) : "实时监测";

    var fa = (st.ltc_summary && st.ltc_summary.fake_assessment) || {};
    $("liveAssessVerdict").textContent = fa.verdict_label || "待发起评估";
    $("liveAssessDur").textContent = (fa.multi_person_s || 0).toFixed(1) + "s";
    $("liveAssessExam").textContent = Math.round(fa.exam_ratio_pct || 0) + "%";
    $("liveAssessRebound").textContent = isPortable ? "需固定款" : (fa.staged_rebound_detected ? "已触发演戏!" : "未触发");
    $("liveReboundHint").textContent = isPortable ? "便捷款仅核验评估师在场过程" : "固定款离场观察窗自动捕捉";

    renderLiveAdl(st.adl_benchmark);

    var sess = st.session || {};
    var sPill = $("sessionStatusPill");
    if (sess.active) {
      sPill.textContent = "评估计时中 " + (sess.elapsed_s || 0) + "s";
      sPill.className = "pill pass";
      $("btnStartLiveSession").textContent = "计时中…";
      $("btnStartLiveSession").disabled = true;
    } else {
      sPill.textContent = sess.last_order_code ? ("已签发 " + sess.last_order_code) : "待机就绪";
      sPill.className = "pill neutral";
      $("btnStartLiveSession").textContent = "开始评估计时";
      $("btnStartLiveSession").disabled = false;
    }

    if (state.boardOpen) renderBoard();
  }

  function renderLiveAdl(adl) {
    var grid = $("liveAdlGrid");
    var verdictEl = $("liveAdlVerdict");
    if (!adl || !grid) return;
    if (!adl.applicable) {
      grid.innerHTML =
        '<div class="adl-box" style="grid-column:span 3"><span>当前形态能力说明</span><strong>' +
        escHtml(adl.reference_grade || "仅查体过程核验") +
        "</strong><small>" + escHtml(adl.reason || "") + "</small></div>";
      verdictEl.textContent = adl.consistency_label || "便捷款免失能定级";
      verdictEl.className = "adl-verdict-line";
      return;
    }
    grid.innerHTML =
      '<div class="adl-box"><span>床椅转移（15分）</span><strong>' + escHtml(adl.transfer_score) + " / 15</strong><small>" + escHtml(adl.transfer_label) + "</small></div>" +
      '<div class="adl-box"><span>平地行走（15分）</span><strong>' + escHtml(adl.walking_score) + " / 15</strong><small>" + escHtml(adl.walking_label) + "</small></div>" +
      '<div class="adl-box"><span>移动参考定级</span><strong>' + escHtml(adl.mobility_total) + " / 30</strong><small>" + escHtml(adl.reference_grade) + "</small></div>";

    var tone = "";
    if (adl.consistency_status === "CONTRADICTION") tone = "fail";
    else if (adl.consistency_status === "REVIEW") tone = "warn";
    else if (adl.consistency_status === "CONSISTENT" || adl.consistency_status === "FALL_EXEMPT" || adl.consistency_status === "COGNITIVE_EXEMPT") tone = "pass";
    verdictEl.textContent = adl.consistency_label || "";
    verdictEl.className = "adl-verdict-line " + tone;
  }

  // ---- Fullscreen 16:9 Executive Dashboard ----
  function renderBoard() {
    var st = state.liveStatus || {};
    var ov = state.overview || {};
    var counts = ov.counts || {};
    var wf = ov.workflow_counts || {};

    $("boardDeviceTitle").textContent = "现网真机无隐私纯人像 · " + (st.device_id || "ASH01202");
    $("boardStreamPill").textContent = st.stream_state === "live" ? "实时在线" : ("待机 · " + (st.oss_last_bjt || "缓存"));
    $("boardStageNote").textContent = (st.person_count || 0) + " 人 · 无隐私纯人像轮廓（零可见光人脸）";

    var gates = st.gates || [];
    var gPass = 0;
    for (var g = 0; g < gates.length; g++) {
      if (gates[g].status === "PASS") gPass++;
    }
    $("boardGatesMini").textContent = "数据可信门禁 " + gPass + "/" + (gates.length || 5) + " 绿灯";

    var r = st.radar || {};
    var td = r.today || {};
    var fu = st.fusion || {};
    $("boardFusionLabel").textContent = fu.consistency_label || "双模活体对账";
    $("boardHr").textContent = (r.available && r.hr) ? (r.hr + " bpm") : "--";
    $("boardBr").textContent = (r.available && r.br) ? (r.br + " /min") : "--";
    $("boardBed").textContent = r.available ? (r.is_bed ? "在床活体" : "离床") : "待机";
    $("boardInBedPct").textContent = (td.in_bed_pct || 0) + "%";

    var bkpis = [
      { label: "跨机构评估总数", val: counts.total || 0, sub: "含联网真机 " + (counts.real_device || 0) + " 单", cls: "" },
      { label: "假评估 / 演戏拦截", val: counts.deterministic_fail || 0, sub: "秒评 · 未查体 · 走后演戏", cls: "fail" },
      { label: "合规免责 / 跌倒豁免", val: counts.deterministic_pass || 0, sub: "已签发 SHA-256 凭证", cls: "pass" },
      { label: "待终审 / 待质控队列", val: (wf.pending_med || 0) + (wf.pending_qc || 0), sub: "终审 " + (wf.pending_med || 0) + " · 质控 " + (wf.pending_qc || 0), cls: "warn" }
    ];
    var kHtml = "";
    for (var i = 0; i < bkpis.length; i++) {
      kHtml += '<div class="bkpi ' + bkpis[i].cls + '"><span>' + escHtml(bkpis[i].label) + "</span><strong>" + escHtml(bkpis[i].val) + "</strong><small>" + escHtml(bkpis[i].sub) + "</small></div>";
    }
    $("boardKpiGrid").innerHTML = kHtml;

    // Cross-organization compliance ranking
    var ranks = ov.org_rankings || [];
    var rHtml = "";
    for (var ri = 0; ri < ranks.length; ri++) {
      var rk = ranks[ri];
      var low = rk.compliance_rate_pct < 60;
      rHtml += '<div class="borg-box"><strong>' + escHtml(rk.org_name) + "</strong>";
      rHtml += '<div class="borg-nums"><span>工单 ' + escHtml(rk.total) + " · 拦截 " + escHtml(rk.fail) + "</span>";
      rHtml += '<span class="borg-rate ' + (low ? "low" : "") + '">合规 ' + escHtml(rk.compliance_rate_pct) + "%</span></div></div>";
    }
    $("boardOrgRankings").innerHTML = rHtml || '<div class="muted small">加载跨机构汇总中…</div>';

    var cases = state.allCases || [];
    $("boardFeedSummary").textContent = "共 " + cases.length + " 份跨机构评估档案";
    var fHtml = "";
    for (var c = 0; c < Math.min(cases.length, 7); c++) {
      var item = cases[c];
      var src = item.source_type === "real_device" ? "【真机】" : "【评估】";
      fHtml += '<div class="bfeed-item" data-order="' + escHtml(item.order_code) + '">';
      fHtml += '<div class="bfeed-left"><strong>' + escHtml(src + item.order_code + " · " + item.org_name) + "</strong>";
      fHtml += "<span>" + escHtml(item.workflow_state_label + " · " + (item.key_finding || item.title)) + "</span></div>";
      fHtml += '<span class="pill ' + verdictTone(item.overall_verdict) + '">' + escHtml(verdictText(item.overall_verdict, item.overall_verdict_label)) + "</span>";
      fHtml += "</div>";
    }
    $("boardFeedList").innerHTML = fHtml;

    var feedRows = $("boardFeedList").querySelectorAll(".bfeed-item");
    for (var f = 0; f < feedRows.length; f++) {
      feedRows[f].addEventListener("click", function () {
        var code = this.getAttribute("data-order");
        if (code) openCaseDrawer(code);
      });
    }
  }

  function drawRadarCanvas(canvasId, points, darkTheme) {
    var canvas = $(canvasId);
    if (!canvas) return;
    var ctx = canvas.getContext("2d");
    var w = canvas.width;
    var h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    ctx.fillStyle = darkTheme ? "#081425" : "#f8fafc";
    ctx.fillRect(0, 0, w, h);

    if (!points || points.length < 2) {
      ctx.fillStyle = darkTheme ? "#64748b" : "#94a3b8";
      ctx.font = "11px Microsoft YaHei, sans-serif";
      ctx.fillText("暂无今日 K6 连续体征曲线样本", 10, h / 2 + 4);
      return;
    }

    var n = points.length;
    for (var i = 0; i < n; i++) {
      if (points[i].is_bed) {
        var x = (i / (n - 1)) * w;
        ctx.fillStyle = darkTheme ? "rgba(56, 189, 248, 0.14)" : "rgba(14, 165, 233, 0.10)";
        ctx.fillRect(x, 0, Math.max(2, w / n), h);
      }
    }

    ctx.beginPath();
    ctx.strokeStyle = darkTheme ? "#38bdf8" : "#1d4ed8";
    ctx.lineWidth = 1.6;
    var started = false;
    for (var j = 0; j < n; j++) {
      var hr = points[j].hr;
      if (hr && hr >= 30 && hr <= 180) {
        var xh = (j / (n - 1)) * w;
        var yh = h - ((hr - 30) / 130) * (h - 12) - 6;
        if (!started) { ctx.moveTo(xh, yh); started = true; } else { ctx.lineTo(xh, yh); }
      } else {
        started = false;
      }
    }
    ctx.stroke();

    ctx.beginPath();
    ctx.strokeStyle = darkTheme ? "#34d399" : "#0f766e";
    ctx.lineWidth = 1.4;
    started = false;
    for (var k = 0; k < n; k++) {
      var br = points[k].br;
      if (br && br >= 4 && br <= 45) {
        var xb = (k / (n - 1)) * w;
        var yb = h - ((br - 4) / 36) * (h - 12) - 6;
        if (!started) { ctx.moveTo(xb, yb); started = true; } else { ctx.lineTo(xb, yb); }
      } else {
        started = false;
      }
    }
    ctx.stroke();
  }

  // ---- Detail Drawer (QC Reviewer, Med Auditor, Executive Read-Only) ----
  function openCaseDrawer(orderCode) {
    state.selectedOrderCode = orderCode;
    apiGet("api/cases/" + encodeURIComponent(orderCode))
      .then(function (detail) {
        renderDrawer(detail);
        $("detailBackdrop").classList.remove("hidden");
        $("detailDrawer").classList.remove("hidden");
      })
      .catch(function (err) {
        showToast("加载评估单失败：" + err.message);
      });
  }

  function closeCaseDrawer() {
    state.selectedOrderCode = null;
    $("detailBackdrop").classList.add("hidden");
    $("detailDrawer").classList.add("hidden");
  }

  function renderDrawer(d) {
    var tone = verdictTone(d.overall_verdict);
    var srcPill = d.source_type === "real_device"
      ? '<span class="pill info">真机实测存证</span>'
      : '<span class="pill neutral">评估单</span>';

    $("drawerBadges").innerHTML =
      srcPill +
      '<span class="pill ' + workflowTone(d.workflow_state) + '">流转：' + escHtml(d.workflow_state_label) + "</span>" +
      '<span class="pill neutral">' + escHtml(d.device_sku_label || d.device_sku) + "</span>" +
      '<span class="pill ' + tone + '">' + escHtml(verdictText(d.overall_verdict, d.overall_verdict_label)) + "</span>";

    $("drawerTitle").textContent = d.order_code + " · " + d.title;
    $("drawerCertLine").textContent =
      "执行机构：" + (d.org_name || "--") + " | 凭证号：" + (d.certificate_id || "待采集生成") +
      " | SHA-256：" + (d.sha256 ? d.sha256.slice(0, 22) + "…" : "--");

    var pdfBtn = $("btnOpenPdfVoucher");
    var canPdf = hasPerm("can_export_pdf") && !!d.report;
    pdfBtn.classList.toggle("hidden", !canPdf);
    if (canPdf) {
      var stView = (state.user && state.user.stakeholder_view) || "all";
      pdfBtn.href = "api/compliance/report.html?order_code=" + encodeURIComponent(d.order_code) + "&role=" + encodeURIComponent(stView);
    }

    var rep = d.report || null;
    var sv = d.stakeholder_view || {};
    var ac = d.assessment_checks || {};
    var adl = d.adl_benchmark || {};
    var gates = (rep && rep.data_gates) || [];

    var html = "";

    // Check-in & Workflow metadata strip
    html += '<div class="drawer-section">';
    html += "<h3>跨机构流转与实名签到档案</h3>";
    html += '<div class="task-meta-grid">';
    html += "<div><span>参保人（脱敏）</span><strong>" + escHtml(d.case_code + " · " + d.masked_name) + "</strong></div>";
    html += "<div><span>执行机构 / 评估员</span><strong>" + escHtml(d.org_name + " · " + d.staff_code) + "</strong></div>";
    html += "<div><span>实名签到方式与地点</span><strong>" + escHtml((d.checkin_method || "待签到") + (d.checkin_location ? (" · " + d.checkin_location) : "")) + "</strong></div>";
    html += "<div><span>签到时间戳</span><strong>" + escHtml(d.checkin_at ? d.checkin_at.slice(0, 19).replace("T", " ") : "尚未签到") + "</strong></div>";
    html += "</div></div>";

    if (!rep) {
      html += '<div class="drawer-section"><h3>现场数据尚未采集</h3>';
      html += '<p class="muted" style="margin:0">该评估单当前处于「' + escHtml(d.workflow_state_label) + '」状态，需等待现场评估员（' + escHtml(d.assessor_username || d.staff_code) + '）完成实名定位签到并提交设备采集结果后，系统将自动生成 5 项门禁与确定性核验报告。</p></div>';
    } else {
      // 1. Dual-Side Fake Assessment Summary
      html += '<div class="drawer-section">';
      html += "<h3>反假评估双维核验结论</h3>";
      html += '<div class="dual-check-grid">';
      html += '<div class="dual-check-box ' + verdictTone(ac.assessor_status) + '"><strong>① 查评估师（过程合规）</strong><div class="cell-sub" style="margin-top:4px">' + escHtml(ac.assessor_summary || "") + "</div></div>";
      html += '<div class="dual-check-box ' + verdictTone(ac.rebound_status) + '"><strong>② 查参保人（走后演戏反差）</strong><div class="cell-sub" style="margin-top:4px">' + escHtml(ac.rebound_summary || "") + "</div></div>";
      html += "</div>";
      html += '<p style="margin:10px 0 6px"><strong>确定性建议：' + escHtml(sv.decision_label || sv.decision || "") + "</strong> — " + escHtml(sv.action || d.description) + "</p>";

      if (hasPerm("can_med_audit")) {
        html += '<div class="order-controls" style="margin-top:8px">';
        html += '<select id="drawerProfileSel" class="select small">';
        html += '<option value="demo_quick"' + (d.profile_id === "demo_quick" ? " selected" : "") + ">快速核验门槛（demo_quick）</option>";
        html += '<option value="production_ltc"' + (d.profile_id === "production_ltc" ? " selected" : "") + ">医保正式评估门槛（production_ltc · ≥300s）</option>";
        html += "</select>";
        html += '<label class="checkbox-label" style="align-items:center"><input type="checkbox" id="drawerCogChk"' + (d.cognitive_exempt ? " checked" : "") + " /><span>认知重度失智豁免</span></label>";
        html += '<button type="button" class="btn secondary small" id="btnReevaluateCase">按当前参数重算</button>';
        html += "</div>";
      }
      html += "</div>";

      // 2. National ADL 30-pt Benchmark
      html += '<div class="drawer-section">';
      html += "<h3>国家失能评估标准 · ADL 移动分项对照（满分 30 分）</h3>";
      if (adl.applicable) {
        html += '<div class="adl-grid">';
        html += '<div class="adl-box"><span>床椅转移（15分）</span><strong>' + escHtml(adl.transfer_score) + " / 15</strong><small>" + escHtml(adl.transfer_label) + "</small></div>";
        html += '<div class="adl-box"><span>平地行走（15分）</span><strong>' + escHtml(adl.walking_score) + " / 15</strong><small>" + escHtml(adl.walking_label) + "</small></div>";
        html += '<div class="adl-box"><span>移动参考定级</span><strong>' + escHtml(adl.mobility_total) + " / 30</strong><small>" + escHtml(adl.reference_grade) + "</small></div>";
        html += "</div>";
        html += '<div class="adl-verdict-line" style="margin-top:7px">' + escHtml(adl.consistency_label || "") + "</div>";
      } else {
        html += '<p class="muted" style="margin:0">' + escHtml(adl.reason || "当前设备形态不输出失能定级。") + "</p>";
      }
      html += "</div>";

      // 3. 5 Data Trust Gates
      html += '<div class="drawer-section">';
      html += "<h3>前置 5 项防作弊与数据门禁</h3>";
      html += '<table class="clause-table"><thead><tr><th>门禁</th><th>校验项</th><th>结论</th><th>实测观察值</th></tr></thead><tbody>';
      for (var i = 0; i < gates.length; i++) {
        var g = gates[i];
        html += "<tr><td class='mono'>" + escHtml(g.clause_id) + "</td><td>" + escHtml(g.title) + "</td><td><span class='pill " + verdictTone(g.status) + "'>" + escHtml(g.status) + "</span></td><td>" + escHtml(g.observed) + "</td></tr>";
      }
      html += "</tbody></table></div>";

      // 4. Deterministic Clauses
      html += '<div class="drawer-section">';
      html += "<h3>确定性评估规则条款明细</h3>";
      html += '<table class="clause-table"><thead><tr><th>条款编号</th><th>规则名称</th><th>结论</th><th>实测依据</th></tr></thead><tbody>';
      var pillars = rep.pillars || {};
      var pKeys = ["fake_assessment", "fake_disability", "fake_service"];
      for (var pk = 0; pk < pKeys.length; pk++) {
        var clauses = (pillars[pKeys[pk]] && pillars[pKeys[pk]].clauses) || [];
        for (var ci = 0; ci < clauses.length; ci++) {
          var cl = clauses[ci];
          html += "<tr><td class='mono'>" + escHtml(cl.clause_id) + "</td><td>" + escHtml(cl.title) + "</td><td><span class='pill " + verdictTone(cl.status) + "'>" + escHtml(cl.status) + "</span></td><td>" + escHtml(cl.observed) + "</td></tr>";
        }
      }
      html += "</tbody></table></div>";

      // 5. Privacy-Free Keyframes
      var kfs = rep.evidence_keyframes || [];
      if (kfs.length > 0) {
        html += '<div class="drawer-section">';
        html += "<h3>无隐私纯人像关键帧证据（零可见光人脸）</h3>";
        html += '<div class="keyframe-grid">';
        for (var kf = 0; kf < kfs.length; kf++) {
          html += '<div class="kf-card"><img src="' + escHtml(kfs[kf].data_uri) + '" alt="无隐私关键帧" /><p>' + escHtml(kfs[kf].caption || ("关键帧 #" + (kf + 1))) + "</p></div>";
        }
        html += "</div></div>";
      }
    }

    // 6. Role-Specific Workflow Review Actions
    var avail = d.available_actions || [];
    html += '<div class="drawer-section">';
    html += "<h3>本岗位审批处置与跨机构留痕</h3>";
    html += '<div class="review-box">';
    if (avail.length > 0) {
      html += '<textarea id="drawerReviewNote" class="review-note" placeholder="可选填写质控意见、终审理由或退回重评要求（严禁录入手机号等个人隐私）"></textarea>';
      html += '<div class="review-actions-row">';
      for (var ai = 0; ai < avail.length; ai++) {
        var act = avail[ai];
        var btnCls = act.style === "pass" ? "success" : (act.style === "fail" ? "danger" : "warning");
        html += '<button type="button" class="btn ' + btnCls + ' small btn-review-act" data-action="' + escHtml(act.action_code) + '">' + escHtml(act.label) + "</button>";
      }
      html += "</div>";
    } else {
      html += '<p class="muted small" style="margin:0">当前岗位（' + escHtml(state.user ? state.user.role_label : "") + '）为只读或非审单角色，不可执行审批修改操作。</p>';
    }

    var trail = d.review_actions || [];
    if (trail.length > 0) {
      html += '<ul class="small muted" style="margin:6px 0 0;padding-left:18px">';
      for (var ti = 0; ti < trail.length; ti++) {
        var tr = trail[ti];
        html += "<li><strong>" + escHtml(tr.action_label) + "</strong>（" + escHtml(tr.operator_label || tr.role_label) + " · " + escHtml((tr.created_at || "").slice(0, 19).replace("T", " ")) + "）" + (tr.note ? " — " + escHtml(tr.note) : "") + "</li>";
      }
      html += "</ul>";
    }
    html += "</div></div>";

    $("drawerBody").innerHTML = html;

    var reBtn = $("btnReevaluateCase");
    if (reBtn) {
      reBtn.addEventListener("click", function () {
        reBtn.disabled = true;
        reBtn.textContent = "重算中…";
        apiPost("api/cases/" + encodeURIComponent(d.order_code) + "/reevaluate", {
          profile_id: $("drawerProfileSel").value,
          cognitive_exempt: $("drawerCogChk").checked
        }).then(function (updated) {
          renderDrawer(updated);
          refreshAllData();
          showToast("已完成确定性重算并更新凭证指纹");
        }).catch(function (err) {
          showToast("重算失败：" + err.message);
        }).finally(function () {
          reBtn.disabled = false;
          reBtn.textContent = "按当前参数重算";
        });
      });
    }

    var actBtns = $("drawerBody").querySelectorAll(".btn-review-act");
    for (var bi = 0; bi < actBtns.length; bi++) {
      actBtns[bi].addEventListener("click", function () {
        var acCode = this.getAttribute("data-action");
        var note = ($("drawerReviewNote") && $("drawerReviewNote").value) || "";
        apiPost("api/cases/" + encodeURIComponent(d.order_code) + "/review", {
          action_code: acCode,
          note: note
        }).then(function (res) {
          if (res && res.case) renderDrawer(res.case);
          refreshAllData();
          showToast("审批流转已记录并同步至 PDF 凭证");
        }).catch(function (err) {
          showToast("提交失败：" + err.message);
        });
      });
    }
  }

  // ---- Data Loading & Live WS ----
  function loadFilteredCases() {
    if (!state.user || (state.user.role !== "qc_reviewer" && state.user.role !== "med_auditor")) {
      return Promise.resolve();
    }
    var url = "api/cases?source_type=" + encodeURIComponent(state.sourceTab) +
      "&workflow_state=" + encodeURIComponent(state.filterWorkflow) +
      "&device_sku=" + encodeURIComponent(state.filterSku) +
      "&verdict=" + encodeURIComponent(state.filterVerdict);
    return apiGet(url).then(function (res) {
      state.filteredCases = (res && res.cases) || [];
      renderOrdersTable();
    });
  }

  function loadBeneficiaries() {
    if (!hasPerm("can_edit_beneficiary") && !hasPerm("can_view_rebound_and_audit")) {
      return Promise.resolve();
    }
    return apiGet("api/beneficiaries").then(function (res) {
      state.beneficiaries = (res && res.beneficiaries) || [];
      renderSubjectsTable();
    });
  }

  function loadRadarToday() {
    if (!hasPerm("can_live_penetrate") && !hasPerm("can_view_board")) return;
    if (state.deviceSku === "portable_ir_service") return;
    var dev = (state.liveStatus && state.liveStatus.device_id) || "ASH01202";
    apiGet("api/radar/today?device_id=" + encodeURIComponent(dev) + "&window=180")
      .then(function (res) {
        if (res && !res.disabled_by_sku) {
          state.radarPoints = res.points || [];
          drawRadarCanvas("radarTrendCanvas", state.radarPoints, false);
          if (state.boardOpen) drawRadarCanvas("boardRadarCanvas", state.radarPoints, true);
        }
      })
      .catch(function () {});
  }

  function refreshAllData() {
    if (!state.user) return Promise.resolve();
    return Promise.all([
      apiGet("api/overview?device_sku=" + encodeURIComponent(state.deviceSku)),
      apiGet("api/cases"),
      loadFilteredCases()
    ]).then(function (results) {
      state.overview = results[0];
      state.allCases = (results[1] && results[1].cases) || [];
      renderOverviewAndHome();
      if (state.boardOpen) renderBoard();
    }).catch(function (err) {
      showToast("数据刷新失败：" + err.message);
    });
  }

  function switchLiveDevice(dev) {
    apiPost("api/live/device", { device_id: dev }).then(function (st) {
      renderLiveStatus(st);
      loadRadarToday();
      showToast("已切换督导终端：" + dev);
    }).catch(function (err) {
      showToast("切换终端失败：" + err.message);
    });
  }

  function disconnectLiveWs() {
    if (state.wsReconnectTimer) {
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = null;
    }
    if (state.ws) {
      try {
        state.ws.onclose = null;
        state.ws.close();
      } catch (e) {}
      state.ws = null;
    }
  }

  function connectLiveWs() {
    disconnectLiveWs();
    if (!state.user || (!hasPerm("can_live_penetrate") && !hasPerm("can_view_board"))) return;
    var wsUrl = new URL("ws/live", window.location.href);
    wsUrl.protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    var ws = new WebSocket(wsUrl.href);
    ws.binaryType = "arraybuffer";
    state.ws = ws;

    ws.onmessage = function (ev) {
      if (!(ev.data instanceof ArrayBuffer)) return;
      var buf = ev.data;
      if (buf.byteLength < 8) return;
      var dv = new DataView(buf);
      var metaLen = dv.getUint32(0, true);
      if (4 + metaLen >= buf.byteLength) return;
      try {
        var metaStr = new TextDecoder("utf-8").decode(new Uint8Array(buf, 4, metaLen));
        renderLiveStatus(JSON.parse(metaStr));
      } catch (e) {}

      var blob = new Blob([new Uint8Array(buf, 4 + metaLen)], { type: "image/jpeg" });
      var nextUrl = URL.createObjectURL(blob);
      var targets = ["liveCanvasImg", "homeMiniImg", "boardCanvasImg"];
      for (var t = 0; t < targets.length; t++) {
        var img = $(targets[t]);
        if (img) img.src = nextUrl;
      }
      if (state.lastFrameBlobUrl) URL.revokeObjectURL(state.lastFrameBlobUrl);
      state.lastFrameBlobUrl = nextUrl;
    };

    ws.onclose = function () {
      if (state.user && (hasPerm("can_live_penetrate") || hasPerm("can_view_board"))) {
        state.wsReconnectTimer = setTimeout(connectLiveWs, 3500);
      }
    };
  }

  function updateBoardClock() {
    var el = $("boardClock");
    if (!el) return;
    var now = new Date();
    var pad = function (n) { return n < 10 ? "0" + n : String(n); };
    el.textContent = now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" + pad(now.getDate()) +
      " " + pad(now.getHours()) + ":" + pad(now.getMinutes()) + ":" + pad(now.getSeconds());
  }

  // ---- Event Wiring ----
  function bindEvents() {
    $("loginForm").addEventListener("submit", function (e) {
      e.preventDefault();
      submitLogin($("loginUsername").value.trim(), $("loginPassword").value);
    });

    $("btnLogout").addEventListener("click", logout);

    var navBtns = $("sidebarNav").querySelectorAll(".nav-item");
    for (var i = 0; i < navBtns.length; i++) {
      navBtns[i].addEventListener("click", function () {
        switchView(this.getAttribute("data-view"));
      });
    }

    $("btnGoAllOrders").addEventListener("click", function () { switchView("orders"); });
    $("btnGoLive").addEventListener("click", function () { switchView("live"); });
    $("btnEnterBoard").addEventListener("click", function () { toggleBoard(true); });
    $("btnExitBoard").addEventListener("click", function () {
      if (state.user && state.user.role === "executive") {
        logout();
      } else {
        toggleBoard(false);
      }
    });

    // Dispatch Form
    $("dispatchForm").addEventListener("submit", function (e) {
      e.preventDefault();
      var btn = $("btnDispatchSubmit");
      btn.disabled = true;
      apiPost("api/tasks/dispatch", {
        masked_name: $("dispName").value.trim(),
        region_tag: $("dispRegion").value.trim(),
        disability_level: $("dispDisability").value,
        assessor_username: $("dispAssessor").value,
        device_id: $("dispDeviceId").value.trim(),
        device_sku: $("dispSku").value,
        scheduled_window: $("dispWindow").value.trim(),
        scenario_sample: $("dispSample").value,
        cognitive_exempt: $("dispCogExempt").checked
      }).then(function (res) {
        var code = (res && res.case && res.case.order_code) || "";
        showToast("派单成功：" + code + "，已下发至现场评估员任务队列");
        refreshAllData();
      }).catch(function (err) {
        showToast("派单失败：" + err.message);
      }).finally(function () {
        btn.disabled = false;
      });
    });

    // Orders tabs & filters
    var tabBtns = $("sourceTabBar").querySelectorAll(".tab-btn");
    for (var t = 0; t < tabBtns.length; t++) {
      tabBtns[t].addEventListener("click", function () {
        var src = this.getAttribute("data-source");
        if (!src || src === state.sourceTab) return;
        state.sourceTab = src;
        for (var j = 0; j < tabBtns.length; j++) {
          tabBtns[j].classList.toggle("active", tabBtns[j].getAttribute("data-source") === src);
        }
        loadFilteredCases();
      });
    }

    $("filterWorkflow").addEventListener("change", function () {
      state.filterWorkflow = this.value;
      loadFilteredCases();
    });
    $("filterSku").addEventListener("change", function () {
      state.filterSku = this.value;
      loadFilteredCases();
    });
    $("filterVerdict").addEventListener("change", function () {
      state.filterVerdict = this.value;
      loadFilteredCases();
    });
    $("btnResetDrill").addEventListener("click", function () {
      apiPost("api/demo/reset", {}).then(function () {
        refreshAllData();
        showToast("演示任务与审批状态已重置");
      }).catch(function (err) {
        showToast("重置失败：" + err.message);
      });
    });

    // Live supervision controls
    $("selectDevice").addEventListener("change", function () { switchLiveDevice(this.value); });

    var skuBtns = $("skuSwitcher").querySelectorAll(".seg-mini-btn");
    for (var s = 0; s < skuBtns.length; s++) {
      skuBtns[s].addEventListener("click", function () {
        var sku = this.getAttribute("data-sku");
        apiPost("api/live/profile", { device_sku: sku }).then(function (st) {
          renderLiveStatus(st);
          if (sku !== "portable_ir_service") loadRadarToday();
        }).catch(function (err) { showToast(err.message); });
      });
    }

    var vmBtns = $("viewModeGroup").querySelectorAll(".seg-mini-btn");
    for (var v = 0; v < vmBtns.length; v++) {
      vmBtns[v].addEventListener("click", function () {
        apiPost("api/live/profile", { view_mode: this.getAttribute("data-view") }).then(renderLiveStatus).catch(function () {});
      });
    }

    $("selectLiveDisability").addEventListener("change", function () {
      apiPost("api/live/profile", { disability_level: this.value }).then(renderLiveStatus).catch(function () {});
    });

    $("chkCognitiveExempt").addEventListener("change", function () {
      apiPost("api/live/profile", { cognitive_exempt: this.checked }).then(function (st) {
        renderLiveStatus(st);
        showToast(st.cognitive_exempt ? "已开启认知重度失智豁免" : "已关闭失智豁免");
      }).catch(function () {});
    });

    $("btnStartLiveSession").addEventListener("click", function () {
      var mode = $("selectLiveAuditMode").value;
      apiPost("api/live/session/start", { mode: mode }).then(function (st) {
        renderLiveStatus(st);
        showToast("上门评估计时已启动，结束后点击「结束评估并签发凭证」");
      }).catch(function (err) {
        showToast("启动计时失败：" + err.message);
      });
    });

    $("btnGenerateRealOrder").addEventListener("click", function () {
      var btn = this;
      var mode = $("selectLiveAuditMode").value;
      btn.disabled = true;
      btn.textContent = "正在核验出证…";
      apiPost("api/live/create_order", {
        mode: mode,
        profile_id: "demo_quick"
      }).then(function (res) {
        if (res && res.status) renderLiveStatus(res.status);
        return refreshAllData().then(function () {
          if (res && res.case && res.case.order_code) {
            openCaseDrawer(res.case.order_code);
            showToast("真机评估核验单已签发：" + res.case.order_code);
          }
        });
      }).catch(function (err) {
        showToast("签发失败：" + err.message, 4500);
      }).finally(function () {
        btn.disabled = false;
        btn.textContent = "结束评估并签发凭证";
      });
    });

    $("btnCloseDrawer").addEventListener("click", closeCaseDrawer);
    $("detailBackdrop").addEventListener("click", closeCaseDrawer);
  }

  function init() {
    bindEvents();
    updateBoardClock();
    state.clockTimer = setInterval(updateBoardClock, 1000);

    apiGet("api/auth/me").then(function (res) {
      renderDemoAccounts((res && res.demo_accounts) || []);
      if (res && res.authenticated && res.user) {
        enterSession(res.user);
      } else {
        $("loginScreen").classList.remove("hidden");
        $("adminShell").classList.add("hidden");
        $("boardOverlay").classList.add("hidden");
      }
    }).catch(function (err) {
      showToast("系统初始化失败：" + err.message, 4500);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
