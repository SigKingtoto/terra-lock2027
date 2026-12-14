/**
 * TerraLock — 锁屏交互层
 *
 * 桌面应用通过 window.pywebview.api 与 Python 外壳通信：
 *   has_password()         是否已设置密码
 *   set_password(pwd)      首次设置密码
 *   verify_password(pwd)   验证密码，成功后 Python 关闭窗口回到桌面
 *   reset_password()       清除密码
 *   app_info()             应用信息
 *
 * 直接用浏览器打开 index.html 时自动降级为预览模式（localStorage）。
 */
(() => {
  "use strict";

  const $ = (s) => document.querySelector(s);
  const WEEK = "日一二三四五六";

  const RESET_LABEL = "忘记密码";
  let resetArmed = false;
  let resetArmTimer = null;
  let failedAttempts = 0;
  let cooldownTimer = null;  // P2-3 倒计时（复用）
  let triggerDebounce = null;  // P1-2 防抖
  const PASSWORD_POLICY = "密码必须≥6位且非纯数字，建议≥8位含字母数字";
  let busy = false;
  let triggerCheckSeq = 0;   // 异步校验竞态保护：只认最后一次输入
  let emergencyMode = false; // 应急退出认证态：输入框用于校验管理触发码
  let backMode = false;      // 返回桌面认证态：输入框用于校验触发码后回桌面
  let idleTimer = null;      // 自动空闲锁屏 timer
  let idleSeconds = 0;       // 前端空闲秒数（实时更新显示）

  /* ---------- 时钟 ---------- */
  function startClock() {
    const clock = $("#lock-clock");
    const date = $("#lock-date");
    const tick = () => {
      const d = new Date();
      clock.textContent = [d.getHours(), d.getMinutes()]
        .map((n) => String(n).padStart(2, "0")).join(":");
      date.textContent = `${d.getFullYear()} 年 ${d.getMonth() + 1} 月 ${d.getDate()} 日 · 星期${WEEK[d.getDay()]}`;
    };
    tick();
    setInterval(tick, 1000);
  }

  /* ---------- 自动空闲锁屏 ---------- */
  function startIdleTimer() {
    const idleEl = $("#idle-timer");
    const checkIdle = async () => {
      if (busy || emergencyMode || backMode) return;
      try {
        const r = await currentApi().checkAutoRelock();
        if (r.ok) {
          idleSeconds = r.idle || 0;
          const threshold = (r.threshold || 5) * 60;
          if (idleEl) {
            if (r.auto_relock) {
              idleEl.textContent = "检测到空闲超时，正在返回桌面…";
              idleEl.className = "lock-msg lock-msg error";
            } else {
              const mins = Math.floor(idleSeconds / 60);
              const secs = idleSeconds % 60;
              idleEl.textContent = `空闲 ${mins}:${String(secs).padStart(2, "0")} · ${threshold - idleSeconds}s 后自动锁屏`;
              idleEl.className = "lock-msg";
            }
          }
        }
      } catch (_) {}
    };
    checkIdle();
    idleTimer = setInterval(checkIdle, IDLE_REPORT_INTERVAL * 1000);
  }

  function resetIdleTimer() {
    if (idleTimer) clearInterval(idleTimer);
    idleTimer = null;
    idleSeconds = 0;
    const idleEl = $("#idle-timer");
    if (idleEl) idleEl.textContent = "";
  }

  /* ---------- 状态提示 ---------- */
  function msg(text, kind) {
    const el = $("#lock-msg");
    el.textContent = text || "";
    el.className = "lock-msg" + (kind ? " " + kind : "");
  }

  function updateAttemptCount(count) {
    const el = $("#attempt-count");
    if (!el) return;
    if (count <= 0) {
      el.textContent = "";
      el.className = "lock-msg";
    } else {
      const remaining = 5 - count;
      el.textContent = `错误 ${count}/5${remaining > 0 ? ` · 再错 ${remaining} 次锁定` : ""}`;
      el.className = "lock-msg" + (count >= 3 ? " error" : "");
    }
  }

  function shake() {
    const bottom = $(".lock-bottom");
    bottom.classList.remove("shake");
    void bottom.offsetWidth; // reflow
    bottom.classList.add("shake");
  }

  // 服务端权威倒计时：按 remain 秒实时递减显示，结束自动清空并复位输入状态
  let countdownTimer = null;
  function startCooldown(remain, prefix) {
    if (countdownTimer) clearInterval(countdownTimer);
    const input = $("#unlock-pwd");
    let left = Math.max(1, Number(remain) || 1);
    const render = () => msg(`${prefix}${left} 秒后再试`, "error");
    render();
    if (input) input.disabled = true;
    countdownTimer = setInterval(() => {
      left -= 1;
      if (left <= 0) {
        clearInterval(countdownTimer);
        countdownTimer = null;
        if (input) { input.disabled = false; input.value = ""; }
        failedAttempts = 0;
        msg("");
        if (input) input.focus();
      } else {
        render();
      }
    }, 1000);
  }

  /* ---------- API 适配 ---------- */
  const PreviewApi = {
    hasPassword: () => Promise.resolve(!!localStorage.getItem("terralock_preview_pwd")),
    hasCustomTrigger: () => Promise.resolve(!!localStorage.getItem("terralock_preview_trigger")),
    setPassword: (pwd, trigger) => {
      localStorage.setItem("terralock_preview_pwd", pwd);
      localStorage.setItem("terralock_preview_trigger", trigger || "");
      return Promise.resolve({ ok: true, msg: "密码已设置（预览模式）" });
    },
    checkTrigger: (value) => Promise.resolve(
      !!value && localStorage.getItem("terralock_preview_trigger") === value
    ),
    verifyPassword: (pwd) => {
      const ok = localStorage.getItem("terralock_preview_pwd") === pwd;
      return Promise.resolve({ ok, msg: ok ? "验证通过（预览模式）" : "密码错误" });
    },
    resetPassword: () => {
      localStorage.removeItem("terralock_preview_pwd");
      localStorage.removeItem("terralock_preview_trigger");
      return Promise.resolve({ ok: true, msg: "密码已清除" });
    },
    // 预览模式无真实窗口可隐藏，直接标记成功即可
    directUnlock: () => Promise.resolve({ ok: true, msg: "已进入桌面（预览模式）" }),
    verifyEmergency: (trigger) => Promise.resolve(
      localStorage.getItem("terralock_preview_trigger") === trigger
        ? { ok: true, msg: "认证通过" } : { ok: false, msg: "触发码错误" }
    ),
    abandonLock: (trigger) => Promise.resolve(
      localStorage.getItem("terralock_preview_trigger") === trigger
        ? { ok: true, msg: "已返回桌面" } : { ok: false, msg: "触发码错误" }
    ),
    cancelEmergency: () => Promise.resolve({ ok: true }),
    reportActivity: () => Promise.resolve({ ok: true }),
    checkAutoRelock: () => Promise.resolve({ ok: true, auto_relock: false, idle: 0 }),
    pollCommands: () => Promise.resolve([]),
    appInfo: () => Promise.resolve({ version: "预览模式", mode: "browser" })
  };

  const DesktopApi = {
    hasPassword: () => window.pywebview.api.has_password(),
    hasCustomTrigger: () => window.pywebview.api.has_custom_trigger(),
    setPassword: (pwd, trigger) => window.pywebview.api.set_password(pwd, trigger),
    checkTrigger: (value) => window.pywebview.api.check_trigger(value),
    verifyPassword: (pwd) => window.pywebview.api.verify_password(pwd),
    verifyEmergency: (trigger) => window.pywebview.api.verify_emergency(trigger),
    abandonLock: (trigger) => window.pywebview.api.abandon_lock(trigger),
    reportActivity: () => window.pywebview.api.report_activity(),
    checkAutoRelock: () => window.pywebview.api.check_auto_relock(),
    resetPassword: () => window.pywebview.api.reset_password(),
    directUnlock: () => window.pywebview.api.direct_unlock(),
    pollCommands: () => window.pywebview.api.poll_commands(),
    appInfo: () => window.pywebview.api.app_info()
  };

  function currentApi() {
    return (window.pywebview && window.pywebview.api) ? DesktopApi : PreviewApi;
  }

  /* ---------- 密码重置入口：触发式显示 ---------- */
  function showResetEntry() {
    const sep = $("#reset-sep");
    const btn = $("#reset-btn");
    if (sep) sep.hidden = false;
    if (btn) btn.hidden = false;
  }

  function hideResetEntry() {
    const sep = $("#reset-sep");
    const btn = $("#reset-btn");
    if (sep) sep.hidden = true;
    if (btn) btn.hidden = true;
    resetArmed = false;
    clearTimeout(resetArmTimer);
    if (btn) btn.textContent = RESET_LABEL;
  }

  // 输入管理触发码：由 Python 端哈希校验，只打开重置入口，不计入失败次数
  async function consumeTrigger(value) {
    if (!value) return false;
    const seq = ++triggerCheckSeq;
    let ok = false;
    try {
      ok = await currentApi().checkTrigger(value);
    } catch (_) { /* 外壳不可用时静默 */ }
    if (seq !== triggerCheckSeq || !ok) return false;
    showResetEntry();
    const input = $("#unlock-pwd");
    if (input) input.value = "";
    msg("密码重置入口已开启", "success");
    return true;
  }

  /* ---------- 小眼睛：显示 / 隐藏密码 ---------- */
  function bindEyeToggles() {
    document.querySelectorAll(".lock-eye").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = document.getElementById(btn.dataset.eyeFor);
        if (!input) return;
        const show = input.type === "password";
        input.type = show ? "text" : "password";
        btn.classList.toggle("is-visible", show);
        btn.setAttribute("aria-pressed", String(show));
        btn.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
        // 切换后把光标还给输入框，方便继续输入/核对
        input.focus();
        try { input.setSelectionRange(input.value.length, input.value.length); } catch (_) {}
      });
    });
  }

  function clearCooldown() {
    if (countdownTimer) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function hidePostReset() {
    const el = $("#post-reset");
    if (el) el.hidden = true;
  }

  /* ---------- 界面切换 ---------- */
  function showSetup() {
    hideResetEntry();
    hidePostReset();
    $("#setup-form").hidden = false;
    $("#unlock-form").hidden = true;
    $("#lock-label").textContent = "首次使用 · 设置解锁密码与管理触发码";
    msg("");
    setTimeout(() => $("#setup-p1").focus(), 100);
  }

  function showUnlock() {
    emergencyMode = false;
    backMode = false;
    clearCooldown();
    failedAttempts = 0;
    updateAttemptCount(0);
    hideResetEntry();
    hidePostReset();
    $("#setup-form").hidden = true;
    $("#unlock-form").hidden = false;
    $("#lock-label").textContent = "输入密码解锁电脑";
    $("#unlock-pwd").placeholder = "输入锁屏密码";
    msg("");
    setTimeout(() => $("#unlock-pwd").focus(), 100);
  }

  function showEmergencyAuth() {
    emergencyMode = true;
    clearCooldown();
    hideResetEntry();
    hidePostReset();
    $("#setup-form").hidden = true;
    $("#unlock-form").hidden = false;
    $("#lock-label").textContent = "应急退出 · 需管理触发码认证";
    $("#unlock-pwd").placeholder = "输入管理触发码";
    msg("输入管理触发码并回车确认退出 · 按 Esc 取消", "error");
    const input = $("#unlock-pwd");
    input.value = "";
    setTimeout(() => input.focus(), 100);
  }

  function showBackAuth() {
    backMode = true;
    clearCooldown();
    hideResetEntry();
    hidePostReset();
    $("#setup-form").hidden = true;
    $("#unlock-form").hidden = false;
    $("#lock-label").textContent = "返回桌面 · 需管理触发码认证";
    $("#unlock-pwd").placeholder = "输入管理触发码";
    msg("输入管理触发码确认返回桌面 · 按 Esc 取消", "error");
    const input = $("#unlock-pwd");
    input.value = "";
    setTimeout(() => input.focus(), 100);
  }

  // 忘记密码清除成功后：不再强制重新设置，改为二选一
  function showPostReset() {
    emergencyMode = false;
    hideResetEntry();
    $("#setup-form").hidden = true;
    $("#unlock-form").hidden = true;
    $("#post-reset").hidden = false;
    $("#lock-label").textContent = "密码已清除 · 选择下一步";
    msg("");
  }

  /* ---------- 表单绑定 ---------- */
  function bindForms() {
    // 管理暗号：输入到密码框即打开重置入口（应急认证态不识别，避免干扰）。
    // 防抖：只在停止输入 180ms 后探测一次完整值。逐字符即时探测会在 GUI
    // 线程反复做 PBKDF2 并打满探测限流，既拖慢界面又易误触入口。
    let triggerDebounce = null;
    $("#unlock-pwd").addEventListener("input", (e) => {
      if (emergencyMode || backMode) return;
      const value = e.target.value;
      if (triggerDebounce) clearTimeout(triggerDebounce);
      triggerDebounce = setTimeout(() => {
        triggerDebounce = null;
        consumeTrigger(value);
      }, 180);
    });

    // Esc 取消应急认证 / 返回桌面认证态，回到正常解锁
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && (emergencyMode || backMode) && !busy) {
        showUnlock();
      }
      // 任何键盘活动都上报，重置 idle timer
      if (!busy && currentApi().reportActivity) {
        try { currentApi().reportActivity(); } catch (_) {}
      }
    });

    // 首次设置密码
    $("#setup-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (busy) return;
      const p1 = $("#setup-p1").value;
      const p2 = $("#setup-p2").value;
      const t1 = $("#setup-t1").value.trim();

      if (p1.length < 6) {
        msg("解锁密码至少需要 6 位", "error");
        shake();
        return;
      }
      if (/^\d+$/.test(p1)) {
        msg("解锁密码不能为纯数字", "error");
        shake();
        return;
      }
      if (p1 !== p2) {
        msg("两次输入的密码不一致", "error");
        shake();
        return;
      }
      if (t1.length < 4) {
        msg("管理触发码至少需要 4 位", "error");
        shake();
        return;
      }
      // 触发码若是解锁密码的前缀，输入密码过程中就会被误判为触发码
      if (p1.startsWith(t1)) {
        msg("触发码不能与解锁密码相同或为其前缀", "error");
        shake();
        return;
      }

      busy = true;
      try {
        const r = await currentApi().setPassword(p1, t1);
        if (r.ok) {
          msg("设置成功，锁屏已启用", "success");
          $("#setup-p1").value = "";
          $("#setup-p2").value = "";
          $("#setup-t1").value = "";
          setTimeout(() => { showUnlock(); busy = false; }, 800);
        } else {
          msg(r.msg || "设置失败", "error");
          shake();
          busy = false;
        }
      } catch (err) {
        msg("无法连接应用外壳：" + err, "error");
        busy = false;
      }
    });

    // 解锁
    $("#unlock-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (busy) return;
      const input = $("#unlock-pwd");
      const pwd = input.value;
      if (triggerDebounce) { clearTimeout(triggerDebounce); triggerDebounce = null; }
      if (!pwd) return;

      // 应急退出认证分支：必须校验管理触发码才允许退出
      if (emergencyMode) {
        busy = true;
        try {
          const r = await currentApi().verifyEmergency(pwd);
          if (r.ok) {
            msg("认证通过，正在退出…", "success");
            input.disabled = true;
          } else {
            failedAttempts++;
            input.value = "";
            shake();
            if (r.locked) {
              startCooldown(r.remain || 1, "尝试过于频繁，请 ");
            } else {
              msg(`${r.msg || "触发码错误"}（${failedAttempts}） · 按 Esc 取消`, "error");
            }
            busy = false;
          }
        } catch (err) {
          msg("无法连接应用外壳：" + err, "error");
          busy = false;
        }
        return;
      }

      // 返回桌面认证分支：校验触发码后隐藏锁屏回到桌面
      if (backMode) {
        busy = true;
        try {
          const r = await currentApi().abandonLock(pwd);
          if (r.ok) {
            msg("认证通过，正在返回桌面…", "success");
            input.disabled = true;
          } else {
            failedAttempts++;
            input.value = "";
            shake();
            if (r.locked) {
              startCooldown(r.remain || 1, "尝试过于频繁，请 ");
            } else {
              msg(`${r.msg || "触发码错误"}（${failedAttempts}） · 按 Esc 取消`, "error");
            }
            busy = false;
          }
        } catch (err) {
          msg("无法连接应用外壳：" + err, "error");
          busy = false;
        }
        return;
      }

      // 管理触发码只用于打开重置入口，不参与密码验证、不计入失败次数
      if (await consumeTrigger(pwd)) return;

      busy = true;
      try {
        const r = await currentApi().verifyPassword(pwd);
        if (r.ok) {
          msg("验证通过，正在解锁…", "success");
          failedAttempts = 0;
          $("#lock-ui").classList.add("unlocking");
          // Python 外壳会在短暂延时后关闭窗口，回到桌面
        } else {
          failedAttempts++;
          input.value = "";
          shake();
          updateAttemptCount(failedAttempts); // 更新错误次数显示
          if (r.locked) {
            // 服务端已锁定：显示权威倒计时，前端不再自行决定锁定策略
            startCooldown(r.remain || 1, "尝试过于频繁，请 ");
          } else {
            msg(`${r.msg || "密码错误"}（${failedAttempts}）`, "error");
            input.focus();
          }
          busy = false;
        }
      } catch (err) {
        msg("无法连接应用外壳：" + err, "error");
        busy = false;
      }
    });

    // 忘记密码：入口由管理暗号显示；点击后还需 5 秒内二次确认，杜绝一点即清除
    $("#reset-btn").addEventListener("click", async () => {
      const btn = $("#reset-btn");
      if (!resetArmed) {
        resetArmed = true;
        btn.textContent = "再次点击确认清除";
        msg("清除后须重新设置密码 · 5 秒内再次点击确认", "error");
        clearTimeout(resetArmTimer);
        resetArmTimer = setTimeout(() => {
          resetArmed = false;
          btn.textContent = RESET_LABEL;
          msg("");
        }, 5000);
        return;
      }

      clearTimeout(resetArmTimer);
      resetArmed = false;
      btn.textContent = RESET_LABEL;
      try {
        const r = await currentApi().resetPassword();
        if (r.ok) {
          failedAttempts = 0;
          showPostReset();
          msg("原密码已清除，可直接进入桌面或重新设置", "success");
        } else {
          msg(r.msg || "清除失败", "error");
        }
      } catch (err) {
        msg("操作失败：" + err, "error");
      }
    });

    // 密码清除后：直接进入桌面（走服务端授权的隐藏窗口通道）
    $("#direct-unlock-btn").addEventListener("click", async () => {
      if (busy) return;
      busy = true;
      try {
        const r = await currentApi().directUnlock();
        if (r.ok) {
          msg(r.msg || "正在进入桌面…", "success");
          $("#lock-ui").classList.add("unlocking");
          // 服务端会在确认无密码后隐藏窗口，回到桌面
        } else {
          msg(r.msg || "无法进入桌面", "error");
          shake();
          busy = false;
        }
      } catch (err) {
        msg("无法连接应用外壳：" + err, "error");
        busy = false;
      }
    });

    // 密码清除后：重新设置密码
    $("#resetup-btn").addEventListener("click", () => showSetup());

    // 返回桌面兜底：锁屏卡死 / 提交失败 / 不想继续锁屏时，
    // 验证管理触发码后隐藏锁屏回到桌面（程序继续后台运行）
    $("#back-btn").addEventListener("click", () => {
      if (busy) return;
      if (!busy && currentApi().reportActivity) {
        try { currentApi().reportActivity(); } catch (_) {}
      }
      showBackAuth();
    });
  }

  /* ---------- Ctrl+L 唤回时由 Python 调用，复位到解锁界面 ---------- */
  window.__terraRelock = function () {
    const ui = $("#lock-ui");
    if (ui) ui.classList.remove("unlocking");
    clearCooldown();
    const input = $("#unlock-pwd");
    if (input) { input.value = ""; input.disabled = false; input.type = "password"; }
    document.querySelectorAll(".lock-eye").forEach((btn) => {
      btn.classList.remove("is-visible");
      btn.setAttribute("aria-pressed", "false");
      btn.setAttribute("aria-label", "显示密码");
    });
    failedAttempts = 0;
    updateAttemptCount(0);
    busy = false;
    resetIdleTimer();
    showUnlock();
  };

  /* ---------- 后台命令轮询 ----------
   * Python 后台线程绝不跨线程调用 JS；只把动作放进队列，由这里在原线程消费。
   * 这是消除「解锁/唤回锁屏后界面卡死」的关键。
   */
  function setRotate(on) {
    const btn = $("#toggle-rotate");
    if (!btn) return;
    if (btn.classList.contains("on") !== !!on) btn.click();
  }

  function applyCommand(cmd) {
    if (!cmd || !cmd.cmd) return;
    if (cmd.cmd === "pauseRotate") {
      setRotate(false);
    } else if (cmd.cmd === "relock") {
      setRotate(true);
      if (window.__terraRelock) window.__terraRelock();
    } else if (cmd.cmd === "autoRelock") {
      // 自动锁屏触发：自动进入倒计时动画，然后回到解锁界面
      if (window.__terraRelock) window.__terraRelock();
      const idleEl = $("#idle-timer");
      if (idleEl) {
        idleEl.textContent = `空闲超时自动锁屏 · ${idleSeconds}s`;
        idleEl.className = "lock-msg lock-msg error";
      }
    } else if (cmd.cmd === "forceSetup") {
      // 密码已被清除：唤回锁屏时引导重新设置，不停在无法通过的解锁界面
      showSetup();
    } else if (cmd.cmd === "emergencyAuth") {
      showEmergencyAuth();
    }
  }

  async function pollOnce() {
    try {
      const list = await currentApi().pollCommands();
      if (Array.isArray(list)) list.forEach(applyCommand);
    } catch (_) { /* 外壳暂不可用时静默等待下一次 */ }
  }

  function startCommandPolling() {
    setInterval(pollOnce, 250);
  }

  /* ---------- 全局活动监听（鼠标/键盘活动都重置 idle timer） ---------- */
  function bindGlobalActivity() {
    let debounceTimer = null;
    document.addEventListener("mousemove", () => {
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        if (!busy && currentApi().reportActivity) {
          try { currentApi().reportActivity(); } catch (_) {}
        }
      }, 2000); // 2 秒去抖
    });
  }

  /* ---------- 淡入（等地球引擎就绪） ---------- */
  function reveal() {
    const boot = $("#boot");
    const check = setInterval(() => {
      if (!boot || boot.classList.contains("done")) {
        clearInterval(check);
        $("#lock-ui").classList.add("ready");
      }
    }, 300);
    setTimeout(() => {
      clearInterval(check);
      $("#lock-ui").classList.add("ready");
    }, 6000);
  }

  /* ---------- 启动 ---------- */
  async function boot() {
    startClock();
    bindEyeToggles();
    bindForms();
    bindGlobalActivity();
    reveal();
    startCommandPolling();
    startIdleTimer();

    try {
      const info = await currentApi().appInfo();
      if (info && info.mode === "browser") {
        $("#lock-corner").textContent = "PREVIEW MODE · 浏览器预览";
      } else if (info && info.version) {
        $("#lock-corner").textContent = `TERRALOCK ${info.version} · LOCKED`;
      }
    } catch (_) { /* 忽略 */ }

    try {
      const has = await currentApi().hasPassword();
      if (has) showUnlock();
      else showSetup();
    } catch (err) {
      msg("无法连接应用外壳", "error");
      showSetup();
    }
  }

  /* ---------- 启动编排 ----------
   * 桌面应用：等 pywebviewready（此时 api 已注入）→ DesktopApi
   * 浏览器预览：永不触发该事件，DOM 就绪后走 PreviewApi
   * 兜底：4 秒后强制启动，避免任何情况下白屏
   */
  let booted = false;
  function bootOnce() {
    if (booted) return;
    booted = true;
    boot();
  }

  window.addEventListener("pywebviewready", bootOnce, { once: true });

  function maybePreviewStart() {
    setTimeout(() => {
      if (!booted && !window.pywebview) bootOnce();
    }, 300);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", maybePreviewStart);
  } else {
    maybePreviewStart();
  }

  setTimeout(bootOnce, 4000);
})();
