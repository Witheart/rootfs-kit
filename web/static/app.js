(() => {
  'use strict';

  const state = {
    user: null,
    isRoot: false,
    hostname: '',
    profiles: [],
    currentProfileDetail: null,
    wizardMode: 'board',
    jobs: [],
    selectedJobId: null,
    selectedJob: null,
    rawLogText: '',
    eventSource: null,
    configs: [],
    selectedConfigKey: null,
    editingProfileId: null,
    profileDetailSeq: 0,
    dashboardTimer: null,
    wizardStep: 1,
    boardPresets: { subnet_prefix: '', cred_presets: [] },
    boardIpMode: 'prefix', // 'prefix' | 'full'
    boardCredPresetId: '', // preset id | 'sshkey' | 'custom'
    knownJobStatuses: new Map(),
    jobsSeeded: false,
    notifiedEvents: new Set(),
    pipelineDocs: null,
    titleFlashTimer: null,
    origTitle: document.title,
    origFaviconHref: '',
    tourBootedForUser: '',
    credSetupBootedForUser: '',
    defaultReleaseOutDir: '',
    appVersion: 'v1.0.0-261215',
    changelogData: null,
    selectedChangelogVer: '',
    archivesItems: [],
    archiveKindFilter: 'all', // 'all' | 'release' | 'backup'
  };

  const $ = (id) => document.getElementById(id);

  function applyTheme(theme) {
    const t = theme === 'light' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', t);
    try { localStorage.setItem('rk_theme', t); } catch (_) {}
    const btn = $('btn-toggle-theme');
    if (btn) btn.textContent = t === 'light' ? '切换柔暗主题' : '切换浅色主题';
  }
  try {
    applyTheme(localStorage.getItem('rk_theme') || 'dark');
  } catch (_) {
    applyTheme('dark');
  }

  function escHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function escJsAttr(str) {
    const jsSafe = String(str == null ? '' : str)
      .replace(/\\/g, '\\\\')
      .replace(/'/g, "\\'")
      .replace(/\r/g, '\\r')
      .replace(/\n/g, '\\n');
    return escHtml(jsSafe);
  }

  async function withBusyButton(btnEl, busyText, fn) {
    if (!btnEl) return await fn();
    if (btnEl.dataset.rkBusy === '1') return;
    const origText = btnEl.textContent;
    const wasDisabled = btnEl.disabled;
    btnEl.dataset.rkBusy = '1';
    btnEl.disabled = true;
    if (busyText) btnEl.textContent = busyText;
    try {
      return await fn();
    } finally {
      delete btnEl.dataset.rkBusy;
      btnEl.textContent = origText;
      btnEl.disabled = wasDisabled;
    }
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
    if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
    return `${(n / 1024 ** 3).toFixed(2)} GB`;
  }

  function statusBadgeHtml(status) {
    const map = {
      running: ['badge-info', '运行中'],
      waiting_input: ['badge-warn', '等待交互确认'],
      succeeded: ['badge-success', '已完成'],
      failed: ['badge-danger', '失败'],
      cancelled: ['badge-neutral', '已中止'],
    };
    const [cls, txt] = map[status] || ['badge-neutral', status || '未知'];
    return `<span class="badge ${cls}">${escHtml(txt)}</span>`;
  }

  function showToast(msg, kind = 'ok') {
    const el = $('global-toast');
    el.textContent = msg;
    el.className = `toast ${kind}`;
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add('hidden'), 4000);
  }

  async function api(url, opts = {}) {
    const cfg = { credentials: 'same-origin', ...opts };
    if (cfg.body && typeof cfg.body === 'object') {
      cfg.headers = { 'Content-Type': 'application/json', ...(cfg.headers || {}) };
      cfg.body = JSON.stringify(cfg.body);
    }
    const resp = await fetch(url, cfg);
    let data = {};
    try { data = await resp.json(); } catch (_) {}
    if (resp.status === 401 && url !== '/api/auth/login') {
      showLogin();
      throw new Error(data.error || '登录已过期，请重新登录');
    }
    if (resp.status === 403 && data.code === 'PASSWORD_CHANGE_REQUIRED') {
      openChangePasswordModal(true);
      throw new Error(data.error || '首次登录必须先修改初始密码');
    }
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  // ANSI escape -> safe HTML spans
  function normalizeTerminalText(text) {
    // 1) Strip non-SGR escape sequences (CSI other than 'm', VT100 keypad ESC=/ESC>, OSC)
    let s = String(text || '')
      .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
      .replace(/\x1b\[[0-9;?]*[A-LN-Za-ln-z]/g, '')
      .replace(/\x1b[=>]/g, '')
      .replace(/\r\n/g, '\n');

    // 2) Simulate \r (carriage return overwrite) and \x08 (backspace) per line
    const rawLines = s.split('\n');
    const outLines = rawLines.map((line) => {
      if (!line.includes('\r') && !line.includes('\x08')) return line;
      const buf = [];
      let col = 0;
      for (let i = 0; i < line.length; i++) {
        const ch = line[i];
        if (ch === '\x1b' && line[i + 1] === '[') {
          const end = line.indexOf('m', i + 2);
          if (end !== -1) {
            const seq = line.slice(i, end + 1);
            // Attach SGR sequence at current cursor position without advancing visible column
            if (col < buf.length) buf[col] = seq + buf[col];
            else buf.push(seq);
            i = end;
            continue;
          }
        }
        if (ch === '\r') {
          buf.length = 0;
          col = 0;
        } else if (ch === '\x08') {
          if (col > 0) col--;
        } else {
          buf[col] = ch;
          col++;
        }
      }
      return buf.join('').replace(/\s+$/, '');
    });
    return outLines.join('\n');
  }

  function renderAnsi(text) {
    const clean = normalizeTerminalText(text);
    const regex = /\x1b\[([0-9;]*)m/g;
    let out = '';
    let last = 0;
    let openSpans = 0;
    let m;
    while ((m = regex.exec(clean)) !== null) {
      out += escHtml(clean.slice(last, m.index));
      last = regex.lastIndex;
      const codes = (m[1] || '0').split(';').map((x) => parseInt(x, 10));
      if (codes.includes(0) || m[1] === '') {
        while (openSpans > 0) { out += '</span>'; openSpans--; }
      } else {
        const classes = [];
        for (const c of codes) {
          if (c === 1) classes.push('ansi-bold');
          else if ((c >= 30 && c <= 37) || c === 90) classes.push(`ansi-${c}`);
        }
        if (classes.length) {
          out += `<span class="${classes.join(' ')}">`;
          openSpans++;
        }
      }
    }
    out += escHtml(clean.slice(last));
    while (openSpans > 0) { out += '</span>'; openSpans--; }
    return out;
  }

  // ---- Auth & Boot ----
  function showLogin(hostInfo = '') {
    $('app-shell').classList.add('hidden');
    $('login-view').classList.remove('hidden');
    if (hostInfo) $('login-host-info').textContent = hostInfo;
    stopDashboardPoll();
    closeJobStream();
  }

  function openChangePasswordModal(forced = false) {
    $('chpw-old').value = '';
    $('chpw-new').value = '';
    $('chpw-confirm').value = '';
    $('chpw-error').classList.add('hidden');
    if (forced) {
      $('chpw-badge').textContent = '首次登录安全要求';
      $('chpw-badge').className = 'badge badge-warn';
      $('chpw-title').textContent = '请先修改您的初始密码';
      $('chpw-desc').textContent = '为保障局域网构建机安全，首次登录或密码被管理员重置后，必须先修改为您的个人密码（至少 6 位，且不能与当前密码相同）后才能进入控制台。';
      $('chpw-cancel-btn').classList.add('hidden');
      $('chpw-logout-btn').classList.remove('hidden');
    } else {
      $('chpw-badge').textContent = '账号安全';
      $('chpw-badge').className = 'badge badge-info';
      $('chpw-title').textContent = '修改登录密码';
      $('chpw-desc').textContent = '请输入当前密码与新的登录密码（至少 6 位）。';
      $('chpw-cancel-btn').classList.remove('hidden');
      $('chpw-logout-btn').classList.add('hidden');
    }
    $('chpw-modal').classList.remove('hidden');
    setTimeout(() => $('chpw-old').focus(), 40);
  }

  function showApp() {
    $('login-view').classList.add('hidden');
    $('app-shell').classList.remove('hidden');
    $('sidebar-host').textContent = state.hostname || 'build-host';
    $('user-display').textContent = state.user.display_name || state.user.username;
    $('user-role').textContent = `${state.user.username} · ${state.user.role === 'admin' ? '管理员' : '操作员'}`;
    $('user-avatar').textContent = (state.user.display_name || state.user.username || 'U')[0].toUpperCase();
    $('non-root-banner').classList.toggle('hidden', state.isRoot);

    const isAdmin = state.user.role === 'admin';
    $('tab-btn-users').classList.toggle('hidden', !isAdmin);

    if (state.user.must_change_password) {
      openChangePasswordModal(true);
      return;
    }
    $('chpw-modal').classList.add('hidden');
    state.knownJobStatuses.clear();
    state.jobsSeeded = false;
    state.notifiedEvents.clear();
    applyUserPreferencesToWizard();
    updateNotifyPermBtn();
    loadDashboard();
    startDashboardPoll();
    runFirstUseFlows();
  }

  async function boot() {
    try {
      const st = await api('/api/auth/status');
      state.hostname = st.hostname || '';
      state.isRoot = Boolean(st.is_root);
      state.defaultReleaseOutDir = st.default_release_out_dir || '';
      if (st.app_version) updateVersionBadges(st.app_version);
      const infoText = `构建机: ${state.hostname} · 权限: ${state.isRoot ? 'root (完整构建可用)' : '非 root (仅预检/查看)'}`;
      if (st.authenticated && st.user) {
        state.user = st.user;
        showApp();
      } else {
        showLogin(infoText);
      }
    } catch (err) {
      showLogin(`无法连接后端服务: ${err.message}`);
    }
  }

  $('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('login-error');
    errEl.classList.add('hidden');
    try {
      const res = await api('/api/auth/login', {
        method: 'POST',
        body: {
          username: $('login-username').value.trim(),
          password: $('login-password').value,
        },
      });
      state.user = res.user;
      state.isRoot = Boolean(res.is_root);
      state.hostname = res.hostname || state.hostname;
      if (res.default_release_out_dir) state.defaultReleaseOutDir = res.default_release_out_dir;
      if (res.app_version) updateVersionBadges(res.app_version);
      $('login-password').value = '';
      showApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // User account popover menu (bottom-left sidebar)
  function closeUserMenu() {
    $('user-menu-popover').classList.add('hidden');
  }
  $('btn-user-menu-toggle').addEventListener('click', (e) => {
    e.stopPropagation();
    $('user-menu-popover').classList.toggle('hidden');
  });
  document.addEventListener('click', (e) => {
    const pop = $('user-menu-popover');
    const btn = $('btn-user-menu-toggle');
    if (pop && !pop.classList.contains('hidden') && !pop.contains(e.target) && !btn.contains(e.target)) {
      closeUserMenu();
    }
  });

  $('btn-logout').addEventListener('click', async () => {
    closeUserMenu();
    try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
    state.user = null;
    $('chpw-modal').classList.add('hidden');
    showLogin(`构建机: ${state.hostname}`);
  });

  $('btn-toggle-theme').addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme') || 'dark';
    applyTheme(cur === 'light' ? 'dark' : 'light');
    closeUserMenu();
  });

  $('btn-open-chpw').addEventListener('click', () => { closeUserMenu(); openChangePasswordModal(false); });
  $('chpw-cancel-btn').addEventListener('click', () => $('chpw-modal').classList.add('hidden'));
  $('chpw-logout-btn').addEventListener('click', () => $('btn-logout').click());

  $('chpw-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('chpw-error');
    errEl.classList.add('hidden');
    const oldPw = $('chpw-old').value;
    const newPw = $('chpw-new').value;
    const confirmPw = $('chpw-confirm').value;
    if (newPw.length < 6) {
      errEl.textContent = '新密码长度至少为 6 位';
      errEl.classList.remove('hidden');
      return;
    }
    if (newPw !== confirmPw) {
      errEl.textContent = '两次输入的新密码不一致';
      errEl.classList.remove('hidden');
      return;
    }
    try {
      const wasForced = Boolean(state.user && state.user.must_change_password);
      const res = await api('/api/auth/change-password', {
        method: 'POST',
        body: { old_password: oldPw, new_password: newPw, confirm_password: confirmPw },
      });
      state.user = res.user;
      $('chpw-modal').classList.add('hidden');
      showToast('密码修改成功');
      if (wasForced) {
        applyUserPreferencesToWizard();
        updateNotifyPermBtn();
        loadDashboard();
        startDashboardPoll();
        runFirstUseFlows();
      }
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- Navigation ----
  async function switchView(name, opts = {}) {
    document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.view === name));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${name}`));
    if (name === 'dashboard') await loadDashboard();
    if (name === 'wizard') await initWizard(opts.profileId || '');
    if (name === 'jobs') await loadJobs(opts.jobId || '');
    if (name === 'archives') await loadArchives();
    if (name === 'pipeline') await loadPipelineDocs();
    if (name === 'configs') await loadConfigsAndAdmin();
  }

  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });
  $('btn-goto-wizard').addEventListener('click', () => switchView('wizard'));
  $('btn-view-all-jobs').addEventListener('click', () => switchView('jobs'));
  $('btn-refresh-dashboard').addEventListener('click', () => loadDashboard());

  // ---- Dashboard ----
  function startDashboardPoll() {
    stopDashboardPoll();
    state.dashboardTimer = setInterval(() => {
      if ($('view-dashboard').classList.contains('active')) {
        loadDashboard(true);
      } else {
        pollBadgesOnly();
      }
    }, 5000);
  }
  function stopDashboardPoll() {
    if (state.dashboardTimer) {
      clearInterval(state.dashboardTimer);
      state.dashboardTimer = null;
    }
  }

  async function pollBadgesOnly() {
    try {
      const data = await api('/api/jobs?limit=20');
      updateNavBadges(data.jobs || []);
    } catch (_) {}
  }

  function updateNavBadges(jobs) {
    reconcileJobNotifications(jobs || []);
    const active = jobs.filter((j) => j.status === 'running' || j.status === 'waiting_input');
    const waiting = jobs.filter((j) => j.status === 'waiting_input');
    const b1 = $('nav-active-badge');
    b1.textContent = String(active.length);
    b1.classList.toggle('hidden', active.length === 0);
    const b2 = $('nav-prompt-badge');
    b2.classList.toggle('hidden', waiting.length === 0);
  }

  async function loadDashboard(silent = false) {
    try {
      const d = await api('/api/dashboard');
      state.profiles = d.profiles || [];
      updateNavBadges(d.recent_jobs || []);

      // Locks
      const locks = d.locks || [];
      $('dash-lock-count').textContent = String(locks.length);
      $('dash-lock-count').className = `badge ${locks.length ? 'badge-warn' : 'badge-neutral'}`;
      $('dash-locks').innerHTML = locks.length
        ? locks.map((lk) => `
          <div class="lock-item">
            <div><span class="badge badge-warn">${escHtml(lk.kind.toUpperCase())}</span> <strong>${escHtml(lk.profile || '-')}</strong></div>
            <div class="mono small mt-4">${escHtml(lk.target || '-')}</div>
            <div class="small muted mt-4">PID=${escHtml(lk.pid)} · 用户=${escHtml(lk.user)} · 阶段=${escHtml(lk.stage)}</div>
          </div>`).join('')
        : '<div class="muted small">当前所有 SDK、开发板与数据仓均空闲，可安全并发执行。</div>';

      // Running jobs
      const activeJobs = d.active_jobs || [];
      $('dash-running-count').textContent = String(activeJobs.length);
      $('dash-running-jobs').innerHTML = activeJobs.length
        ? activeJobs.map((j) => `
          <div class="job-row" onclick="window._openJob('${escJsAttr(j.id)}')">
            <div class="job-row-top">
              <strong>${escHtml(j.profile_name)}</strong>
              ${statusBadgeHtml(j.status)}
            </div>
            <div class="small muted mt-4">阶段: ${escHtml(j.stage_label)} · 操作人: ${escHtml(j.operator_display)}</div>
          </div>`).join('')
        : '<div class="muted small">当前没有正在运行的 Web 构建任务。</div>';

      // Disks
      const fmtGb = (gb) => {
        const v = Number(gb || 0);
        return v >= 1024 ? `${(v / 1024).toFixed(2)} TB` : `${v.toFixed(1)} GB`;
      };
      const disks = d.disks || [];
      $('dash-disks').innerHTML = disks.map((dk) => {
        const cls = dk.used_pct >= 90 ? 'danger' : (dk.warn ? 'warn' : '');
        const mp = dk.mountpoint || dk.path || '/';
        const tags = (dk.labels || []).filter((lb) => lb !== mp).join(' · ');
        return `
          <div class="disk-item">
            <div class="disk-row">
              <div class="disk-head-left">
                <span class="disk-mount" title="${escHtml(mp)}">${escHtml(mp)}</span>
                <span class="disk-pct ${cls}">${Math.round(dk.used_pct)}%</span>
              </div>
              <span class="disk-cap">余 <strong>${fmtGb(dk.free_gb)}</strong> <span class="muted">/ ${fmtGb(dk.total_gb)}</span></span>
            </div>
            <div class="bar-track"><div class="bar-fill ${cls}" style="width:${Math.min(100, dk.used_pct)}%"></div></div>
            ${tags ? `<div class="disk-sub" title="${escHtml(tags)}">${escHtml(tags)}</div>` : ''}
          </div>`;
      }).join('');

      // Profiles
      $('dash-profiles').innerHTML = state.profiles.length
        ? state.profiles.map((p) => {
          const busy = p.sdk_locked || p.repo_locked;
          const isPriv = p.visibility === 'private';
          const sharedOthers = (p.repo_shared_others || []).length;
          return `
            <div class="profile-tile" onclick="window._selectProfileForWizard('${escJsAttr(p.id)}')">
              <div class="profile-tile-head">
                <div class="profile-tile-title">${escHtml(p.PROFILE_NAME)}</div>
                <div class="inline-action" style="gap:4px">
                  <span class="badge ${isPriv ? 'badge-private' : 'badge-neutral'}">${isPriv ? '私有' : '公开'}</span>
                  <span class="badge ${busy ? 'badge-warn' : 'badge-success'}">${busy ? '占用中' : '空闲'}</span>
                </div>
              </div>
              <div class="small muted mt-4">${escHtml(p.PROFILE_DESC || p.file_name)}</div>
              <div class="mono small muted mt-8">
                芯片: ${escHtml(p.CHIP_FAMILY || '-')} · 数据仓: ${p.ROOTFS_REPO ? '已关联' : '未配置'}
                ${p.owner ? ` · 归属: ${escHtml(p.owner)}` : ''}
              </div>
              ${sharedOthers ? `<div class="mt-4"><span class="badge badge-warn">⚠ 根文件仓库同时被 ${sharedOthers} 个其他账号/配置引用</span></div>` : ''}
              ${p.can_edit ? `
                <div class="profile-tile-actions">
                  <button type="button" class="btn btn-secondary btn-xs" onclick="event.stopPropagation();window._editProfileGui('${escJsAttr(p.id)}')">编辑</button>
                  <button type="button" class="btn btn-danger btn-xs" onclick="event.stopPropagation();window._deleteProfile('${escJsAttr(p.id)}','${escJsAttr(p.PROFILE_NAME)}')">删除</button>
                </div>` : ''}
            </div>`;
        }).join('')
        : '<div class="card-body muted">当前没有可见的 SDK Profile，点击右上角“+ 新建 Profile”即可创建。</div>';

      // Recent Jobs
      const rj = d.recent_jobs || [];
      $('dash-recent-jobs').innerHTML = rj.length
        ? `<table>
            <thead><tr><th>任务ID</th><th>Profile</th><th>模式</th><th>操作人</th><th>状态</th><th>版本说明</th><th>时间</th></tr></thead>
            <tbody>
              ${rj.map((j) => `
                <tr style="cursor:pointer" onclick="window._openJob('${escJsAttr(j.id)}')">
                  <td class="mono small">${escHtml(j.id)}</td>
                  <td><strong>${escHtml(j.profile_name)}</strong></td>
                  <td class="small">${escHtml(formatJobMode(j.mode))}${j.dry_run ? ' (预检)' : ''}</td>
                  <td class="small">${escHtml(j.operator_display)}</td>
                  <td>${statusBadgeHtml(j.status)}</td>
                  <td class="small">${escHtml(j.commit_msg)}</td>
                  <td class="mono small muted">${escHtml((j.created_at || '').slice(0, 19).replace('T', ' '))}</td>
                </tr>`).join('')}
            </tbody>
          </table>`
        : '<div class="card-body muted small">暂无任务记录。</div>';
    } catch (err) {
      if (!silent) showToast(err.message, 'err');
    }
  }

  window._selectProfileForWizard = (profileId) => {
    switchView('wizard', { profileId });
  };

  window._openJob = (jobId) => {
    switchView('jobs', { jobId });
  };

  // ---- Account-Bound Preferences & New Profile ----
  function updateWizGitCredHint() {
    const hint = $('wiz-git-cred-hint');
    if (!state.user) return;
    const savedUser = (state.user.preferences && state.user.preferences.git_push_user) || '';
    const hasPass = Boolean(state.user.has_git_http_password);
    if (hint) {
      if (hasPass) {
        hint.innerHTML = `✓ 已在个人设置中保存 Git / Gitea 凭据${savedUser ? ` (<code>${escHtml(savedUser)}</code>)` : ''}，下方留空将自动免填使用（SSH 仓库后台自动临时改道 HTTP，不修改磁盘配置）。<button type="button" class="btn btn-ghost btn-xs" style="margin-left:6px" onclick="window._openPrefsFromHint()">管理凭据</button>`;
        $('wiz-git-push-pass').placeholder = '留空自动使用个人已保存 Token / 密码';
      } else {
        hint.innerHTML = `未保存个人 Git / Gitea 访问令牌；可留空或临时填写，推荐 <button type="button" class="btn btn-ghost btn-xs" onclick="window._openPrefsFromHint()">在个人设置中保存 Gitea Access Token</button>（仅需勾选 repository 权限）。`;
        $('wiz-git-push-pass').placeholder = '推荐填写 Gitea Access Token（仅本次有效或去个人设置保存）';
      }
    }
    if ($('wiz-lfs-pass')) {
      $('wiz-lfs-pass').placeholder = hasPass ? '留空自动使用个人已保存 Token / 密码' : '留空优先本地缓存（如需远端拉取可填 Gitea Token）';
    }
  }
  window._openPrefsFromHint = () => openPrefsModal();

  function applyUserPreferencesToWizard() {
    if (!state.user) return;
    const prefs = state.user.preferences || {};
    $('wiz-git-name').value = state.user.git_name || '';
    $('wiz-git-email').value = state.user.git_email || '';
    if (prefs.default_board) prefillBoardHostValue(prefs.default_board);
    if (prefs.git_push_user) $('wiz-git-push-user').value = prefs.git_push_user;
    if (typeof prefs.build_uboot === 'boolean') $('wiz-build-uboot').checked = prefs.build_uboot;
    if (typeof prefs.build_kernel === 'boolean') {
      $('wiz-build-kernel').checked = prefs.build_kernel;
      $('wiz-build-kernel-multidtb').checked = false;
    }
    if (typeof prefs.sync_ko === 'boolean') $('wiz-sync-ko').checked = prefs.sync_ko;
    if (typeof prefs.build_firmware === 'boolean') $('wiz-build-firmware').checked = prefs.build_firmware;
    if (typeof prefs.build_updateimg === 'boolean') $('wiz-build-updateimg').checked = prefs.build_updateimg;
    if (typeof prefs.backup_existing === 'boolean') $('wiz-backup-existing').checked = prefs.backup_existing;
    if (typeof prefs.archive_update === 'boolean') $('wiz-archive-update').checked = prefs.archive_update;
    if (typeof prefs.archive_rootfs === 'boolean') $('wiz-archive-rootfs').checked = prefs.archive_rootfs;
    if (prefs.nm_policy) $('wiz-nm-policy').value = prefs.nm_policy;
    if (prefs.trash_policy) $('wiz-trash-policy').value = prefs.trash_policy;
    updateWizGitCredHint();
  }

  function formatRepoRefWarning(refs) {
    const others = (refs || []).filter((r) => !r.same_owner);
    const sameMine = (refs || []).filter((r) => r.same_owner);
    if (!others.length && !sameMine.length) return '';
    const parts = [];
    if (others.length) {
      const desc = others.map((r) => `${r.owner} (${r.profile_name})`).join('、');
      parts.push(`<strong>⚠ 根文件系统仓库已被他人引用：</strong>${escHtml(desc)}。多人共用同一仓库目录切分支会相互干扰，且构建时仓库并发锁会互斥阻塞；建议各自克隆独立目录或使用 <code>git worktree</code>。`);
    }
    if (sameMine.length) {
      const desc = sameMine.map((r) => r.profile_name).join('、');
      parts.push(`<div class="small mt-4">提示：你自己的其他 Profile (${escHtml(desc)}) 也引用了该仓库。</div>`);
    }
    return parts.join('');
  }

  async function openPrefsModal() {
    if (!state.user) return;
    if (!state.profiles.length) {
      try {
        const d = await api('/api/profiles');
        state.profiles = d.profiles || [];
      } catch (_) {}
    }
    const prefs = state.user.preferences || {};
    $('pf-display').value = state.user.display_name || '';
    $('pf-git-name').value = state.user.git_name || '';
    $('pf-git-email').value = state.user.git_email || '';
    $('pf-default-board').value = prefs.default_board || '';
    $('pf-git-push-user').value = prefs.git_push_user || '';
    $('pf-build-uboot').checked = prefs.build_uboot !== false;
    $('pf-build-kernel').checked = prefs.build_kernel !== false;
    $('pf-sync-ko').checked = prefs.sync_ko !== false;
    $('pf-build-firmware').checked = prefs.build_firmware !== false;
    $('pf-build-updateimg').checked = prefs.build_updateimg !== false;
    $('pf-backup-existing').checked = Boolean(prefs.backup_existing);
    $('pf-archive-update').checked = prefs.archive_update !== false;
    $('pf-archive-rootfs').checked = Boolean(prefs.archive_rootfs);
    $('pf-nm-policy').value = prefs.nm_policy || 'ask';
    $('pf-trash-policy').value = prefs.trash_policy || 'ask';
    $('pf-notify-desktop').checked = prefs.notify_desktop !== false;
    $('pf-notify-sound').checked = prefs.notify_sound !== false;
    $('pf-hide-tour').checked = Boolean(prefs.hide_onboarding_tour);

    const hasPass = Boolean(state.user.has_git_http_password);
    const badgeEl = $('pf-git-pass-badge');
    badgeEl.textContent = hasPass ? '已加密保存凭据' : '未保存凭据';
    badgeEl.className = `badge ${hasPass ? 'badge-success' : 'badge-neutral'}`;
    $('pf-git-http-pass').value = '';
    $('pf-git-http-pass').placeholder = hasPass
      ? '已保存（留空保持不变，输入则覆盖）'
      : '推荐填写仅含 repository 权限的 Gitea Personal Access Token';
    $('pf-clear-git-pass').checked = false;
    $('pf-clear-git-pass-wrap').classList.toggle('hidden', !hasPass);

    const hasSmbPass = Boolean(state.user.has_smb_password);
    $('pf-smb-server').value = prefs.smb_server || '';
    $('pf-smb-user').value = prefs.smb_user || '';
    const smbBadge = $('pf-smb-pass-badge');
    smbBadge.textContent = hasSmbPass ? '已加密保存密码' : '未保存密码';
    smbBadge.className = `badge ${hasSmbPass ? 'badge-success' : 'badge-neutral'}`;
    $('pf-smb-pass').value = '';
    $('pf-smb-pass').placeholder = hasSmbPass ? '已保存（留空保持不变，输入则覆盖）' : '输入个人 SMB 密码以保存';
    $('pf-clear-smb-pass').checked = false;
    $('pf-clear-smb-pass-wrap').classList.toggle('hidden', !hasSmbPass);

    const sel = $('pf-default-profile');
    sel.innerHTML = '<option value="">(不指定，按列表首项)</option>' + state.profiles.map((p) => {
      const ownerTag = p.owner ? ` (${p.owner})` : '';
      return `<option value="${escHtml(p.id)}">${p.visibility === 'private' ? '[私有] ' : ''}${escHtml(p.PROFILE_NAME)}${escHtml(ownerTag)}</option>`;
    }).join('');
    sel.value = prefs.default_profile || '';
    $('pf-error').classList.add('hidden');
    $('prefs-modal').classList.remove('hidden');
  }

  $('btn-open-prefs').addEventListener('click', () => { closeUserMenu(); openPrefsModal(); });
  $('pf-close').addEventListener('click', () => $('prefs-modal').classList.add('hidden'));
  $('pf-cancel-btn').addEventListener('click', () => $('prefs-modal').classList.add('hidden'));

  $('pf-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('pf-error');
    errEl.classList.add('hidden');
    try {
      const reqBody = {
        display_name: $('pf-display').value.trim(),
        git_name: $('pf-git-name').value.trim(),
        git_email: $('pf-git-email').value.trim(),
        clear_git_http_password: $('pf-clear-git-pass').checked,
        clear_smb_password: $('pf-clear-smb-pass').checked,
        preferences: {
          default_profile: $('pf-default-profile').value,
          default_board: $('pf-default-board').value.trim(),
          git_push_user: $('pf-git-push-user').value.trim(),
          smb_server: $('pf-smb-server').value.trim(),
          smb_user: $('pf-smb-user').value.trim(),
          build_uboot: $('pf-build-uboot').checked,
          build_kernel: $('pf-build-kernel').checked,
          sync_ko: $('pf-sync-ko').checked,
          build_firmware: $('pf-build-firmware').checked,
          build_updateimg: $('pf-build-updateimg').checked,
          backup_existing: $('pf-backup-existing').checked,
          archive_update: $('pf-archive-update').checked,
          archive_rootfs: $('pf-archive-rootfs').checked,
          nm_policy: $('pf-nm-policy').value,
          trash_policy: $('pf-trash-policy').value,
          notify_desktop: $('pf-notify-desktop').checked,
          notify_sound: $('pf-notify-sound').checked,
          hide_onboarding_tour: $('pf-hide-tour').checked,
        },
      };
      const newGitPass = $('pf-git-http-pass').value;
      if (newGitPass) reqBody.git_http_password = newGitPass;
      const newSmbPass = $('pf-smb-pass').value;
      if (newSmbPass) reqBody.smb_password = newSmbPass;
      const res = await api('/api/auth/preferences', {
        method: 'PUT',
        body: reqBody,
      });
      state.user = res.user;
      $('pf-git-http-pass').value = '';
      $('pf-smb-pass').value = '';
      $('user-display').textContent = state.user.display_name || state.user.username;
      applyUserPreferencesToWizard();
      bmUpdateCredVisibility();
      $('prefs-modal').classList.add('hidden');
      showToast('个人偏好与 Git 凭据已保存');
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  function openNewProfileModal() {
    state.editingProfileId = null;
    $('np-form').reset();
    $('np-badge').textContent = '新建 SDK Profile';
    $('np-badge').className = 'badge badge-info';
    $('np-title').textContent = '新建 SDK Profile 配置';
    $('np-file-hint').classList.add('hidden');
    $('np-name-label').innerHTML = 'Profile 名称 *（不同账号可使用相同名称，互不冲突）';
    $('np-submit-btn').textContent = '创建并进入向导';
    $('np-delete-btn').classList.add('hidden');

    const isAdmin = Boolean(state.user && state.user.role === 'admin');
    $('np-sdk-user').readOnly = !isAdmin;
    $('np-cmd-pre').readOnly = !isAdmin;
    $('np-cmd-post').readOnly = !isAdmin;

    $('np-chip').value = 'rk3588';
    $('np-visibility').value = 'public';
    $('np-cmd-uboot').value = './build.sh uboot';
    $('np-cmd-kernel').value = './build.sh kernel';
    $('np-cmd-kernel-multidtb').value = './build.sh kernel_multidtb';
    $('np-cmd-firmware').value = './build.sh firmware';
    $('np-cmd-updateimg').value = './build.sh updateimg';
    $('np-work-base').value = '/tmp/rootfs_kit_work';
    $('np-release-dir').value = state.defaultReleaseOutDir || '';
    $('np-lfs-mb').value = '2';
    $('np-ko-strict').checked = false;
    $('np-ko-details').open = false;
    $('np-cmd-details').open = false;
    $('np-repo-ref-warn').classList.add('hidden');
    $('np-error').classList.add('hidden');
    $('new-profile-modal').classList.remove('hidden');
    setTimeout(() => $('np-name').focus(), 40);
  }

  async function openEditProfileModal(profileId) {
    try {
      const detail = await api(`/api/profiles/${encodeURIComponent(profileId)}/detail`);
      const p = detail.profile;
      if (!p.can_edit) {
        showToast('无权编辑该 Profile（仅创建者或管理员可编辑）', 'err');
        return;
      }
      state.editingProfileId = profileId;
      $('np-form').reset();
      $('np-badge').textContent = p.visibility === 'private' ? '编辑私有 Profile' : '编辑公开 Profile';
      $('np-badge').className = `badge ${p.visibility === 'private' ? 'badge-private' : 'badge-info'}`;
      $('np-title').textContent = `编辑 Profile：${p.PROFILE_NAME}`;
      $('np-file-hint').textContent = `配置文件: profiles/${p.file_name}（保存前自动 bash -n 校验并备份旧文件）`;
      $('np-file-hint').classList.remove('hidden');
      $('np-name-label').textContent = 'Profile 显示名称 * (PROFILE_NAME)';
      $('np-submit-btn').textContent = '保存修改';
      $('np-delete-btn').classList.remove('hidden');

      const isAdmin = Boolean(state.user && state.user.role === 'admin');
      $('np-sdk-user').readOnly = !isAdmin;
      $('np-cmd-pre').readOnly = !isAdmin;
      $('np-cmd-post').readOnly = !isAdmin;

      $('np-name').value = p.PROFILE_NAME || '';
      $('np-chip').value = p.CHIP_FAMILY || '';
      $('np-desc').value = p.PROFILE_DESC || '';
      $('np-visibility').value = p.visibility || 'public';
      $('np-sdk-dir').value = p.SDK_DIR || '';
      $('np-sdk-user').value = p.SDK_USER || '';
      $('np-rootfs-repo').value = p.ROOTFS_REPO || '';
      $('np-rootfs-out').value = p.SDK_ROOTFS_OUT || '';
      $('np-release-dir').value = p.RELEASE_OUT_DIR || '';
      $('np-ko-branch-map').value = (p.KO_SYNC_BRANCH_MAP || []).join('\n');
      $('np-ko-map').value = (p.KO_SYNC_MAP || []).join('\n');
      $('np-ko-strict').checked = String(p.KO_SYNC_STRICT || '0') === '1';

      $('np-cmd-uboot').value = p.SDK_BUILD_UBOOT_CMD || '';
      $('np-cmd-kernel').value = p.SDK_BUILD_KERNEL_CMD || '';
      $('np-cmd-kernel-multidtb').value = p.SDK_BUILD_KERNEL_MULTIDTB_CMD || './build.sh kernel_multidtb';
      $('np-cmd-firmware').value = p.SDK_BUILD_FIRMWARE_CMD || '';
      $('np-cmd-updateimg').value = p.SDK_BUILD_UPDATEIMG_CMD || '';
      $('np-cmd-pre').value = p.SDK_PRE_BUILD_CMD || '';
      $('np-cmd-post').value = p.SDK_POST_UPDATEIMG_CMD || '';
      $('np-kgit-dir').value = p.SDK_KERNEL_GIT_DIR || '';
      $('np-update-img').value = p.SDK_UPDATE_IMG_PATH || '';
      $('np-exp-kbranch').value = p.SDK_EXPECTED_KERNEL_BRANCH || '';
      $('np-exp-rbranch').value = p.ROOTFS_EXPECTED_BRANCH || '';
      $('np-work-base').value = p.WORK_BASE || '/tmp/rootfs_kit_work';
      $('np-lfs-mb').value = p.LFS_AUTO_THRESHOLD_MB || '2';

      $('np-ko-details').open = Boolean((p.KO_SYNC_BRANCH_MAP || []).length || (p.KO_SYNC_MAP || []).length);
      $('np-cmd-details').open = false;
      $('np-error').classList.add('hidden');
      const refHtml = formatRepoRefWarning(detail.repo_references || []);
      if (refHtml) {
        $('np-repo-ref-warn').innerHTML = refHtml;
        $('np-repo-ref-warn').classList.remove('hidden');
      } else {
        $('np-repo-ref-warn').classList.add('hidden');
      }
      $('new-profile-modal').classList.remove('hidden');
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  async function deleteProfileWithConfirm(profileId, displayName) {
    if (!confirm(`确定要删除 Profile "${displayName || profileId}" (${profileId}) 吗？\n删除后原配置文件会自动备份为 .bak.deleted_* 以便必要时手工恢复。`)) {
      return false;
    }
    try {
      await api(`/api/profiles/${encodeURIComponent(profileId)}`, { method: 'DELETE' });
      showToast(`已删除 Profile: ${displayName || profileId}`);
      $('new-profile-modal').classList.add('hidden');
      state.editingProfileId = null;
      if (state.selectedConfigKey === `profile:${profileId}`) {
        state.selectedConfigKey = null;
      }
      state.profiles = [];
      if ($('view-dashboard').classList.contains('active')) await loadDashboard(true);
      if ($('view-wizard').classList.contains('active')) await initWizard();
      if ($('view-configs').classList.contains('active')) await loadConfigsAndAdmin();
      return true;
    } catch (err) {
      showToast(err.message, 'err');
      return false;
    }
  }

  window._editProfileGui = (profileId) => openEditProfileModal(profileId);
  window._deleteProfile = (profileId, name) => deleteProfileWithConfirm(profileId, name);

  $('btn-dash-new-profile').addEventListener('click', openNewProfileModal);
  $('btn-wiz-new-profile').addEventListener('click', openNewProfileModal);
  $('btn-new-profile-cfg').addEventListener('click', openNewProfileModal);
  $('np-close').addEventListener('click', () => $('new-profile-modal').classList.add('hidden'));
  $('np-cancel-btn').addEventListener('click', () => $('new-profile-modal').classList.add('hidden'));
  $('np-delete-btn').addEventListener('click', () => {
    if (state.editingProfileId) {
      deleteProfileWithConfirm(state.editingProfileId, $('np-name').value.trim() || state.editingProfileId);
    }
  });
  $('btn-wiz-edit-profile').addEventListener('click', () => {
    if ($('wiz-profile').value) openEditProfileModal($('wiz-profile').value);
  });
  $('btn-wiz-del-profile').addEventListener('click', () => {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    const p = state.profiles.find((x) => x.id === pid);
    deleteProfileWithConfirm(pid, p ? p.PROFILE_NAME : pid);
  });
  $('btn-gui-edit-cfg').addEventListener('click', () => {
    if (state.selectedConfigKey && state.selectedConfigKey.startsWith('profile:')) {
      openEditProfileModal(state.selectedConfigKey.slice('profile:'.length));
    }
  });

  async function checkNewProfileRepoRef() {
    const repo = $('np-rootfs-repo').value.trim();
    const warnEl = $('np-repo-ref-warn');
    if (!repo) {
      warnEl.classList.add('hidden');
      return;
    }
    try {
      let url = `/api/repo-references?path=${encodeURIComponent(repo)}`;
      if (state.editingProfileId) {
        url += `&exclude=${encodeURIComponent(state.editingProfileId)}`;
      }
      const res = await api(url);
      const html = formatRepoRefWarning(res.references || []);
      if (html) {
        warnEl.innerHTML = html;
        warnEl.classList.remove('hidden');
      } else {
        warnEl.classList.add('hidden');
      }
    } catch (_) {
      warnEl.classList.add('hidden');
    }
  }
  $('np-rootfs-repo').addEventListener('blur', checkNewProfileRepoRef);
  $('np-rootfs-repo').addEventListener('change', checkNewProfileRepoRef);

  $('np-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('np-error');
    errEl.classList.add('hidden');
    const body = {
      name: $('np-name').value.trim(),
      desc: $('np-desc').value.trim(),
      chip_family: $('np-chip').value.trim(),
      visibility: $('np-visibility').value,
      sdk_dir: $('np-sdk-dir').value.trim(),
      sdk_user: $('np-sdk-user').value.trim(),
      rootfs_repo: $('np-rootfs-repo').value.trim(),
      sdk_rootfs_out: $('np-rootfs-out').value.trim(),
      sdk_kernel_git_dir: $('np-kgit-dir').value.trim(),
      sdk_update_img_path: $('np-update-img').value.trim(),
      release_out_dir: $('np-release-dir').value.trim(),
      expected_kernel_branch: $('np-exp-kbranch').value.trim(),
      expected_repo_branch: $('np-exp-rbranch').value.trim(),
      cmd_pre_build: $('np-cmd-pre').value.trim(),
      cmd_uboot: $('np-cmd-uboot').value.trim(),
      cmd_kernel: $('np-cmd-kernel').value.trim(),
      cmd_kernel_multidtb: $('np-cmd-kernel-multidtb').value.trim(),
      cmd_firmware: $('np-cmd-firmware').value.trim(),
      cmd_updateimg: $('np-cmd-updateimg').value.trim(),
      cmd_post_updateimg: $('np-cmd-post').value.trim(),
      ko_sync_branch_map: $('np-ko-branch-map').value,
      ko_sync_map: $('np-ko-map').value,
      ko_sync_strict: $('np-ko-strict').checked,
      work_base: $('np-work-base').value.trim(),
      lfs_auto_threshold_mb: $('np-lfs-mb').value.trim(),
    };

    try {
      const isEdit = Boolean(state.editingProfileId);
      const url = isEdit ? `/api/profiles/${encodeURIComponent(state.editingProfileId)}` : '/api/profiles';
      const method = isEdit ? 'PUT' : 'POST';
      const res = await api(url, { method, body });
      $('new-profile-modal').classList.add('hidden');
      const others = (res.repo_references || []).filter((r) => !r.same_owner);
      const actionWord = isEdit ? '已保存修改' : '已创建 Profile';
      if (others.length) {
        showToast(`${actionWord}: ${res.profile.PROFILE_NAME}（注意：其根文件仓库已被他人引用）`, 'ok');
      } else {
        showToast(`${actionWord}: ${res.profile.PROFILE_NAME}`);
      }
      state.editingProfileId = null;
      state.profiles = [];
      if ($('view-dashboard').classList.contains('active')) {
        await loadDashboard(true);
      }
      if ($('view-configs').classList.contains('active')) {
        await loadConfigsAndAdmin();
        if (state.selectedConfigKey === `profile:${res.profile.id}`) {
          await openConfigFile(state.selectedConfigKey);
        }
      }
      if (!isEdit || $('view-wizard').classList.contains('active')) {
        if (!isEdit) switchView('wizard');
        await initWizard();
        if ($('wiz-profile')) {
          $('wiz-profile').value = res.profile.id;
          await loadWizardProfileDetail(res.profile.id);
        }
      }
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- Wizard ----
  function resetWizardSafetyCheckboxes() {
    $('wiz-force-no-ko').checked = false;
    $('wiz-no-extract').checked = false;
    $('wiz-no-commit').checked = false;
    $('wiz-board-pass').value = '';
    $('wiz-git-push-pass').value = '';
    $('wiz-board-test-result').textContent = '';
    $('wiz-error').classList.add('hidden');
  }

  // ---- 4-Step Wizard Navigation & Review Summary ----
  function updateWizardStepSubtitles() {
    const det = state.currentProfileDetail;
    const p = det && det.profile;
    const kg = det && det.kernel_git;
    const rg = det && det.repo_git;
    if (p) {
      $('wiz-step-sub-1').textContent = `${p.PROFILE_NAME}${rg && rg.is_git ? ` · ${rg.branch}` : ''}`;
    } else {
      $('wiz-step-sub-1').textContent = 'Profile / 分支 / 底座';
    }
    if (state.wizardMode === 'board') {
      const conn = resolveBoardTarget();
      $('wiz-step-sub-2').textContent = conn.host ? `直拉 ${conn.host}` : '开发板直拉 (未填 IP)';
    } else if (state.wizardMode === 'board-img') {
      const img = $('wiz-board-img').value.trim();
      $('wiz-step-sub-2').textContent = img ? `本地: ${img.split('/').pop()}` : '本地镜像导入';
    } else {
      const ref = $('wiz-git-ref').value;
      $('wiz-step-sub-2').textContent = ref ? `Git 回溯 ${ref.slice(0, 7)}` : 'Git 还原 HEAD';
    }
    const msg = $('wiz-commit-msg').value.trim();
    $('wiz-step-sub-3').textContent = msg ? msg.split('\n')[0].slice(0, 18) : '编译 / .ko / 版本说明';
  }

  function setWizardStep(step) {
    const s = Math.max(1, Math.min(4, Number(step) || 1));
    state.wizardStep = s;
    document.querySelectorAll('#wiz-stepper .wiz-step-btn').forEach((btn) => {
      const n = Number(btn.dataset.step);
      btn.classList.toggle('active', n === s);
      btn.classList.toggle('done', n < s);
    });
    document.querySelectorAll('.wiz-step-pane').forEach((pane) => {
      pane.classList.toggle('active', Number(pane.dataset.step) === s);
    });
    updateWizardStepSubtitles();
    if (s === 4) {
      renderWizardReview();
    }
  }

  document.querySelectorAll('#wiz-stepper .wiz-step-btn').forEach((btn) => {
    btn.addEventListener('click', () => setWizardStep(Number(btn.dataset.step)));
  });
  document.querySelectorAll('.wiz-next-btn, .wiz-prev-btn').forEach((btn) => {
    btn.addEventListener('click', () => setWizardStep(Number(btn.dataset.goto)));
  });

  // ---- Board IP Prefix / Full Mode & Global Credential Presets ----
  function getSelectedCredPreset() {
    const list = (state.boardPresets && state.boardPresets.cred_presets) || [];
    return list.find((it) => it.id === state.boardCredPresetId) || null;
  }

  function setBoardIpMode(mode) {
    const hasPrefix = Boolean(state.boardPresets && state.boardPresets.subnet_prefix);
    state.boardIpMode = (mode === 'prefix' && hasPrefix) ? 'prefix' : 'full';
    document.querySelectorAll('#wiz-ip-mode-toggle .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.ipmode === state.boardIpMode);
    });
    $('wiz-ip-prefix-wrap').classList.toggle('hidden', state.boardIpMode !== 'prefix');
    $('wiz-ip-full-wrap').classList.toggle('hidden', state.boardIpMode !== 'full');
    updateBoardPreview();
  }

  function selectBoardCredPreset(presetId) {
    state.boardCredPresetId = presetId;
    document.querySelectorAll('#wiz-cred-presets .cred-preset-pill').forEach((b) => {
      b.classList.toggle('active', b.dataset.credid === presetId);
    });
    $('wiz-custom-cred-wrap').classList.toggle('hidden', presetId !== 'custom');
    updateBoardPreview();
  }

  function renderBoardPresetsUi() {
    const bp = state.boardPresets || { subnet_prefix: '', cred_presets: [] };
    const prefix = bp.subnet_prefix || '';
    const toggleWrap = $('wiz-ip-mode-toggle');
    if (prefix) {
      $('wiz-ip-prefix-label').textContent = prefix;
      toggleWrap.classList.remove('hidden');
    } else {
      toggleWrap.classList.add('hidden');
      state.boardIpMode = 'full';
    }
    setBoardIpMode(prefix ? state.boardIpMode : 'full');

    const wrap = $('wiz-cred-presets');
    const items = bp.cred_presets || [];
    const pills = items.map((it, idx) => `
      <button type="button" class="cred-preset-pill" data-credid="${escHtml(it.id)}">
        <span>${escHtml(it.label)}</span>
        ${idx === 0 ? '<span class="badge badge-info">默认</span>' : ''}
      </button>`);
    pills.push('<button type="button" class="cred-preset-pill" data-credid="sshkey">SSH Key 免密</button>');
    pills.push('<button type="button" class="cred-preset-pill" data-credid="custom">自定义账户密码</button>');
    wrap.innerHTML = pills.join('');
    wrap.querySelectorAll('.cred-preset-pill').forEach((btn) => {
      btn.addEventListener('click', () => selectBoardCredPreset(btn.dataset.credid));
    });

    // Default to first configured preset if available, otherwise custom
    const curValid = state.boardCredPresetId && (
      state.boardCredPresetId === 'custom' ||
      state.boardCredPresetId === 'sshkey' ||
      items.some((x) => x.id === state.boardCredPresetId)
    );
    selectBoardCredPreset(curValid ? state.boardCredPresetId : (items.length ? items[0].id : 'custom'));
  }

  function prefillBoardHostValue(rawHost) {
    const v = (rawHost || '').trim();
    if (!v) return;
    let userPart = '';
    let hostPart = v;
    if (v.includes('@')) {
      const idx = v.indexOf('@');
      userPart = v.slice(0, idx);
      hostPart = v.slice(idx + 1);
    }
    if (userPart) {
      $('wiz-board-custom-user').value = userPart;
    }
    $('wiz-board-host').value = v;
    const prefix = (state.boardPresets && state.boardPresets.subnet_prefix) || '';
    if (prefix && hostPart.startsWith(prefix)) {
      $('wiz-board-ip-suffix').value = hostPart.slice(prefix.length);
      setBoardIpMode('prefix');
    } else if (hostPart) {
      setBoardIpMode('full');
    }
    updateBoardPreview();
  }

  function resolveBoardTarget() {
    const preset = getSelectedCredPreset();
    const pid = state.boardCredPresetId;
    const user = preset
      ? preset.user
      : ($('wiz-board-custom-user').value.trim() || 'root');

    let host = '';
    if (state.boardIpMode === 'prefix' && state.boardPresets && state.boardPresets.subnet_prefix) {
      const suf = $('wiz-board-ip-suffix').value.trim();
      if (suf) {
        if (suf.includes('@')) {
          host = suf;
        } else if (/^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(suf)) {
          host = `${user}@${suf}`;
        } else {
          host = `${user}@${state.boardPresets.subnet_prefix}${suf.replace(/^\.+/, '')}`;
        }
      }
    } else {
      const raw = $('wiz-board-host').value.trim();
      if (raw) {
        host = raw.includes('@') ? raw : `${user}@${raw}`;
      }
    }

    let authDesc = '';
    if (preset) authDesc = `全局预设: ${preset.label}`;
    else if (pid === 'sshkey') authDesc = 'SSH Key 免密';
    else authDesc = $('wiz-board-pass').value ? `自定义账户 (${user} / 密码已填写)` : `自定义账户 (${user} / 免密)`;

    return {
      host,
      password: pid === 'custom' ? $('wiz-board-pass').value : '',
      presetId: pid,
      authDesc,
    };
  }

  function updateBoardPreview() {
    const r = resolveBoardTarget();
    $('wiz-board-resolved-preview').textContent = r.host
      ? `目标连接：${r.host}  （${r.authDesc}）`
      : `目标连接：请填写开发板 IP  （${r.authDesc}）`;
    updateWizardStepSubtitles();
  }

  document.querySelectorAll('#wiz-ip-mode-toggle .seg-btn').forEach((b) => {
    b.addEventListener('click', () => setBoardIpMode(b.dataset.ipmode));
  });
  ['wiz-board-ip-suffix', 'wiz-board-host', 'wiz-board-custom-user', 'wiz-board-pass', 'wiz-board-img', 'wiz-commit-msg'].forEach((id) => {
    $(id).addEventListener('input', updateBoardPreview);
  });

  async function loadBoardPresets() {
    try {
      const res = await api('/api/board-presets');
      state.boardPresets = {
        subnet_prefix: res.subnet_prefix || '',
        cred_presets: res.cred_presets || [],
      };
    } catch (_) {
      state.boardPresets = { subnet_prefix: '', cred_presets: [] };
    }
    renderBoardPresetsUi();
    if ($('wiz-board-host').value && !$('wiz-board-ip-suffix').value) {
      prefillBoardHostValue($('wiz-board-host').value);
    }
  }

  function renderWizardReview() {
    const det = state.currentProfileDetail || {};
    const p = det.profile || {};
    const kg = det.kernel_git || {};
    const rg = det.repo_git || {};
    const bi = det.base_info || {};
    const ko = det.ko_preview || {};
    const koDet = det.ko_detected || {};
    const fw = det.firmware_info || {};
    const mode = state.wizardMode;

    const warns = [];
    const msg = $('wiz-commit-msg').value.trim();
    if (!msg && mode !== 'from-git') warns.push('⚠ 尚未填写「版本说明」，请返回第 3 步补充。');
    if (mode === 'board' && !resolveBoardTarget().host) warns.push('⚠ 尚未填写「开发板 IP 地址」，请返回第 2 步填写。');
    if (mode === 'board-img' && !$('wiz-board-img').value.trim()) warns.push('⚠ 尚未选择「本地镜像路径」，请返回第 2 步选择。');
    if ($('wiz-sync-ko').checked && ko.rule_count === 0 && !ko.explicit_none && !$('wiz-force-no-ko').checked) {
      warns.push('⚠ 当前分支尚未配置 .ko 同步规则，且未勾选“强制无 KO 继续”，请返回第 3 步配置。');
    }
    if (koDet.mismatch_warning) warns.push(`⚠ ${koDet.mismatch_warning}`);
    const hasSavedGitCred = Boolean(state.user && state.user.has_git_http_password);
    if (bi.is_lfs_pointer && !hasSavedGitCred && !$('wiz-lfs-pass').value && !$('wiz-git-push-pass').value) {
      warns.push('ℹ 当前分支底座为 LFS 指针（将优先从本地缓存还原；如未缓存且需认证请在步骤 1 填入凭据或先点“拉取 LFS”）。');
    }
    if (det.locks && (det.locks.sdk || det.locks.repo)) {
      warns.push('🔒 检测到当前 Profile 关联的 SDK 或数据仓正被并发任务占用，正式构建将被拦截。');
    }

    $('wiz-review-warnings').innerHTML = warns.map((w) =>
      `<div class="alert ${w.startsWith('ℹ') ? 'alert-info' : 'alert-warn'} small">${escHtml(w)}</div>`
    ).join('');

    // Build options tags
    const buildFlags = [
      $('wiz-build-uboot').checked ? 'U-Boot' : null,
      $('wiz-build-kernel').checked ? 'Kernel (单设备树)' : null,
      $('wiz-build-kernel-multidtb').checked ? 'Kernel (多设备树 HWDTB)' : null,
      $('wiz-sync-ko').checked ? '同步 .ko' : null,
      $('wiz-build-firmware').checked ? `firmware${fw.has_logo_partition ? ' (含 logo)' : ''}` : null,
      $('wiz-build-updateimg').checked ? 'update.img' : null,
      $('wiz-backup-existing').checked ? '备份旧镜像' : null,
      $('wiz-archive-update').checked ? '归档 update.img' : null,
      $('wiz-archive-rootfs').checked ? '归档 rootfs.ext4' : null,
    ].filter(Boolean);

    const conn = resolveBoardTarget();
    const sourceRows = mode === 'board'
      ? `
        <div class="review-row"><span class="review-key">来源模式</span><span class="review-val">开发板直拉 (SSH)</span></div>
        <div class="review-row"><span class="review-key">目标开发板</span><span class="review-val mono">${escHtml(conn.host || '未填写')}</span></div>
        <div class="review-row"><span class="review-key">认证方式</span><span class="review-val">${escHtml(conn.authDesc)}</span></div>`
      : (mode === 'board-img'
        ? `
          <div class="review-row"><span class="review-key">来源模式</span><span class="review-val">本地镜像导入</span></div>
          <div class="review-row"><span class="review-key">镜像/目录路径</span><span class="review-val mono">${escHtml($('wiz-board-img').value.trim() || '未填写')}</span></div>`
        : `
          <div class="review-row"><span class="review-key">来源模式</span><span class="review-val">Git 离线无板还原</span></div>
          <div class="review-row"><span class="review-key">目标版本</span><span class="review-val mono">${escHtml($('wiz-git-ref').value || '当前分支 HEAD')}</span></div>`);

    const koSummary = !$('wiz-sync-ko').checked
      ? '已关闭同步'
      : (ko.explicit_none
        ? 'NONE（显式跳过）'
        : (ko.rule_count > 0 ? `${ko.rule_count} 条规则（就绪 ${ko.ok_count}）` : '未配置规则'));

    const gitAction = mode === 'from-git'
      ? '仅离线还原（不回写数据仓）'
      : ($('wiz-no-extract').checked
        ? '跳过差异提取与提交'
        : ($('wiz-no-commit').checked
          ? '仅提取差异，暂不 commit'
          : ($('wiz-auto-push').checked ? '提取差异 → 提交 → 自动推送 origin' : '提取差异 → 仅本地提交')));

    const authorStr = `${$('wiz-git-name').value.trim() || (state.user && state.user.git_name) || '-'} <${$('wiz-git-email').value.trim() || (state.user && state.user.git_email) || '-'}>`;

    $('wiz-review-grid').innerHTML = `
      <div class="review-card">
        <div class="review-card-head">
          <strong>1. 环境与分支</strong>
          <button type="button" class="btn btn-ghost btn-xs wiz-jump-btn" data-goto="1">修改</button>
        </div>
        <div class="review-row"><span class="review-key">Profile</span><span class="review-val">${escHtml(p.PROFILE_NAME || '-')}</span></div>
        <div class="review-row"><span class="review-key">SDK Kernel 分支</span><span class="review-val mono">${escHtml(kg.is_git ? `${kg.branch} @ ${kg.commit}` : '无 SDK')}</span></div>
        <div class="review-row"><span class="review-key">ROOTFS 分支</span><span class="review-val mono">${escHtml(rg.is_git ? `${rg.branch} @ ${rg.commit}` : '未配置')}</span></div>
        <div class="review-row"><span class="review-key">根文件系统底座</span><span class="review-val mono">${escHtml(bi.base_image || '未配置')}</span></div>
      </div>

      <div class="review-card">
        <div class="review-card-head">
          <strong>2. 镜像来源</strong>
          <button type="button" class="btn btn-ghost btn-xs wiz-jump-btn" data-goto="2">修改</button>
        </div>
        ${sourceRows}
      </div>

      <div class="review-card">
        <div class="review-card-head">
          <strong>3. 编译、.ko 与打包</strong>
          <button type="button" class="btn btn-ghost btn-xs wiz-jump-btn" data-goto="3">修改</button>
        </div>
        <div class="review-row"><span class="review-key">启用的步骤</span><span class="review-val">${escHtml(buildFlags.join(' · ') || '无')}</span></div>
        <div class="review-row"><span class="review-key">.ko 模块</span><span class="review-val">${escHtml(koSummary)}</span></div>
        <div class="review-row"><span class="review-key">Git 差异与推送</span><span class="review-val">${escHtml(gitAction)}</span></div>
        <div class="review-row"><span class="review-key">Git 提交身份</span><span class="review-val mono">${escHtml(authorStr)}</span></div>
      </div>

      <div class="review-card">
        <div class="review-card-head">
          <strong>版本说明 (/etc/buildinfo${mode === 'from-git' ? '，可选' : ' &amp; commit'})</strong>
          <button type="button" class="btn btn-ghost btn-xs wiz-jump-btn" data-goto="3">修改</button>
        </div>
        <div class="review-msg-box">${msg ? escHtml(msg) : (mode === 'from-git' ? '<span class="muted">（留空，保持还原镜像原有 /etc/buildinfo 不变）</span>' : '<span class="muted">（尚未填写，请点击右上角“修改”补充）</span>')}</div>
      </div>
    `;

    $('wiz-review-grid').querySelectorAll('.wiz-jump-btn').forEach((btn) => {
      btn.addEventListener('click', () => setWizardStep(Number(btn.dataset.goto)));
    });
  }

  async function initWizard(preferredProfileId = '') {
    await loadBoardPresets();
    const d = await api('/api/profiles');
    state.profiles = d.profiles || [];
    const sel = $('wiz-profile');
    const prev = sel.value;
    const prefProf = (state.user && state.user.preferences && state.user.preferences.default_profile) || '';
    if (!state.profiles.length) {
      state.currentProfileDetail = null;
      sel.innerHTML = '<option value="">(暂无可用 Profile，请先点击右上角“+ 新建 Profile”)</option>';
      $('btn-wiz-edit-profile').classList.add('hidden');
      $('btn-wiz-del-profile').classList.add('hidden');
      $('wiz-profile-meta').innerHTML = '<span class="muted">当前尚未配置任何 SDK Profile，请点击右上角 <strong>+ 新建 Profile</strong> 开始使用。</span>';
      $('wiz-repo-ref-warn').classList.add('hidden');
      $('wiz-repo-lock-warn').classList.add('hidden');
      $('wiz-base-info-bar').classList.add('hidden');
      $('wiz-ko-preview').innerHTML = '';
      $('wiz-ko-none-confirm-wrap').classList.add('hidden');
      $('wiz-kernel-cur').textContent = '未选择 Profile';
      $('wiz-kernel-subj').textContent = '';
      $('wiz-repo-cur').textContent = '未选择 Profile';
      $('wiz-repo-subj').textContent = '';
      $('btn-pick-kernel-branch').disabled = true;
      $('btn-fetch-kernel').disabled = true;
      $('btn-pull-kernel').disabled = true;
      $('btn-push-kernel').disabled = true;
      $('btn-new-branch-kernel').disabled = true;
      $('btn-pick-repo-branch').disabled = true;
      $('btn-fetch-repo').disabled = true;
      $('btn-pull-repo').disabled = true;
      $('btn-push-repo').disabled = true;
      $('btn-new-branch-repo').disabled = true;
      setWizardStep(1);
      return;
    }
    sel.innerHTML = state.profiles.map((p) => {
      const tag = p.visibility === 'private' ? '[私有] ' : '';
      const ownerTag = p.owner ? ` [${p.owner}]` : '';
      return `<option value="${escHtml(p.id)}">${tag}${escHtml(p.PROFILE_NAME)}${escHtml(ownerTag)} — ${escHtml(p.PROFILE_DESC || p.file_name)}</option>`;
    }).join('');
    if (preferredProfileId && state.profiles.some((p) => p.id === preferredProfileId)) {
      sel.value = preferredProfileId;
    } else if (prev && state.profiles.some((p) => p.id === prev)) {
      sel.value = prev;
    } else if (prefProf && state.profiles.some((p) => p.id === prefProf)) {
      sel.value = prefProf;
    }
    applyUserPreferencesToWizard();
    setWizardStep(1);
    if (sel.value) {
      await loadWizardProfileDetail(sel.value);
    }
  }

  // ---- VS Code-style Instant-Search Branch Quick-Pick ----
  const bpState = {
    kind: 'repo', // 'kernel' | 'repo'
    items: [], // flattened { type: 'local'|'remote', value, name, date, commit, subject, isCurrent, tag }
    filtered: [],
    focusIdx: 0,
  };

  function bpHighlightText(text, tokens) {
    const raw = String(text || '');
    if (!tokens.length) return escHtml(raw);
    const escapedTokens = tokens.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).filter(Boolean);
    if (!escapedTokens.length) return escHtml(raw);
    const re = new RegExp(`(${escapedTokens.join('|')})`, 'ig');
    let out = '';
    let last = 0;
    let m;
    while ((m = re.exec(raw)) !== null) {
      if (m.index > last) out += escHtml(raw.slice(last, m.index));
      out += `<span class="bp-hl">${escHtml(m[0])}</span>`;
      last = m.index + m[0].length;
      if (m[0].length === 0) break;
    }
    if (last < raw.length) out += escHtml(raw.slice(last));
    return out;
  }

  function bpRenderList() {
    const q = ($('bp-search').value || '').trim().toLowerCase();
    const tokens = q ? q.split(/\s+/).filter(Boolean) : [];
    bpState.filtered = bpState.items.filter((it) => {
      if (!tokens.length) return true;
      const hay = `${it.name} ${it.date} ${it.commit} ${it.subject}`.toLowerCase();
      return tokens.every((tk) => hay.includes(tk));
    });
    if (bpState.focusIdx >= bpState.filtered.length) bpState.focusIdx = 0;

    $('bp-count').textContent = tokens.length
      ? `匹配 ${bpState.filtered.length} / ${bpState.items.length} 个分支`
      : `共 ${bpState.items.length} 个分支（按最新提交时间倒序）`;

    const wrap = $('bp-list');
    if (!bpState.filtered.length) {
      wrap.innerHTML = '<div class="muted small" style="padding:18px;text-align:center">未找到匹配的分支，可尝试其他关键字或点右上角“+ 新分支”。</div>';
      return;
    }

    let lastGroup = '';
    const htmlParts = [];
    bpState.filtered.forEach((it, idx) => {
      const grp = it.type === 'local' ? '本地分支' : '远端分支（检出自动建跟踪分支）';
      if (grp !== lastGroup) {
        htmlParts.push(`<div class="bp-section-label">${grp}</div>`);
        lastGroup = grp;
      }
      const badge = it.isCurrent
        ? '<span class="badge badge-success">当前</span>'
        : (it.type === 'remote' ? '<span class="badge badge-neutral">远端</span>' : '');
      htmlParts.push(`
        <button type="button" class="bp-item ${it.isCurrent ? 'current' : ''} ${idx === bpState.focusIdx ? 'focused' : ''}" data-idx="${idx}">
          <div class="bp-item-left">
            <div class="inline-action" style="gap:6px;min-width:0">
              <span class="bp-item-name">${bpHighlightText(it.name, tokens)}</span>
              ${badge}
            </div>
            ${it.subject ? `<div class="bp-item-subj">${escHtml(it.subject)}</div>` : ''}
          </div>
          <div class="bp-item-right">
            <span>${escHtml(it.commit)}</span>
            <span>${escHtml(it.date || '')}</span>
          </div>
        </button>`);
    });
    wrap.innerHTML = htmlParts.join('');

    wrap.querySelectorAll('.bp-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.idx);
        const target = bpState.filtered[idx];
        if (target) bpPickBranch(target);
      });
    });

    const focusedEl = wrap.querySelector('.bp-item.focused');
    if (focusedEl) {
      focusedEl.scrollIntoView({ block: 'nearest' });
    }
  }

  function closeBranchPicker() {
    $('branch-picker-modal').classList.add('hidden');
  }

  function openBranchPicker(kind) {
    if (!state.currentProfileDetail) return;
    const gi = kind === 'kernel' ? state.currentProfileDetail.kernel_git : state.currentProfileDetail.repo_git;
    if (!gi || !gi.is_git) return;
    bpState.kind = kind;
    bpState.items = [];
    for (const b of gi.local_branches || []) {
      bpState.items.push({
        type: 'local',
        value: b.name,
        name: b.name,
        date: b.date || '',
        commit: b.commit || '',
        subject: b.subject || '',
        isCurrent: Boolean(b.is_current),
        tag: b.tag || '',
      });
    }
    for (const r of gi.remote_only_branches || []) {
      bpState.items.push({
        type: 'remote',
        value: r.ref,
        name: r.ref,
        date: r.date || '',
        commit: r.commit || '',
        subject: r.subject || '',
        isCurrent: false,
        tag: r.tag || '',
      });
    }
    bpState.focusIdx = 0;
    $('bp-title').textContent = kind === 'kernel' ? 'SDK Kernel 分支' : 'ROOTFS 数据仓分支';
    $('bp-search').value = '';
    $('branch-picker-modal').classList.remove('hidden');
    bpRenderList();
    setTimeout(() => $('bp-search').focus(), 20);
  }

  async function bpPickBranch(item) {
    if (item.isCurrent) {
      closeBranchPicker();
      return;
    }
    const kind = bpState.kind;
    closeBranchPicker();
    await doCheckout(kind, item.value);
  }

  $('btn-pick-kernel-branch').addEventListener('click', () => openBranchPicker('kernel'));
  $('btn-pick-repo-branch').addEventListener('click', () => openBranchPicker('repo'));
  $('bp-close').addEventListener('click', closeBranchPicker);
  $('branch-picker-modal').addEventListener('click', (e) => {
    if (e.target === $('branch-picker-modal')) closeBranchPicker();
  });
  $('bp-search').addEventListener('input', () => {
    bpState.focusIdx = 0;
    bpRenderList();
  });
  $('bp-search').addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeBranchPicker();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (bpState.filtered.length) {
        bpState.focusIdx = (bpState.focusIdx + 1) % bpState.filtered.length;
        bpRenderList();
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (bpState.filtered.length) {
        bpState.focusIdx = (bpState.focusIdx - 1 + bpState.filtered.length) % bpState.filtered.length;
        bpRenderList();
      }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const target = bpState.filtered[bpState.focusIdx];
      if (target) bpPickBranch(target);
    }
  });
  $('bp-new-btn').addEventListener('click', () => {
    const k = bpState.kind;
    closeBranchPicker();
    openNewBranchModal(k);
  });
  $('bp-fetch-btn').addEventListener('click', () => withBusyButton($('bp-fetch-btn'), '拉取中...', async () => {
    const k = bpState.kind;
    await doGitFetch(k);
    openBranchPicker(k);
  }));

  function renderKoPreview(ko) {
    const box = $('wiz-ko-preview');
    const warnWrap = $('wiz-ko-none-confirm-wrap');
    if (!ko) {
      box.innerHTML = '';
      warnWrap.classList.add('hidden');
      return;
    }
    const entries = ko.entries || [];
    const noRules = (ko.rule_count === 0 && !ko.explicit_none);
    warnWrap.classList.toggle('hidden', !noRules || !$('wiz-sync-ko').checked);

    const canOpRepo = Boolean(
      state.currentProfileDetail &&
      state.currentProfileDetail.profile &&
      state.currentProfileDetail.profile.can_operate_repo &&
      state.currentProfileDetail.repo_git &&
      state.currentProfileDetail.repo_git.is_git
    );
    let html = `
      <div class="inline-action" style="justify-content:space-between;flex-wrap:wrap;gap:6px">
        <div><strong>.ko 同步规则预览</strong> <span class="muted">(${escHtml(ko.rule_source || '未配置')})</span></div>
        <div class="inline-action" style="gap:6px;flex-wrap:wrap">
          <span class="badge badge-info">规则 ${ko.rule_count} 条</span>
          <span class="badge badge-success">就绪 ${ko.ok_count}</span>
          ${ko.miss_count ? `<span class="badge badge-warn">待编译/缺失 ${ko.miss_count}</span>` : ''}
          ${canOpRepo ? `<button type="button" class="btn btn-primary btn-xs" onclick="window._openKoConfigModal()">配置 .ko</button>` : ''}
        </div>
      </div>`;
    const det = state.currentProfileDetail ? state.currentProfileDetail.ko_detected : null;
    if (det && det.recommended_preset_id) {
      const confMap = {
        high: { cls: 'badge-success', txt: `${(det.agree_sources || []).length} 源一致` },
        medium: { cls: 'badge-info', txt: '单源识别' },
        conflict: { cls: 'badge-danger', txt: 'Kernel/ROOTFS 冲突' },
      };
      const cm = confMap[det.confidence] || { cls: 'badge-neutral', txt: '识别结果' };
      const srcs = (det.agree_sources || []).join(' + ');
      html += `
        <div class="ko-detect-strip ${det.confidence === 'conflict' ? 'conflict' : ''}">
          <div class="inline-action" style="justify-content:space-between;flex-wrap:wrap;gap:6px">
            <div>
              <strong>★ 自动识别生效 WiFi .ko：</strong>
              <span>${escHtml(det.recommended_name)}</span>
              <span class="badge ${cm.cls}" style="margin-left:6px">${escHtml(cm.txt)}</span>
              ${srcs ? `<span class="small muted" style="margin-left:6px">(${escHtml(srcs)})</span>` : ''}
            </div>
            ${canOpRepo ? `<button type="button" class="btn btn-secondary btn-xs" onclick="window._applyDetectedKo()">一键应用识别结果</button>` : ''}
          </div>
          ${det.stale_build_warning ? `<div class="small" style="color:#fbbf24">⚠ ${escHtml(det.stale_build_warning)}</div>` : ''}
          ${det.mismatch_warning ? `<div class="small" style="color:#f87171">⚠ ${escHtml(det.mismatch_warning)}</div>` : ''}
        </div>`;
    }
    if (entries.length) {
      html += '<div class="mt-8">' + entries.map((e) => `
        <div class="ko-entry">
          <span class="badge ${e.status === 'OK' ? 'badge-success' : 'badge-warn'}">${e.status === 'OK' ? '就绪' : '缺失'}</span>
          <span>${escHtml(e.src_spec)} → <strong>${escHtml(e.dst_abs)}</strong></span>
          ${e.size_bytes ? `<span class="muted">(${formatBytes(e.size_bytes)})</span>` : ''}
        </div>`).join('') + '</div>';
    } else if (ko.explicit_none) {
      html += '<div class="muted mt-4">当前分支显式配置为 NONE，将跳过 .ko 同步。</div>';
    }
    box.innerHTML = html;
  }

  async function loadWizardProfileDetail(profileId) {
    resetWizardSafetyCheckboxes();
    const seq = ++state.profileDetailSeq;
    try {
      const detail = await api(`/api/profiles/${encodeURIComponent(profileId)}/detail`);
      if (seq !== state.profileDetailSeq) return;
      state.currentProfileDetail = detail;
      const p = detail.profile;
      const kg = detail.kernel_git;
      const rg = detail.repo_git;

      $('btn-wiz-edit-profile').classList.toggle('hidden', !p.can_edit);
      $('btn-wiz-del-profile').classList.toggle('hidden', !p.can_edit);

      const visLabel = p.visibility === 'private' ? '私有 (仅自己可见)' : '公开 (团队共享)';
      const fw = detail.firmware_info || null;
      const logoStrip = (fw && fw.sdk_present)
        ? (fw.has_logo_partition
          ? `<span>LOGO 分区: <span class="badge badge-success">含 logo 分区${fw.logo_partition_mb ? ` (${fw.logo_partition_mb}MB)` : ''}</span></span>`
          : `<span>LOGO 分区: <span class="badge badge-neutral">无 logo 分区</span></span>`)
        : '';
      $('wiz-profile-meta').innerHTML = `
        <span>可见性: <code>${visLabel}</code>${p.owner ? ` (归属: <code>${escHtml(p.owner)}</code>)` : ''}</span>
        <span>SDK: <code class="mono">${escHtml(p.SDK_DIR || '无 SDK 独立模式')}</code></span>
        <span>数据仓: <code class="mono">${escHtml(p.ROOTFS_REPO || '未配置')}</code></span>
        <span>输出镜像: <code class="mono">${escHtml(p.SDK_ROOTFS_OUT || '默认')}</code></span>
        <span>执行用户: <code>${escHtml(p.SDK_USER)}</code></span>
        ${logoStrip}
      `;

      // Detect SDK kernel_multidtb support and enforce mutual exclusion with single-DTB kernel
      const kmd = detail.kernel_multidtb_info || null;
      const kmdChk = $('wiz-build-kernel-multidtb');
      const kmdBadge = $('wiz-kmdtb-badge');
      const kmdDesc = $('wiz-kmdtb-desc');
      const kmdLbl = $('wiz-build-kmdtb-label');
      if (kmd && kmd.sdk_present && kmd.supported) {
        kmdChk.disabled = false;
        kmdLbl.style.opacity = '';
        kmdBadge.textContent = kmd.board_multidtb ? `支持 · ${kmd.board_multidtb}` : '支持 HWDTB';
        kmdBadge.className = 'badge badge-info';
        kmdDesc.innerHTML = `执行 <code>${escHtml(kmd.cmd || './build.sh kernel_multidtb')}</code>（与单设备树互斥）`;
      } else {
        const wasMulti = kmdChk.checked;
        kmdChk.checked = false;
        kmdChk.disabled = true;
        kmdLbl.style.opacity = '0.55';
        if (wasMulti) $('wiz-build-kernel').checked = true;
        if (kmd && kmd.sdk_present) {
          kmdBadge.textContent = '当前分支不支持';
          kmdBadge.className = 'badge badge-neutral';
          kmdDesc.textContent = kmd.reason || '当前 SDK build.sh 未检测到 kernel_multidtb';
        } else {
          kmdBadge.className = 'badge hidden';
          kmdDesc.textContent = '无 SDK 模式';
        }
      }

      // Auto-select & display firmware build checkbox based on SDK logo partition detection
      const fwBadge = $('wiz-fw-logo-badge');
      const fwDesc = $('wiz-fw-desc');
      if (fw && fw.sdk_present) {
        $('wiz-build-firmware').checked = Boolean(fw.recommend_firmware);
        if (fw.has_logo_partition) {
          fwBadge.textContent = `含 logo 分区${fw.logo_partition_mb ? ` ${fw.logo_partition_mb}MB` : ''} · 自动开启`;
          fwBadge.className = 'badge badge-success';
        } else if (!fw.rockdev_ready) {
          fwBadge.textContent = '无 logo 分区 · 缺 parameter';
          fwBadge.className = 'badge badge-warn';
        } else {
          fwBadge.textContent = '无 logo 分区 · 自动跳过';
          fwBadge.className = 'badge badge-neutral';
        }
        fwDesc.textContent = fw.reason || '执行 Profile 的 SDK_BUILD_FIRMWARE_CMD';
      } else {
        fwBadge.className = 'badge hidden';
        fwDesc.textContent = '无 SDK 模式，跳过 firmware';
      }

      // Repo shared reference warning
      const refHtml = formatRepoRefWarning(detail.repo_references || []);
      const refBox = $('wiz-repo-ref-warn');
      if (refHtml) {
        refBox.innerHTML = refHtml;
        refBox.classList.remove('hidden');
      } else {
        refBox.classList.add('hidden');
      }

      // Active lock warning for SDK / Repo
      const lkParts = [];
      if (detail.locks && detail.locks.sdk) {
        const l = detail.locks.sdk;
        lkParts.push(`SDK 目录正被占用 (用户=${escHtml(l.USER || '?')}, 阶段=${escHtml(l.STAGE || '?')}, PID=${escHtml(l.PID || '?')})`);
      }
      if (detail.locks && detail.locks.repo) {
        const l = detail.locks.repo;
        lkParts.push(`根文件系统仓库正被占用 (用户=${escHtml(l.USER || '?')}, 阶段=${escHtml(l.STAGE || '?')}, PID=${escHtml(l.PID || '?')})`);
      }
      const lkBox = $('wiz-repo-lock-warn');
      if (lkParts.length) {
        lkBox.innerHTML = `<strong>🔒 并发锁占用提醒：</strong>${lkParts.join('；')}。正式构建或切分支将被并发锁拦截。`;
        lkBox.classList.remove('hidden');
      } else {
        lkBox.classList.add('hidden');
      }

      // Helper to render ahead/behind badge
      const setAheadBadge = (el, gi) => {
        if (!gi || !gi.is_git) {
          el.className = 'badge hidden';
          return;
        }
        if (gi.ahead === -1) {
          el.textContent = '未推送远端';
          el.className = 'badge badge-warn';
        } else if (gi.ahead > 0 && gi.behind > 0) {
          el.textContent = `领先 ${gi.ahead} / 落后 ${gi.behind}`;
          el.className = 'badge badge-warn';
        } else if (gi.ahead > 0) {
          el.textContent = `领先远端 ${gi.ahead}`;
          el.className = 'badge badge-info';
        } else if (gi.behind > 0) {
          el.textContent = `落后远端 ${gi.behind}`;
          el.className = 'badge badge-warn';
        } else {
          el.className = 'badge hidden';
        }
      };

      // Kernel Git
      if (kg && kg.is_git) {
        $('wiz-kernel-cur').textContent = kg.branch;
        $('wiz-kernel-subj').textContent = `${kg.commit} · ${kg.commit_subject || ''}`;
        const dBadge = $('wiz-kernel-dirty');
        if (kg.dirty_count > 0) {
          dBadge.textContent = `${kg.dirty_count} 项未提交改动 ▸`;
          dBadge.className = 'badge badge-warn';
        } else {
          dBadge.textContent = '工作区干净';
          dBadge.className = 'badge badge-success';
        }
        setAheadBadge($('wiz-kernel-ahead'), kg);
        $('btn-pick-kernel-branch').disabled = false;
        $('btn-fetch-kernel').disabled = false;
        $('btn-pull-kernel').disabled = false;
        $('btn-push-kernel').disabled = false;
        $('btn-new-branch-kernel').disabled = false;
      } else {
        $('wiz-kernel-cur').textContent = p.SDK_DIR ? '未检测到 Kernel Git 仓库' : '无 SDK 模式';
        $('wiz-kernel-subj').textContent = '';
        $('wiz-kernel-dirty').className = 'badge hidden';
        $('wiz-kernel-ahead').className = 'badge hidden';
        $('btn-pick-kernel-branch').disabled = true;
        $('btn-fetch-kernel').disabled = true;
        $('btn-pull-kernel').disabled = true;
        $('btn-push-kernel').disabled = true;
        $('btn-new-branch-kernel').disabled = true;
      }

      // Repo Git
      const hasRepo = Boolean(rg && rg.is_git);
      if (hasRepo) {
        $('wiz-repo-cur').textContent = rg.branch;
        $('wiz-repo-subj').textContent = `${rg.commit} · ${rg.commit_subject || ''}`;
        const rBadge = $('wiz-repo-dirty');
        if (rg.dirty_count > 0) {
          rBadge.textContent = `${rg.dirty_count} 项未提交改动 ▸`;
          rBadge.className = 'badge badge-warn';
        } else {
          rBadge.textContent = '工作区干净';
          rBadge.className = 'badge badge-success';
        }
        setAheadBadge($('wiz-repo-ahead'), rg);
        $('btn-pick-repo-branch').disabled = false;
        $('btn-fetch-repo').disabled = false;
        $('btn-pull-repo').disabled = false;
        $('btn-push-repo').disabled = false;
        $('btn-new-branch-repo').disabled = false;
      } else {
        $('wiz-repo-cur').textContent = '未配置 ROOTFS_REPO';
        $('wiz-repo-subj').textContent = '';
        $('wiz-repo-dirty').className = 'badge hidden';
        $('wiz-repo-ahead').className = 'badge hidden';
        $('btn-pick-repo-branch').disabled = true;
        $('btn-fetch-repo').disabled = true;
        $('btn-pull-repo').disabled = true;
        $('btn-push-repo').disabled = true;
        $('btn-new-branch-repo').disabled = true;
      }

      // Base image (base.conf) status bar
      const baseBar = $('wiz-base-info-bar');
      const bi = detail.base_info || {};
      if (hasRepo) {
        baseBar.classList.remove('hidden');
        const stBadge = $('wiz-base-status');
        if (!bi.exists || !bi.base_image) {
          if (bi.remote_has_base) {
            stBadge.textContent = '远端已建底座 · 待拉取';
            stBadge.className = 'badge badge-info';
            const byTxt = bi.remote_base_author ? `由 ${bi.remote_base_author}${bi.remote_base_date ? ` (${bi.remote_base_date})` : ''} 建立` : '已在远端建立';
            $('wiz-base-detail').textContent = `检测到远端 ${bi.remote_branch} ${byTxt}底座 BASE_IMAGE=${bi.remote_base_image} — 请点击上方 ROOTFS 仓库「拉取」直接复用团队统一底座，无需重复新建！`;
          } else {
            stBadge.textContent = '未配置 base.conf';
            stBadge.className = 'badge badge-warn';
            $('wiz-base-detail').textContent = '当前分支尚未配置 base.conf 底座，可点击“管理底座”基于历史提交一键建底座（Git 离线还原也自动兼容旧版 .7z 整包存档）。';
          }
        } else if (!bi.file_exists) {
          stBadge.textContent = '底座文件缺失';
          stBadge.className = 'badge badge-danger';
          $('wiz-base-detail').textContent = `BASE_IMAGE=${bi.base_image} (路径不存在: ${bi.resolved_path})`;
        } else if (bi.is_lfs_pointer) {
          stBadge.textContent = 'LFS 指针未拉取';
          stBadge.className = 'badge badge-danger';
          $('wiz-base-detail').textContent = `BASE_IMAGE=${bi.base_image}（当前仅为 LFS 指针文件，点击“拉取底座 LFS”即可按需拉取，或在下方填写 Git 凭据直接构建自动拉取）`;
        } else {
          stBadge.textContent = `就绪 (${formatBytes(bi.file_size_bytes)})`;
          stBadge.className = 'badge badge-success';
          $('wiz-base-detail').textContent = `BASE_IMAGE=${bi.base_image}${bi.base_label ? ` · ${bi.base_label}` : ''}`;
        }
        const canOpRepo = Boolean(p.can_operate_repo || p.can_edit || (state.user && state.user.role === 'admin'));
        $('btn-edit-base-conf').classList.toggle('hidden', !canOpRepo);
        $('btn-pull-base-lfs').classList.toggle('hidden', !bi.is_lfs_pointer);
        $('btn-open-base-manager').classList.toggle('hidden', !canOpRepo);
        $('wiz-base-lfs-cred').classList.toggle('hidden', !bi.is_lfs_pointer);
        if (bi.is_lfs_pointer && !$('wiz-lfs-user').value && state.user && state.user.preferences) {
          $('wiz-lfs-user').value = state.user.preferences.git_push_user || '';
        }
        loadBaseBranchSummaryBadge(profileId);
        loadRepoGitLog(profileId);
      } else {
        baseBar.classList.add('hidden');
        $('wiz-base-lfs-cred').classList.add('hidden');
        $('wiz-uninit-branches-badge').classList.add('hidden');
        state.repoGitLogCommits = [];
        $('wiz-git-ref').innerHTML = '<option value="">当前分支最新提交 (HEAD)</option>';
        renderSelectedGitRefPreview();
      }

      // Default board: prefer user account preference, fallback to Profile DEFAULT_BOARD
      const userBoard = (state.user && state.user.preferences && state.user.preferences.default_board) || '';
      if (!$('wiz-board-host').value && !$('wiz-board-ip-suffix').value) {
        prefillBoardHostValue(userBoard || p.DEFAULT_BOARD || '');
      }

      // Repo warning (Git author strictly uses logged-in account, never read from repo .git/config)
      $('wiz-no-repo-warn').classList.toggle('hidden', hasRepo);
      if (state.user) {
        if (!$('wiz-git-name').value) $('wiz-git-name').value = state.user.git_name || '';
        if (!$('wiz-git-email').value) $('wiz-git-email').value = state.user.git_email || '';
        const gn = $('wiz-git-name').value || state.user.git_name || '';
        const ge = $('wiz-git-email').value || state.user.git_email || '';
        $('wiz-git-author-summary').textContent = gn && ge ? `提交身份: ${gn} <${ge}>` : '未绑定 Git 身份（请在左下角账号菜单设置）';
      }

      renderKoPreview(detail.ko_preview);
      syncWizardVisibility();
      updateWizardStepSubtitles();
      if (state.wizardStep === 4) {
        renderWizardReview();
      }
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  function syncWizardVisibility() {
    const mode = state.wizardMode;
    $('wiz-panel-board').classList.toggle('hidden', mode !== 'board');
    $('wiz-panel-board-img').classList.toggle('hidden', mode !== 'board-img');
    $('wiz-panel-from-git').classList.toggle('hidden', mode !== 'from-git');
    $('wiz-sensitive-box').classList.toggle('hidden', mode === 'from-git');
    $('wiz-git-card').classList.toggle('hidden', mode === 'from-git');
    const msgLbl = $('wiz-commit-msg-label');
    if (msgLbl) {
      msgLbl.textContent = mode === 'from-git'
        ? '版本说明（可选 — Git 离线还原未修改 rootfs 时可留空，保留原 /etc/buildinfo）'
        : '版本说明 *（写入 /etc/buildinfo 与 Git commit）';
    }

    const skipExtract = $('wiz-no-extract').checked;
    const skipCommit = $('wiz-no-commit').checked;
    $('wiz-no-commit').disabled = skipExtract;
    $('wiz-auto-push').disabled = skipExtract || skipCommit;
    $('wiz-git-author-box').classList.toggle('hidden', skipExtract || skipCommit);
    $('wiz-git-push-cred').classList.toggle('hidden', skipExtract || skipCommit || !$('wiz-auto-push').checked);

    if (state.currentProfileDetail) {
      renderKoPreview(state.currentProfileDetail.ko_preview);
    }
    updateWizardStepSubtitles();
  }

  $('wiz-profile').addEventListener('change', () => loadWizardProfileDetail($('wiz-profile').value));
  $('btn-reload-profile').addEventListener('click', () => {
    if ($('wiz-profile').value) loadWizardProfileDetail($('wiz-profile').value);
  });

  document.querySelectorAll('#wiz-mode-tabs .mode-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.wizardMode = btn.dataset.mode;
      document.querySelectorAll('#wiz-mode-tabs .mode-tab').forEach((b) => b.classList.toggle('active', b === btn));
      syncWizardVisibility();
    });
  });

  ['wiz-no-extract', 'wiz-no-commit', 'wiz-auto-push', 'wiz-sync-ko'].forEach((id) => {
    $(id).addEventListener('change', syncWizardVisibility);
  });

  async function doCheckout(kind, target) {
    const pid = $('wiz-profile').value;
    if (!pid || !target) return;
    if (!confirm(`确定要将 ${kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓'} 切换到分支 "${target}" 吗？`)) return;
    showToast(`正在切换分支 ${target}...`);
    try {
      await api(`/api/profiles/${encodeURIComponent(pid)}/checkout`, {
        method: 'POST',
        body: { kind, target },
      });
      showToast(`已成功切换到分支 ${target}`);
      await loadWizardProfileDetail(pid);
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  async function doGitFetch(kind) {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    showToast(`正在获取 ${kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓'} origin 远端状态...`);
    try {
      await api(`/api/profiles/${encodeURIComponent(pid)}/git-fetch`, {
        method: 'POST',
        body: { kind },
      });
      showToast('已获取远端最新分支信息');
      await loadWizardProfileDetail(pid);
    } catch (err) {
      if (confirm(`免密获取远端失败：\n${err.message}\n\n是否临时输入 HTTPS 凭据 / Gitea Token 重试？（仅内存生效绝不保存）`)) {
        const gUser = prompt('请输入 Git 用户名（留空按个人偏好或 URL 默认）：', (state.user && state.user.preferences && state.user.preferences.git_push_user) || '');
        if (gUser === null) return;
        const gPass = prompt('请输入 Git 密码 / Gitea Token：');
        if (!gPass) return;
        try {
          await api(`/api/profiles/${encodeURIComponent(pid)}/git-fetch`, {
            method: 'POST',
            body: { kind, git_user: gUser.trim(), git_password: gPass },
          });
          showToast('已通过凭据获取远端最新分支信息');
          await loadWizardProfileDetail(pid);
        } catch (err2) {
          showToast(err2.message, 'err');
        }
      }
    }
  }
  $('btn-fetch-kernel').addEventListener('click', () => withBusyButton($('btn-fetch-kernel'), '获取中...', () => doGitFetch('kernel')));
  $('btn-fetch-repo').addEventListener('click', () => withBusyButton($('btn-fetch-repo'), '获取中...', () => doGitFetch('repo')));

  async function doGitPull(kind) {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    const label = kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓';
    showToast(`正在快进拉取 ${label} (git pull --ff-only)...`);
    const showPullOk = (res) => {
      if (res && res.updated) {
        showToast(`${label} 已快进同步：${res.before_sha} → ${res.after_sha}`);
      } else {
        showToast(`${label} 当前分支已是最新`);
      }
    };
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/git-pull`, {
        method: 'POST',
        body: { kind },
      });
      showPullOk(res);
      await loadWizardProfileDetail(pid);
    } catch (err) {
      const msg = String(err.message || '');
      const isConflict = /无法安全快进合并|分离头指针|conflict|fast-forward|divergent|overwritten/i.test(msg);
      if (isConflict) {
        showToast(msg, 'err');
        return;
      }
      if (confirm(`快进拉取失败：\n${msg}\n\n是否临时输入 HTTPS 凭据 / Gitea Token 重试？（仅内存生效绝不保存）`)) {
        const gUser = prompt('请输入 Git 用户名（留空按个人偏好或 URL 默认）：', (state.user && state.user.preferences && state.user.preferences.git_push_user) || '');
        if (gUser === null) return;
        const gPass = prompt('请输入 Git 密码 / Gitea Token：');
        if (!gPass) return;
        try {
          const res2 = await api(`/api/profiles/${encodeURIComponent(pid)}/git-pull`, {
            method: 'POST',
            body: { kind, git_user: gUser.trim(), git_password: gPass },
          });
          showPullOk(res2);
          await loadWizardProfileDetail(pid);
        } catch (err2) {
          showToast(err2.message, 'err');
        }
      }
    }
  }
  $('btn-pull-kernel').addEventListener('click', () => withBusyButton($('btn-pull-kernel'), '拉取中...', () => doGitPull('kernel')));
  $('btn-pull-repo').addEventListener('click', () => withBusyButton($('btn-pull-repo'), '拉取中...', () => doGitPull('repo')));

  async function doGitPush(kind) {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    const label = kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓';
    if (!confirm(`确定将当前 ${label} 分支推送到远端 origin 吗？（ROOTFS 数据仓将自动包含 Git LFS 对象上传）`)) return;
    showToast(`正在推送 ${label} 到远端 origin...`);
    try {
      await api(`/api/profiles/${encodeURIComponent(pid)}/git-push`, {
        method: 'POST',
        body: { kind },
      });
      showToast(`${label} 已推送到远端 origin`);
      await loadWizardProfileDetail(pid);
    } catch (err) {
      if (confirm(`免密推送失败：\n${err.message}\n\n是否临时输入 HTTPS 凭据重试？（密码仅内存生效绝不保存）`)) {
        const gUser = prompt('请输入 Git 用户名（留空按个人偏好或 URL 默认）：', (state.user && state.user.preferences && state.user.preferences.git_push_user) || '');
        if (gUser === null) return;
        const gPass = prompt('请输入 Git 密码 / Token：');
        if (!gPass) return;
        try {
          await api(`/api/profiles/${encodeURIComponent(pid)}/git-push`, {
            method: 'POST',
            body: { kind, git_user: gUser.trim(), git_password: gPass },
          });
          showToast(`${label} 已通过凭据推送到远端 origin`);
          await loadWizardProfileDetail(pid);
        } catch (err2) {
          showToast(err2.message, 'err');
        }
      }
    }
  }
  $('btn-push-kernel').addEventListener('click', () => withBusyButton($('btn-push-kernel'), '推送中...', () => doGitPush('kernel')));
  $('btn-push-repo').addEventListener('click', () => withBusyButton($('btn-push-repo'), '推送中...', () => doGitPush('repo')));

  function openDirtyModal(kind) {
    if (!state.currentProfileDetail) return;
    const gi = kind === 'kernel' ? state.currentProfileDetail.kernel_git : state.currentProfileDetail.repo_git;
    if (!gi || !gi.dirty_count) return;
    $('gd-title').textContent = `${kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓'} 存在 ${gi.dirty_count} 项未提交改动`;
    $('gd-path').textContent = `仓库路径: ${gi.path}  |  当前分支: ${gi.branch}`;
    const lines = [...(gi.dirty_preview || [])];
    if (gi.dirty_count > lines.length) {
      lines.push(`... 共 ${gi.dirty_count} 项（仅展示前 ${lines.length} 项）`);
    }
    $('gd-list').textContent = lines.join('\n') || '(无)';
    $('git-dirty-modal').classList.remove('hidden');
  }
  $('wiz-kernel-dirty').addEventListener('click', () => openDirtyModal('kernel'));
  $('wiz-repo-dirty').addEventListener('click', () => openDirtyModal('repo'));
  $('gd-close').addEventListener('click', () => $('git-dirty-modal').classList.add('hidden'));

  let _newBranchKind = 'repo';
  function openNewBranchModal(kind) {
    if (!state.currentProfileDetail) return;
    _newBranchKind = kind;
    const gi = kind === 'kernel' ? state.currentProfileDetail.kernel_git : state.currentProfileDetail.repo_git;
    $('gb-title').textContent = `新建 ${kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓'} 分支`;
    const sel = $('gb-base-ref');
    const opts = [`<option value="">当前分支 HEAD (${escHtml((gi && gi.branch) || 'HEAD')})</option>`];
    for (const b of (gi && gi.local_branches) || []) {
      const dt = b.date ? ` · ${b.date}` : '';
      opts.push(`<option value="${escHtml(b.name)}">本地: ${escHtml(b.name)}${escHtml(dt)} @ ${escHtml(b.commit)}</option>`);
    }
    for (const r of (gi && gi.remote_only_branches) || []) {
      const dt = r.date ? ` · ${r.date}` : '';
      opts.push(`<option value="${escHtml(r.ref)}">远端: ${escHtml(r.ref)}${escHtml(dt)} @ ${escHtml(r.commit)}</option>`);
    }
    sel.innerHTML = opts.join('');
    $('gb-new-name').value = '';
    $('gb-error').classList.add('hidden');
    $('git-branch-modal').classList.remove('hidden');
    setTimeout(() => $('gb-new-name').focus(), 40);
  }
  $('btn-new-branch-kernel').addEventListener('click', () => openNewBranchModal('kernel'));
  $('btn-new-branch-repo').addEventListener('click', () => openNewBranchModal('repo'));
  $('gb-close').addEventListener('click', () => $('git-branch-modal').classList.add('hidden'));
  $('gb-cancel').addEventListener('click', () => $('git-branch-modal').classList.add('hidden'));
  $('gb-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const pid = $('wiz-profile').value;
    const errEl = $('gb-error');
    errEl.classList.add('hidden');
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/git-create-branch`, {
        method: 'POST',
        body: {
          kind: _newBranchKind,
          new_branch: $('gb-new-name').value.trim(),
          base_ref: $('gb-base-ref').value,
        },
      });
      $('git-branch-modal').classList.add('hidden');
      showToast(`已创建并切换到新分支: ${res.branch}`);
      await loadWizardProfileDetail(pid);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  function truncOpt(str, maxLen = 44) {
    const s = String(str || '').replace(/\s+/g, ' ').trim();
    if (s.length <= maxLen) return s;
    return `${s.slice(0, maxLen)}…`;
  }

  function renderSelectedGitRefPreview() {
    const box = $('wiz-git-ref-preview');
    if (!box) return;
    const sha = $('wiz-git-ref').value;
    const commits = state.repoGitLogCommits || [];
    const target = sha ? commits.find((c) => c.sha === sha) : commits[0];
    if (!target) {
      box.classList.add('hidden');
      box.textContent = '';
      return;
    }
    const dt = (target.date || '').slice(0, 16);
    const headTag = sha ? '' : '（当前 HEAD）';
    const fullMsg = target.message || target.subject || '(无提交说明)';
    box.innerHTML = `<div class="mono muted">${escHtml(target.short_sha)}${headTag} · ${escHtml(dt)} · ${escHtml(target.author_name || '')}</div><div class="mt-4" style="white-space:pre-wrap;word-break:break-word">${escHtml(fullMsg)}</div>`;
    box.classList.remove('hidden');
  }

  async function loadRepoGitLog(profileId) {
    const sel = $('wiz-git-ref');
    const prevVal = sel ? sel.value : '';
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(profileId)}/git-log?kind=repo&limit=30`);
      const commits = res.commits || [];
      state.repoGitLogCommits = commits;
      sel.innerHTML = '<option value="">当前分支最新提交 (HEAD)</option>' + commits.map((c) => {
        const dt = (c.date || '').slice(0, 10);
        const label = `${c.short_sha} · ${dt} · ${c.author_name} · ${truncOpt(c.subject, 40)}`;
        return `<option value="${escHtml(c.sha)}" title="${escHtml(c.message || c.subject || '')}">${escHtml(label)}</option>`;
      }).join('');
      if (prevVal && commits.some((c) => c.sha === prevVal)) {
        sel.value = prevVal;
      }
      renderSelectedGitRefPreview();
    } catch (_) {
      state.repoGitLogCommits = [];
      sel.innerHTML = '<option value="">当前分支最新提交 (HEAD)</option>';
      renderSelectedGitRefPreview();
    }
  }
  $('wiz-git-ref').addEventListener('change', () => {
    renderSelectedGitRefPreview();
    updateWizardStepSubtitles();
  });

  $('btn-view-commit-diff').addEventListener('click', async () => {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    const sha = $('wiz-git-ref').value || 'HEAD';
    try {
      const d = await api(`/api/profiles/${encodeURIComponent(pid)}/git-commit-diff?kind=repo&sha=${encodeURIComponent(sha)}`);
      $('cd-title').textContent = `提交 ${d.short_sha} 变更详情`;
      $('cd-meta').textContent = `SHA: ${d.sha} | 作者: ${d.author_name} <${d.author_email}> | 时间: ${d.date}`;
      $('cd-msg').textContent = d.message || '(无提交说明)';
      $('cd-stat').innerHTML = `共涉及 <strong>${d.total_files}</strong> 个文件：<span class="badge badge-success">+新增 ${d.added}</span> <span class="badge badge-info">~修改 ${d.modified}</span> <span class="badge badge-danger">-删除 ${d.deleted}</span> <span class="muted small">${escHtml(d.shortstat || '')}</span>`;
      const lines = (d.files || []).map((f) => `${f.status.padEnd(4)} ${f.path}`);
      if (d.total_files > (d.files || []).length) {
        lines.push(`... 共 ${d.total_files} 个文件（仅展示前 ${d.files.length} 项）`);
      }
      $('cd-files').textContent = lines.join('\n') || '(此提交无文件改动)';
      $('commit-diff-modal').classList.remove('hidden');
    } catch (err) {
      showToast(err.message, 'err');
    }
  });
  $('cd-close').addEventListener('click', () => $('commit-diff-modal').classList.add('hidden'));

  $('btn-edit-base-conf').addEventListener('click', () => {
    const bi = (state.currentProfileDetail && state.currentProfileDetail.base_info) || {};
    $('bc-image').value = bi.base_image || '';
    $('bc-label').value = bi.base_label || '';
    $('bc-sha256').value = bi.base_sha256 || '';
    $('bc-auto-commit').checked = true;
    $('bc-commit-msg').value = '';
    $('bc-commit-msg-wrap').classList.remove('hidden');
    $('bc-error').classList.add('hidden');
    $('base-conf-modal').classList.remove('hidden');
  });
  $('bc-auto-commit').addEventListener('change', () => {
    $('bc-commit-msg-wrap').classList.toggle('hidden', !$('bc-auto-commit').checked);
  });
  $('bc-close').addEventListener('click', () => $('base-conf-modal').classList.add('hidden'));
  $('bc-cancel').addEventListener('click', () => $('base-conf-modal').classList.add('hidden'));
  $('bc-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const pid = $('wiz-profile').value;
    const errEl = $('bc-error');
    errEl.classList.add('hidden');
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/base-conf`, {
        method: 'PUT',
        body: {
          base_image: $('bc-image').value.trim(),
          base_label: $('bc-label').value.trim(),
          base_sha256: $('bc-sha256').value.trim(),
          auto_commit: $('bc-auto-commit').checked,
          commit_msg: $('bc-commit-msg').value.trim(),
        },
      });
      $('base-conf-modal').classList.add('hidden');
      showToast(res.committed ? `已更新并提交 base.conf (${res.commit_sha})` : '已更新 base.conf 底座配置');
      await loadWizardProfileDetail(pid);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- Visual Branch .ko Configurator (Presets + SDK Scanner + Auto-Commit) ----
  const kcState = {
    profileId: '',
    mode: 'rules', // 'rules' | 'none'
    rules: [],
    scanned: [],
    presets: [],
  };

  function kcRenderRules() {
    const isNone = kcState.mode === 'none';
    $('kc-mode-badge').textContent = isNone ? 'NONE (显式跳过)' : `规则模式 (${kcState.rules.length} 条)`;
    $('kc-mode-badge').className = `badge ${isNone ? 'badge-warn' : 'badge-info'}`;
    $('kc-none-banner').classList.toggle('hidden', !isNone);
    const wrap = $('kc-rules-list');
    if (isNone) {
      wrap.innerHTML = '';
      return;
    }
    if (!kcState.rules.length) {
      wrap.innerHTML = '<div class="muted small" style="padding:10px;border:1px dashed var(--border);border-radius:7px">暂无规则，请点击上方预设、勾选 SDK 扫描结果，或点击“+ 手动添加一行”。</div>';
      return;
    }
    wrap.innerHTML = kcState.rules.map((r, idx) => `
      <div class="kc-rule-row" data-idx="${idx}">
        <input type="text" class="kc-src" value="${escHtml(r.src || '')}" placeholder="SDK 相对路径，例如 kernel/drivers/.../xxx.ko" />
        <input type="text" class="kc-dst" value="${escHtml(r.dst || '')}" placeholder="板端绝对路径，例如 /root/xxx.ko" />
        <button type="button" class="btn btn-danger btn-xs kc-del-row" data-idx="${idx}">删除</button>
      </div>`).join('');

    wrap.querySelectorAll('.kc-rule-row').forEach((row) => {
      const i = Number(row.dataset.idx);
      row.querySelector('.kc-src').addEventListener('input', (ev) => { kcState.rules[i].src = ev.target.value; });
      row.querySelector('.kc-dst').addEventListener('input', (ev) => { kcState.rules[i].dst = ev.target.value; });
      row.querySelector('.kc-del-row').addEventListener('click', () => {
        kcState.rules.splice(i, 1);
        kcRenderRules();
      });
    });
  }

  function kcRenderScanned() {
    const q = ($('kc-scan-filter').value || '').trim().toLowerCase();
    const list = kcState.scanned.filter((k) => !q || k.rel_path.toLowerCase().includes(q) || k.name.toLowerCase().includes(q));
    const wrap = $('kc-scanned-list');
    if (!list.length) {
      wrap.innerHTML = '<div class="muted small" style="padding:8px">未在当前 SDK kernel/drivers 下扫描到匹配的 .ko 文件（若内核尚未编译，可直接点上方预设或手动添加）。</div>';
      return;
    }
    wrap.innerHTML = list.map((k) => `
      <div class="kc-scan-row">
        <div style="min-width:0;flex:1">
          <div class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(k.rel_path)}">
            ${k.is_wireless ? '<span class="badge badge-info" style="margin-right:4px">WiFi</span>' : ''}${escHtml(k.rel_path)}
          </div>
          <div class="small muted">${formatBytes(k.size_bytes)} · ${escHtml(k.mtime)}</div>
        </div>
        <button type="button" class="btn btn-secondary btn-xs kc-pick-ko" data-src="${escHtml(k.rel_path)}" data-name="${escHtml(k.name)}">+ 添加</button>
      </div>`).join('');

    wrap.querySelectorAll('.kc-pick-ko').forEach((btn) => {
      btn.addEventListener('click', () => {
        const src = btn.dataset.src;
        const name = btn.dataset.name;
        const dstDir = $('kc-default-dst-dir').value || '/root/';
        kcState.mode = 'rules';
        if (!kcState.rules.some((r) => r.src === src)) {
          kcState.rules.push({ src, dst: `${dstDir}${name}` });
        }
        kcRenderRules();
      });
    });
  }

  async function openKoConfigModal() {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    kcState.profileId = pid;
    kcState.mode = 'rules';
    kcState.rules = [];
    kcState.scanned = [];
    kcState.presets = [];
    $('kc-error').classList.add('hidden');
    $('kc-scan-filter').value = '';
    $('kc-auto-commit').checked = true;
    $('kc-commit-msg').value = '';
    $('kc-commit-msg-wrap').classList.remove('hidden');
    $('kc-presets').innerHTML = '<div class="muted small">正在探测 SDK 与预设...</div>';
    $('kc-scanned-list').innerHTML = '<div class="muted small">正在扫描 SDK 已编译 .ko...</div>';
    $('kc-rules-list').innerHTML = '';
    $('ko-config-modal').classList.remove('hidden');

    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/sdk-ko-scan`);
      kcState.presets = res.presets || [];
      kcState.scanned = res.scanned_kos || [];
      $('kc-branch-badge').textContent = `repo: ${res.repo_branch || '-'} | kernel: ${res.kernel_branch || '-'}`;
      if (res.ko_conf_is_none) {
        kcState.mode = 'none';
        kcState.rules = [];
      } else {
        kcState.mode = 'rules';
        kcState.rules = (res.ko_conf_rules || []).map((r) => ({ src: r.src, dst: r.dst }));
      }

      const det = res.detected || null;
      const detBox = $('kc-detected-banner');
      if (det && det.recommended_preset_id) {
        const ev = det.evidence || {};
        const dc = ev.defconfig || {};
        const mo = ev.modules_order || {};
        const rc = ev.rc_local || {};
        const parts = [];
        if (dc.file) parts.push(`<div>• <strong>Kernel defconfig</strong> (<code>${escHtml(dc.file)}</code>): ${escHtml((dc.signals || []).join(', ') || '未检测到独立 WiFi =m')}</div>`);
        if (mo.detected) parts.push(`<div>• <strong>Kernel modules.order</strong>: ${escHtml((mo.modules || []).join(', ') || '无无线 .ko')}</div>`);
        if (rc.source) parts.push(`<div>• <strong>${escHtml(rc.source)}</strong>: ${escHtml((rc.insmods || []).join(', ') || '无 WiFi insmod')}</div>`);
        detBox.innerHTML = `
          <div class="inline-action" style="justify-content:space-between;flex-wrap:wrap;gap:6px">
            <div><strong>★ 当前分支自动识别：${escHtml(det.recommended_name)}</strong> <span class="badge ${det.confidence === 'conflict' ? 'badge-danger' : 'badge-success'}">${escHtml((det.agree_sources || []).join(' + ') || det.confidence)}</span></div>
          </div>
          <div class="small muted mt-4">${parts.join('')}</div>
          ${det.stale_build_warning ? `<div class="small mt-4" style="color:#fbbf24">⚠ ${escHtml(det.stale_build_warning)}</div>` : ''}
          ${det.mismatch_warning ? `<div class="small mt-4" style="color:#f87171">⚠ ${escHtml(det.mismatch_warning)}</div>` : ''}
        `;
        detBox.classList.remove('hidden');
      } else {
        detBox.classList.add('hidden');
      }

      $('kc-presets').innerHTML = kcState.presets.map((pr) => {
        let badgeHtml = '<span class="badge badge-neutral">跳过模式</span>';
        if (pr.mode !== 'none') {
          if (pr.available_count === pr.total_count && pr.total_count > 0) {
            badgeHtml = `<span class="badge badge-success">SDK 已有 ${pr.available_count}/${pr.total_count}</span>`;
          } else if (pr.available_count > 0) {
            badgeHtml = `<span class="badge badge-warn">SDK 部分 ${pr.available_count}/${pr.total_count}</span>`;
          } else {
            badgeHtml = `<span class="badge badge-neutral">待编译 0/${pr.total_count}</span>`;
          }
        }
        const matchTag = pr.detected_match ? '<span class="badge badge-success">★ 识别命中</span>' : '';
        return `
          <button type="button" class="kc-preset-card ${pr.detected_match ? 'detected' : ''}" data-pid="${escHtml(pr.id)}">
            <div class="kc-preset-top">
              <strong class="small">${escHtml(pr.name)}</strong>
              <div class="inline-action" style="gap:4px">${matchTag}${badgeHtml}</div>
            </div>
            <div class="small muted">${escHtml(pr.desc)}</div>
          </button>`;
      }).join('');

      $('kc-presets').querySelectorAll('.kc-preset-card').forEach((btn) => {
        btn.addEventListener('click', () => {
          const pr = kcState.presets.find((x) => x.id === btn.dataset.pid);
          if (!pr) return;
          kcState.mode = pr.mode;
          kcState.rules = (pr.rules || []).map((r) => ({ src: r.src, dst: r.dst }));
          $('kc-commit-msg').value = pr.mode === 'none'
            ? 'chore(ko): 配置当前分支无独立 .ko 模块 (NONE)'
            : `chore(ko): 应用 ${pr.name} 同步规则`;
          kcRenderRules();
        });
      });

      kcRenderScanned();
      kcRenderRules();
    } catch (err) {
      $('kc-error').textContent = err.message;
      $('kc-error').classList.remove('hidden');
    }
  }

  window._openKoConfigModal = openKoConfigModal;
  window._applyDetectedKo = async () => {
    const pid = $('wiz-profile').value;
    const det = state.currentProfileDetail && state.currentProfileDetail.ko_detected;
    if (!pid || !det || !det.recommended_preset_id) return;
    const rulesDesc = det.recommended_mode === 'none'
      ? 'NONE（无独立 .ko，跳过同步）'
      : (det.recommended_rules || []).map((r) => `  • ${r.src} → ${r.dst}`).join('\n');
    if (!confirm(`确定按自动识别结果写入并独立提交当前分支 ko_sync.conf 吗？\n\n识别驱动：${det.recommended_name}\n规则：\n${rulesDesc}`)) return;
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/ko-sync-conf`, {
        method: 'POST',
        body: {
          mode: det.recommended_mode,
          rules: det.recommended_rules || [],
          auto_commit: true,
          commit_msg: det.recommended_mode === 'none'
            ? 'chore(ko): 自动识别并配置当前分支无独立 .ko (NONE)'
            : `chore(ko): 自动识别并配置 ${det.recommended_name}`,
        },
      });
      showToast(res.committed ? `已写入并提交 ko_sync.conf (${res.commit_sha})` : '已写入 ko_sync.conf（内容无新变更）');
      await loadWizardProfileDetail(pid);
    } catch (err) {
      showToast(err.message, 'err');
    }
  };
  $('btn-ko-warn-config').addEventListener('click', openKoConfigModal);
  $('kc-close').addEventListener('click', () => $('ko-config-modal').classList.add('hidden'));
  $('kc-cancel').addEventListener('click', () => $('ko-config-modal').classList.add('hidden'));
  $('kc-scan-filter').addEventListener('input', kcRenderScanned);
  $('kc-auto-commit').addEventListener('change', () => {
    $('kc-commit-msg-wrap').classList.toggle('hidden', !$('kc-auto-commit').checked);
  });
  $('kc-add-row').addEventListener('click', () => {
    kcState.mode = 'rules';
    kcState.rules.push({ src: '', dst: '/root/' });
    kcRenderRules();
  });
  $('kc-save').addEventListener('click', async () => {
    const errEl = $('kc-error');
    errEl.classList.add('hidden');
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(kcState.profileId)}/ko-sync-conf`, {
        method: 'POST',
        body: {
          mode: kcState.mode,
          rules: kcState.rules,
          auto_commit: $('kc-auto-commit').checked,
          commit_msg: $('kc-commit-msg').value.trim(),
        },
      });
      $('ko-config-modal').classList.add('hidden');
      showToast(res.committed ? `已保存并独立提交 ko_sync.conf (${res.commit_sha})` : '已保存 ko_sync.conf');
      await loadWizardProfileDetail(kcState.profileId);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- Branch Base Manager (Inspect all branches' base status & Init Base from Commit) ----
  let _baseBadgeSeq = 0;
  async function loadBaseBranchSummaryBadge(profileId) {
    const seq = ++_baseBadgeSeq;
    const badge = $('wiz-uninit-branches-badge');
    badge.classList.add('hidden');
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(profileId)}/base-branches`);
      if (seq !== _baseBadgeSeq) return;
      if (res.without_base > 0) {
        badge.textContent = `${res.without_base}/${res.total} 分支未建底座`;
        badge.className = 'badge badge-warn';
      } else if (res.total > 0) {
        badge.textContent = `全部 ${res.total} 分支已建底座`;
        badge.className = 'badge badge-success';
      }
    } catch (_) {
      // ignore badge fetch errors
    }
  }

  $('btn-pull-base-lfs').addEventListener('click', () => withBusyButton($('btn-pull-base-lfs'), '拉取 LFS 中...', async () => {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    showToast('正在按需拉取当前分支底座 Git LFS 真实文件...');
    try {
      await api(`/api/profiles/${encodeURIComponent(pid)}/base-lfs-pull`, { method: 'POST', body: {} });
      showToast('底座 LFS 文件已拉取就绪');
      await loadWizardProfileDetail(pid);
    } catch (err) {
      if (confirm(`免密拉取底座 LFS 失败：\n${err.message}\n\n是否临时输入 HTTPS 凭据重试？（密码仅内存生效绝不保存）`)) {
        const gUser = prompt('请输入 Git 用户名（留空按个人偏好或 URL 默认）：', (state.user && state.user.preferences && state.user.preferences.git_push_user) || '');
        if (gUser === null) return;
        const gPass = prompt('请输入 Git 密码 / Token：');
        if (!gPass) return;
        try {
          await api(`/api/profiles/${encodeURIComponent(pid)}/base-lfs-pull`, {
            method: 'POST',
            body: { git_user: gUser.trim(), git_password: gPass },
          });
          showToast('底座 LFS 文件已拉取就绪');
          await loadWizardProfileDetail(pid);
        } catch (err2) {
          showToast(err2.message, 'err');
        }
      }
    }
  }));

  const bmState = {
    profileId: '',
    data: null,
    filter: 'all',
    search: '',
    sourceMode: 'commit', // 'commit' | 'local'
    selectedBranch: null,
    commits: [],
    selectedCommit: null,
    selectedFile: '',
    commitSeq: 0,
  };

  function bmSetSourceMode(mode) {
    bmState.sourceMode = mode;
    document.querySelectorAll('.bm-src-tab').forEach((t) => t.classList.toggle('active', t.dataset.srcmode === mode));
    $('bm-commit-panel').classList.toggle('hidden', mode !== 'commit');
    $('bm-local-panel').classList.toggle('hidden', mode !== 'local');
    $('bm-remove-old-wrap').classList.toggle('hidden', mode !== 'commit');
    if (mode === 'local') {
      const lf = $('bm-local-file').value.trim();
      if (lf && bmState.selectedBranch) {
        const bn = lf.split('/').pop();
        $('bm-base-label').value = `${bmState.selectedBranch.name} @ local (${bn})`;
        $('bm-commit-msg').value = `chore(base): 导入本地镜像 ${bn} 建立分支底座`;
      }
    } else if (bmState.selectedCommit && bmState.selectedFile) {
      bmApplySelectedCommitAndFile(bmState.selectedCommit, bmState.selectedFile);
    }
    bmUpdateCredVisibility();
    bmUpdateFooterAndSubmit();
  }

  function bmComputeCredRequirement() {
    const autoPush = $('bm-auto-push').checked;
    let needsLfsFetch = false;
    if (bmState.sourceMode === 'commit' && bmState.selectedCommit && bmState.selectedFile) {
      const cand = (bmState.selectedCommit.candidates || []).find((c) => c.path === bmState.selectedFile);
      if (cand && cand.is_lfs && !cand.cached_locally) {
        needsLfsFetch = true;
      }
    }
    const hasSavedCred = Boolean(state.user && state.user.has_git_http_password);
    const remoteNeedsHttpAuth = Boolean(bmState.data && bmState.data.remote_is_http && !bmState.data.has_credential_helper && !hasSavedCred);
    return { autoPush, needsLfsFetch, hasSavedCred, show: autoPush || needsLfsFetch, mustPass: (autoPush || needsLfsFetch) && remoteNeedsHttpAuth };
  }

  function bmUpdateCredVisibility() {
    const req = bmComputeCredRequirement();
    const box = $('bm-cred-box');
    if (!box) return;
    box.classList.toggle('hidden', !req.show);
    box.style.borderColor = req.mustPass ? 'var(--warn)' : '';
    if (req.show) {
      const reasons = [];
      if (req.needsLfsFetch) reasons.push('该提交的 LFS 源文件未缓存在本地，需从远端拉取');
      if (req.autoPush) reasons.push('已勾选自动推送');
      const isRewrittenSsh = Boolean(bmState.data && bmState.data.remote_rewritten_http);
      if (req.hasSavedCred) {
        const modeNote = isRewrittenSsh
          ? '后台将临时改道 Gitea HTTP 并自动使用个人已保存的 Access Token（不修改磁盘 SSH 配置）'
          : '已绑定个人 Git / Gitea 凭据，下方留空即可自动使用';
        $('bm-cred-hint').textContent = `✓ ${reasons.join('，')}；${modeNote}：`;
        $('bm-git-pass').placeholder = '留空自动使用个人已保存 Token / 密码';
      } else {
        const remoteDesc = isRewrittenSsh
          ? '远端为 Gitea SSH 仓库，后台将临时改道 HTTP 鉴权，请填写 Git 密码 / Gitea Access Token（推荐仅勾选 repository 权限，并在个人设置保存）'
          : '远端为 HTTP 仓库且未配置免密凭据，请填写 Git 密码 / Gitea Access Token（或在个人设置中保存）';
        $('bm-cred-hint').textContent = req.mustPass
          ? `⚠ ${reasons.join('，')}；${remoteDesc}：`
          : `${reasons.join('，')}；如需认证请填写 Git 密码 / Gitea Access Token：`;
        $('bm-git-pass').placeholder = req.mustPass ? '必填：Git 密码 / Gitea Access Token' : '免密仓库可留空';
      }
    }
  }

  function bmUpdateFooterAndSubmit() {
    const btn = $('bm-submit');
    const hint = $('bm-footer-hint');
    const author = state.user && state.user.git_name && state.user.git_email
      ? `${state.user.git_name} <${state.user.git_email}>`
      : '未配置 Git 身份';
    if (!bmState.selectedBranch) {
      btn.disabled = true;
      hint.textContent = `提交身份: ${author} · 请先在左侧选择目标分支`;
      return;
    }
    if (bmState.selectedBranch.needs_pull_base) {
      btn.disabled = true;
      hint.textContent = `远端 origin/${bmState.selectedBranch.name} 已存在团队底座，请先返回向导点击「拉取」直接复用，禁止重复新建`;
      return;
    }
    if (bmState.data && bmState.data.dirty_count > 0) {
      btn.disabled = true;
      hint.textContent = `数据仓存在 ${bmState.data.dirty_count} 项未提交改动，请先清理工作区再建立底座`;
      return;
    }
    if (bmState.sourceMode === 'local') {
      const lf = $('bm-local-file').value.trim();
      if (!lf) {
        btn.disabled = true;
        hint.textContent = `提交身份: ${author} · 请先选择宿主机本地镜像/归档文件`;
        return;
      }
      btn.disabled = false;
      hint.textContent = `提交身份: ${author} · 目标: ${bmState.selectedBranch.name} ← 本地文件 ${lf.split('/').pop()}`;
      return;
    }
    if (!bmState.selectedCommit || !bmState.selectedFile) {
      btn.disabled = true;
      hint.textContent = `提交身份: ${author} · 请选择包含可用镜像/归档的提交，或切到“从宿主机本地文件导入”`;
      return;
    }
    btn.disabled = false;
    hint.textContent = `提交身份: ${author} · 目标: ${bmState.selectedBranch.name} ← ${bmState.selectedCommit.short_sha}:${bmState.selectedFile}`;
  }

  function bmRenderBranchList() {
    const listEl = $('bm-branch-list');
    const branches = (bmState.data && bmState.data.branches) || [];
    const q = (bmState.search || '').trim().toLowerCase();
    const filtered = branches.filter((b) => {
      if (bmState.filter === 'without' && b.has_base) return false;
      if (bmState.filter === 'with' && !b.has_base) return false;
      if (q && !b.name.toLowerCase().includes(q) && !(b.subject || '').toLowerCase().includes(q)) return false;
      return true;
    });

    if (!filtered.length) {
      listEl.innerHTML = '<div class="muted small" style="padding:14px;text-align:center">当前筛选条件下没有匹配的分支。</div>';
      return;
    }

    listEl.innerHTML = filtered.map((b) => {
      const isAct = bmState.selectedBranch && bmState.selectedBranch.name === b.name;
      const statusBadge = b.needs_pull_base
        ? '<span class="badge badge-info">远端已建 · 待拉取</span>'
        : (b.has_base
          ? '<span class="badge badge-success">已建底座</span>'
          : '<span class="badge badge-warn">未建底座</span>');
      const curTag = b.is_current ? '<span class="badge badge-info">当前</span>' : '';
      const locTag = b.has_local ? '' : '<span class="badge badge-neutral">仅远端</span>';
      const subLine = b.has_base
        ? `BASE_IMAGE: ${b.base_image}`
        : (b.candidate_files && b.candidate_files.length
          ? `发现归档: ${b.candidate_files[0]}`
          : '分支最新提交未发现直接归档（可查看历史提交）');
      return `
        <div class="bm-branch-item ${isAct ? 'active' : ''}" data-branch="${escHtml(b.name)}">
          <div class="bm-branch-top">
            <span class="bm-branch-name" title="${escHtml(b.name)}">${escHtml(b.name)}</span>
            ${statusBadge}
          </div>
          <div class="inline-action" style="gap:4px;flex-wrap:wrap">
            ${curTag}${locTag}
            <span class="small mono muted">${escHtml(b.commit)} · ${escHtml(b.date)}</span>
          </div>
          <div class="small muted mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(subLine)}">${escHtml(subLine)}</div>
        </div>`;
    }).join('');

    listEl.querySelectorAll('.bm-branch-item').forEach((el) => {
      el.addEventListener('click', () => {
        const b = branches.find((x) => x.name === el.dataset.branch);
        if (b) bmSelectBranch(b);
      });
    });
  }

  function bmApplySelectedCommitAndFile(commit, filePath) {
    bmState.selectedCommit = commit;
    bmState.selectedFile = filePath || '';
    const branch = bmState.selectedBranch;
    const baseName = filePath ? filePath.split('/').pop() : '';
    if (branch && commit && filePath) {
      $('bm-base-label').value = `${branch.name} @ ${commit.short_sha} (${baseName})`;
      $('bm-commit-msg').value = `chore(base): 基于 ${commit.short_sha} (${baseName}) 建立分支底座`;
      const lower = baseName.toLowerCase();
      $('bm-remove-old').checked = lower.endsWith('.7z') || lower.endsWith('.zst');
    }
    bmRenderCommitsList();
    bmUpdateCredVisibility();
    bmUpdateFooterAndSubmit();
  }

  function bmRenderCommitsList() {
    const wrap = $('bm-commits-list');
    const commits = bmState.commits || [];
    if (!commits.length) {
      wrap.innerHTML = '<div class="muted small" style="padding:12px">该分支暂无提交记录。</div>';
      $('bm-multi-file-wrap').classList.add('hidden');
      return;
    }

    wrap.innerHTML = commits.map((c) => {
      const cands = c.candidates || [];
      const selectable = cands.length > 0;
      const isAct = bmState.selectedCommit && bmState.selectedCommit.sha === c.sha;
      const dt = (c.date || '').slice(0, 16);
      const chips = selectable
        ? cands.map((f) => {
            const szText = f.size_bytes > 0 ? formatBytes(f.size_bytes) : '未知大小';
            const lfsChip = f.is_lfs
              ? (f.cached_locally
                ? `<span class="badge badge-success">LFS ${szText} · 已缓存</span>`
                : `<span class="badge badge-warn">LFS ${szText} · 需拉取</span>`)
              : `<span class="badge badge-neutral">普通文件 ${szText}</span>`;
            return `<span class="mono small">${escHtml(f.path)}</span> ${lfsChip}`;
          }).join(' ')
        : '<span class="small muted">该提交不含可用 .7z / .img / .ext4 根文件系统归档</span>';
      const baseTag = c.has_base_conf ? '<span class="badge badge-info">已有 base.conf</span>' : '';
      return `
        <div class="bm-commit-item ${selectable ? '' : 'disabled'} ${isAct ? 'active' : ''}" data-sha="${escHtml(c.sha)}">
          <div class="bm-commit-top">
            <div class="inline-action" style="gap:6px;min-width:0">
              <strong class="mono">${escHtml(c.short_sha)}</strong>
              <span class="small muted">${escHtml(dt)} · ${escHtml(c.author_name)}</span>
              ${baseTag}
            </div>
          </div>
          <div class="small" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(c.subject)}">${escHtml(c.subject)}</div>
          <div class="bm-cand-chips">${chips}</div>
        </div>`;
    }).join('');

    wrap.querySelectorAll('.bm-commit-item:not(.disabled)').forEach((el) => {
      el.addEventListener('click', () => {
        const c = commits.find((x) => x.sha === el.dataset.sha);
        if (!c || !c.candidates || !c.candidates.length) return;
        bmApplySelectedCommitAndFile(c, c.candidates[0].path);
      });
    });

    // Multi-file selector if selected commit has >1 candidate
    const multiWrap = $('bm-multi-file-wrap');
    const selFile = $('bm-source-file');
    if (bmState.selectedCommit && (bmState.selectedCommit.candidates || []).length > 1) {
      selFile.innerHTML = bmState.selectedCommit.candidates.map((f) => {
        const tag = f.is_lfs ? (f.cached_locally ? 'LFS 已缓存' : 'LFS 需拉取') : '普通文件';
        return `<option value="${escHtml(f.path)}">${escHtml(f.path)} (${formatBytes(f.size_bytes)} · ${tag})</option>`;
      }).join('');
      selFile.value = bmState.selectedFile;
      multiWrap.classList.remove('hidden');
    } else {
      multiWrap.classList.add('hidden');
    }
  }

  $('bm-source-file').addEventListener('change', () => {
    if (bmState.selectedCommit) {
      bmApplySelectedCommitAndFile(bmState.selectedCommit, $('bm-source-file').value);
    }
  });
  $('bm-auto-push').addEventListener('change', bmUpdateCredVisibility);

  async function bmSelectBranch(branch) {
    bmState.selectedBranch = branch;
    bmState.selectedCommit = null;
    bmState.selectedFile = '';
    bmState.commits = [];
    bmRenderBranchList();

    $('bm-empty-right').classList.add('hidden');
    $('bm-right-content').classList.remove('hidden');
    $('bm-error').classList.add('hidden');
    $('bm-sel-branch').textContent = branch.name;
    const stEl = $('bm-sel-status');
    if (branch.needs_pull_base) {
      stEl.textContent = '远端已建底座 · 待拉取';
      stEl.className = 'badge badge-info';
      const byInfo = branch.remote_base_author ? `（由 ${branch.remote_base_author}${branch.remote_base_date ? ` 于 ${branch.remote_base_date}` : ''} 建立）` : '';
      $('bm-sel-base-note').textContent = `远端 origin/${branch.name} 已存在底座: ${branch.base_image}${byInfo} — 为防止多人重复建出不同底座导致差异分叉，请先返回向导点击 ROOTFS 仓库「拉取」直接复用！`;
    } else if (branch.has_base) {
      stEl.textContent = '已建底座';
      stEl.className = 'badge badge-success';
      $('bm-sel-base-note').textContent = `当前底座: ${branch.base_image}${branch.base_label ? ` (${branch.base_label})` : ''} — 重新选择提交将生成新的独立提交覆盖 base.conf。`;
    } else {
      stEl.textContent = '未建底座';
      stEl.className = 'badge badge-warn';
      $('bm-sel-base-note').textContent = '该分支尚未建立底座，请在下方任选一个包含根文件系统镜像/归档的历史提交，程序将自动完成解压、LFS 规范化与独立提交。';
    }
    const dirty = bmState.data ? bmState.data.dirty_count : 0;
    $('bm-dirty-warn').classList.toggle('hidden', dirty <= 0);
    if (dirty > 0) {
      $('bm-dirty-warn').textContent = `数据仓工作区有 ${dirty} 项未提交改动`;
    }

    $('bm-commits-list').innerHTML = '<div class="muted small" style="padding:12px">正在扫描该分支历史提交与 LFS 镜像信息...</div>';
    bmUpdateFooterAndSubmit();

    const seq = ++bmState.commitSeq;
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(bmState.profileId)}/base-commits?ref=${encodeURIComponent(branch.ref)}&limit=40`);
      if (seq !== bmState.commitSeq) return;
      bmState.commits = res.commits || [];
      const firstValid = bmState.commits.find((c) => c.candidates && c.candidates.length > 0);
      if (firstValid) {
        bmApplySelectedCommitAndFile(firstValid, firstValid.candidates[0].path);
      } else {
        bmRenderCommitsList();
        bmUpdateCredVisibility();
        bmUpdateFooterAndSubmit();
      }
    } catch (err) {
      if (seq !== bmState.commitSeq) return;
      $('bm-commits-list').innerHTML = `<div class="alert alert-danger small">${escHtml(err.message)}</div>`;
      bmUpdateFooterAndSubmit();
    }
  }

  async function openBaseManagerModal() {
    const pid = $('wiz-profile').value;
    if (!pid) return;
    bmState.profileId = pid;
    bmState.data = null;
    bmState.selectedBranch = null;
    bmState.selectedCommit = null;
    bmState.selectedFile = '';
    bmState.commits = [];
    bmState.filter = 'all';
    bmState.search = '';
    bmState.sourceMode = 'commit';
    $('bm-branch-search').value = '';
    $('bm-local-file').value = '';
    $('bm-git-user').value = (state.user && state.user.preferences && state.user.preferences.git_push_user) || '';
    $('bm-git-pass').value = '';
    $('bm-compress-zst').checked = true;
    $('bm-auto-push').checked = false;
    $('bm-error').classList.add('hidden');
    $('bm-lfs-cache-badge').classList.add('hidden');
    bmSetSourceMode('commit');
    document.querySelectorAll('.bm-tab').forEach((t) => t.classList.toggle('active', t.dataset.filter === 'all'));
    $('bm-summary-badges').textContent = '正在扫描所有分支...';
    $('bm-repo-path').textContent = '';
    $('bm-branch-list').innerHTML = '<div class="muted small" style="padding:14px">正在读取仓库所有分支的底座状态...</div>';
    $('bm-empty-right').classList.remove('hidden');
    $('bm-right-content').classList.add('hidden');
    bmUpdateFooterAndSubmit();
    $('base-manager-modal').classList.remove('hidden');

    try {
      const res = await api(`/api/profiles/${encodeURIComponent(pid)}/base-branches`);
      bmState.data = res;
      if (!$('bm-git-user').value && res.remote_user) {
        $('bm-git-user').value = res.remote_user;
      }
      $('bm-repo-path').textContent = `ROOTFS 数据仓: ${res.repo_dir}（当前分支: ${res.current_branch}）`;
      $('bm-summary-badges').innerHTML =
        `共 <strong>${res.total}</strong> 个分支 · <span class="badge badge-success">已建底座 ${res.with_base}</span> <span class="badge badge-warn">未建底座 ${res.without_base}</span>`;
      if (res.lfs_cache) {
        const cb = $('bm-lfs-cache-badge');
        cb.textContent = `本地 LFS 缓存: ${formatBytes(res.lfs_cache.total_bytes)} (${res.lfs_cache.object_count} 对象)`;
        cb.classList.remove('hidden');
      }
      const tabs = document.querySelectorAll('.bm-tab');
      tabs.forEach((t) => {
        if (t.dataset.filter === 'all') t.textContent = `全部 (${res.total})`;
        if (t.dataset.filter === 'without') t.textContent = `未建底座 (${res.without_base})`;
        if (t.dataset.filter === 'with') t.textContent = `已建底座 (${res.with_base})`;
      });
      bmRenderBranchList();
      const firstUninit = (res.branches || []).find((b) => !b.has_base);
      const defaultBranch = firstUninit || (res.branches || [])[0];
      if (defaultBranch) {
        bmSelectBranch(defaultBranch);
      }
    } catch (err) {
      $('bm-branch-list').innerHTML = `<div class="alert alert-danger small">${escHtml(err.message)}</div>`;
    }
  }

  $('btn-open-base-manager').addEventListener('click', openBaseManagerModal);
  $('bm-close').addEventListener('click', () => $('base-manager-modal').classList.add('hidden'));
  $('bm-cancel').addEventListener('click', () => $('base-manager-modal').classList.add('hidden'));

  document.querySelectorAll('.bm-tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      bmState.filter = tab.dataset.filter;
      document.querySelectorAll('.bm-tab').forEach((t) => t.classList.toggle('active', t === tab));
      bmRenderBranchList();
    });
  });
  $('bm-branch-search').addEventListener('input', () => {
    bmState.search = $('bm-branch-search').value;
    bmRenderBranchList();
  });

  $('bm-fetch-btn').addEventListener('click', () => withBusyButton($('bm-fetch-btn'), '拉取中...', async () => {
    if (!bmState.profileId) return;
    await doGitFetch('repo');
    await openBaseManagerModal();
  }));

  $('bm-lfs-prune-btn').addEventListener('click', () => withBusyButton($('bm-lfs-prune-btn'), '清理中...', async () => {
    if (!bmState.profileId) return;
    if (!confirm('确定执行 git lfs prune 清理旧缓存吗？\n（仅清理已推送到远端且不再被当前 HEAD 引用的旧 LFS 缓存对象，安全无损）')) return;
    try {
      const res = await api(`/api/profiles/${encodeURIComponent(bmState.profileId)}/lfs-prune`, { method: 'POST', body: {} });
      showToast(`LFS 缓存清理完成，释放 ${formatBytes(res.freed_bytes)}（剩余 ${formatBytes(res.after.total_bytes)}）`);
      await openBaseManagerModal();
    } catch (err) {
      showToast(err.message, 'err');
    }
  }));

  document.querySelectorAll('.bm-src-tab').forEach((tab) => {
    tab.addEventListener('click', () => bmSetSourceMode(tab.dataset.srcmode));
  });
  $('bm-local-file').addEventListener('input', () => {
    const lf = $('bm-local-file').value.trim();
    if (lf && bmState.selectedBranch && bmState.sourceMode === 'local') {
      const bn = lf.split('/').pop();
      $('bm-base-label').value = `${bmState.selectedBranch.name} @ local (${bn})`;
      $('bm-commit-msg').value = `chore(base): 导入本地镜像 ${bn} 建立分支底座`;
    }
    bmUpdateFooterAndSubmit();
  });
  $('bm-local-file').addEventListener('change', () => {
    $('bm-local-file').dispatchEvent(new Event('input'));
  });

  $('bm-submit').addEventListener('click', async () => {
    const errEl = $('bm-error');
    errEl.classList.add('hidden');
    if (!bmState.selectedBranch) {
      errEl.textContent = '请先在左侧选择目标分支。';
      errEl.classList.remove('hidden');
      return;
    }
    const branch = bmState.selectedBranch.name;
    const mode = bmState.sourceMode;
    const localFile = $('bm-local-file').value.trim();
    if (mode === 'local') {
      if (!localFile) {
        errEl.textContent = '请先选择宿主机本地镜像或归档文件。';
        errEl.classList.remove('hidden');
        return;
      }
    } else if (!bmState.selectedCommit || !bmState.selectedFile) {
      errEl.textContent = '请先选择包含有效镜像/归档的历史提交，或切换到“从宿主机本地文件导入”。';
      errEl.classList.remove('hidden');
      return;
    }
    const commitMsg = $('bm-commit-msg').value.trim();
    if (!commitMsg) {
      errEl.textContent = '请填写独立提交说明。';
      errEl.classList.remove('hidden');
      return;
    }
    const autoPush = $('bm-auto-push').checked;
    const credReq = bmComputeCredRequirement();
    if (credReq.mustPass && !$('bm-git-pass').value) {
      errEl.textContent = '该提交的 LFS 源文件需从远端 HTTP 仓库拉取（且本机未保存免密凭据），请先在上方填写 Git 密码后再启动。';
      errEl.classList.remove('hidden');
      $('bm-cred-box').scrollIntoView({ behavior: 'smooth', block: 'center' });
      $('bm-git-pass').focus();
      return;
    }
    const srcDesc = mode === 'local'
      ? `宿主机本地文件 (${localFile})`
      : `${bmState.selectedCommit.short_sha} (${bmState.selectedFile})`;
    const confirmLines = [
      `即将为分支 "${branch}" 建立底座并生成独立 Git 提交：`,
      `• 来源: ${srcDesc}`,
      `• 自动处理: ${mode === 'local' ? '读取本地文件' : '按需拉取 LFS'} → 解压校验 ext4 → 存入 base/ → 写 base.conf & .gitattributes`,
      mode === 'commit' ? `• 移除旧归档: ${$('bm-remove-old').checked ? '是（历史提交仍完整保留）' : '否（保留原文件）'}` : null,
      `• 自动推送远端: ${autoPush ? '是（含 Git LFS 上传）' : '否（仅提交到本地分支）'}`,
      ``,
      `确定立即启动后台任务吗？`,
    ].filter((x) => x !== null);
    if (!confirm(confirmLines.join('\n'))) return;

    $('bm-submit').disabled = true;
    try {
      const reqBody = {
        branch,
        source_mode: mode,
        base_label: $('bm-base-label').value.trim(),
        commit_msg: commitMsg,
        compress_zst: $('bm-compress-zst').checked,
        auto_push: autoPush,
        git_user: $('bm-git-user').value.trim(),
        git_password: $('bm-git-pass').value,
      };
      if (mode === 'local') {
        reqBody.local_file = localFile;
      } else {
        reqBody.commit_sha = bmState.selectedCommit.sha;
        reqBody.source_file = bmState.selectedFile;
        reqBody.remove_old_archive = $('bm-remove-old').checked;
      }
      const res = await api(`/api/profiles/${encodeURIComponent(bmState.profileId)}/init-base`, {
        method: 'POST',
        body: reqBody,
      });
      $('bm-git-pass').value = '';
      $('base-manager-modal').classList.add('hidden');
      showToast(`已启动建底座任务 #${res.job.id} (${branch})`);
      switchView('jobs', { jobId: res.job.id });
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
      bmUpdateFooterAndSubmit();
    }
  });

  $('btn-test-board').addEventListener('click', () => withBusyButton($('btn-test-board'), '探测中...', async () => {
    const pid = $('wiz-profile').value || 'default';
    const conn = resolveBoardTarget();
    const out = $('wiz-board-test-result');
    if (!conn.host) { out.textContent = '请先填写开发板 IP 地址'; return; }
    out.textContent = `正在探测 ${conn.host} SSH 连通性...`;
    try {
      const r = await api(`/api/profiles/${encodeURIComponent(pid)}/test-board`, {
        method: 'POST',
        body: {
          board_host: conn.host,
          board_password: conn.password,
          board_cred_preset_id: conn.presetId,
        },
      });
      out.textContent = `✓ 连通正常: ${r.hostname} | 内核 ${r.kernel} | ${r.os} | 根分区 ${r.root_df}${r.locked ? ' [⚠ 已被并发任务锁定]' : ''}`;
    } catch (err) {
      out.textContent = `✗ ${err.message}`;
    }
  }));

  async function submitBuild(dryRun) {
    const errEl = $('wiz-error');
    errEl.classList.add('hidden');
    const conn = resolveBoardTarget();
    const payload = {
      profile_id: $('wiz-profile').value,
      mode: state.wizardMode,
      dry_run: dryRun,
      board_host: conn.host,
      board_password: conn.password,
      board_cred_preset_id: conn.presetId,
      board_img: $('wiz-board-img').value.trim(),
      git_ref: $('wiz-git-ref').value,
      output_path: $('wiz-output-path').value.trim(),
      build_uboot: $('wiz-build-uboot').checked,
      build_kernel: $('wiz-build-kernel').checked,
      build_kernel_multidtb: $('wiz-build-kernel-multidtb').checked,
      sync_ko: $('wiz-sync-ko').checked,
      force_no_ko: $('wiz-force-no-ko').checked,
      skip_firmware: !$('wiz-build-firmware').checked,
      skip_updateimg: !$('wiz-build-updateimg').checked,
      backup_existing: $('wiz-backup-existing').checked,
      archive_update: $('wiz-archive-update').checked,
      archive_rootfs: $('wiz-archive-rootfs').checked,
      nm_policy: $('wiz-nm-policy').value,
      trash_policy: $('wiz-trash-policy').value,
      no_extract: $('wiz-no-extract').checked,
      no_commit: $('wiz-no-commit').checked,
      fast_extract: $('wiz-fast-extract').checked,
      auto_push: $('wiz-auto-push').checked,
      git_author_name: $('wiz-git-name').value.trim(),
      git_author_email: $('wiz-git-email').value.trim(),
      git_push_user: $('wiz-git-push-user').value.trim() || $('wiz-lfs-user').value.trim(),
      git_push_password: $('wiz-git-push-pass').value || $('wiz-lfs-pass').value,
      commit_msg: $('wiz-commit-msg').value.trim(),
    };

    try {
      const res = await api('/api/jobs', { method: 'POST', body: payload });
      // Clear ephemeral passwords immediately
      $('wiz-board-pass').value = '';
      $('wiz-git-push-pass').value = '';
      $('wiz-lfs-pass').value = '';
      showToast(dryRun ? '已启动只读预检任务' : '已启动正式构建发布任务');
      switchView('jobs');
      await loadJobs();
      selectJob(res.job.id);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  }

  $('wiz-build-kernel').addEventListener('change', () => {
    if ($('wiz-build-kernel').checked) {
      $('wiz-build-kernel-multidtb').checked = false;
    }
  });
  $('wiz-build-kernel-multidtb').addEventListener('change', () => {
    if ($('wiz-build-kernel-multidtb').checked) {
      $('wiz-build-kernel').checked = false;
    }
  });

  $('btn-start-dryrun').addEventListener('click', () => submitBuild(true));
  $('btn-start-build').addEventListener('click', () => submitBuild(false));

  // ---- Jobs & Real-Time SSE Terminal ----
  async function loadJobs(preferredJobId = '') {
    try {
      const res = await api('/api/jobs?limit=60');
      state.jobs = res.jobs || [];
      updateNavBadges(state.jobs);
      renderJobsList();
      if (preferredJobId && state.jobs.some((j) => j.id === preferredJobId)) {
        selectJob(preferredJobId);
      } else if (!state.selectedJobId && state.jobs.length) {
        selectJob(state.jobs[0].id);
      }
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  function formatJobMode(mode) {
    if (mode === 'board') return '开发板直拉';
    if (mode === 'board-img') return '本地镜像导入';
    if (mode === 'from-git') return 'Git 离线还原';
    if (mode === 'init-base') return '建立分支底座';
    if (mode === 'publish-smb') return '发布公用服务器';
    return mode || '-';
  }

  function renderJobsList() {
    const el = $('jobs-list');
    el.innerHTML = state.jobs.length
      ? state.jobs.map((j) => `
        <div class="job-row ${j.id === state.selectedJobId ? 'active' : ''}" data-job-id="${escHtml(j.id)}">
          <div class="job-row-top">
            <strong>${escHtml(j.profile_name)}</strong>
            ${statusBadgeHtml(j.status)}
          </div>
          <div class="small muted mt-4">${escHtml(formatJobMode(j.mode))}${j.dry_run ? ' · 预检' : ''} · ${escHtml(j.operator_display)}</div>
          <div class="small mt-4" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escHtml(j.commit_msg)}</div>
          <div class="mono small muted mt-4">${escHtml(j.id)}</div>
        </div>`).join('')
      : '<div class="card-body muted small">暂无构建任务。</div>';

    el.querySelectorAll('.job-row').forEach((row) => {
      row.addEventListener('click', () => selectJob(row.dataset.jobId));
    });
  }

  function closeJobStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  function renderJobDetailHeader(job) {
    if (!job) return;
    $('job-empty-state').classList.add('hidden');
    $('job-detail-wrap').classList.remove('hidden');
    $('jd-title').textContent = `${job.profile_name} · ${formatJobMode(job.mode)}${job.dry_run ? ' (预检)' : ''}`;
    $('jd-status-badge').outerHTML = statusBadgeHtml(job.status).replace('<span ', '<span id="jd-status-badge" ');
    $('jd-meta').textContent =
      `ID: ${job.id} | 操作人: ${job.operator_display} | Git 提交人: ${job.git_author || '未涉及/仓库本地'} | 开始: ${(job.created_at || '').replace('T', ' ')}`;
    $('jd-cmd').textContent = job.cmd_display || '';
    const dlEl = $('jd-download-log');
    dlEl.href = `/api/jobs/${encodeURIComponent(job.id)}/log`;
    dlEl.setAttribute('download', `rootfs-kit_${job.id}.log`);

    const canCancel = (job.status === 'running' || job.status === 'waiting_input') &&
      (state.user.role === 'admin' || state.user.username === job.operator);
    $('jd-cancel-btn').classList.toggle('hidden', !canCancel);

    // Stages pipeline
    const stages = job.stages_history || [];
    $('jd-stages').innerHTML = stages.map((st, idx) => {
      const isLast = idx === stages.length - 1;
      let cls = 'done';
      let icon = '✓ ';
      if (isLast && (job.status === 'running' || job.status === 'waiting_input')) {
        cls = 'active';
        icon = '● ';
      } else if (isLast && job.status === 'failed') {
        cls = 'failed';
        icon = '✕ ';
      } else if (isLast && job.status === 'cancelled') {
        cls = 'cancelled';
        icon = '■ ';
      }
      return `<span class="stage-pill ${cls}">${icon}${escHtml(st.label || st.stage)}</span>`;
    }).join('');

    // Pending prompt
    if (job.status === 'waiting_input' && job.pending_prompt) {
      $('jd-prompt-title').textContent = job.pending_prompt.title || '需要交互确认';
      $('jd-prompt-banner').classList.remove('hidden');
    } else {
      $('jd-prompt-banner').classList.add('hidden');
      $('prompt-modal').classList.add('hidden');
    }

    // Archive or Base Init Result banner
    const ab = $('jd-archive-banner');
    if (job.archive_info && job.archive_info.dir) {
      ab.innerHTML = `✓ 已生成发布归档：<code>${escHtml(job.archive_info.dir)}</code> <button class="btn btn-secondary btn-xs" style="margin-left:10px" onclick="window._gotoArchives()">前往下载</button>`;
      ab.classList.remove('hidden');
    } else if (job.base_init_result && job.base_init_result.base_image) {
      const br = job.base_init_result;
      ab.innerHTML = `✓ 分支 <code>${escHtml(br.branch)}</code> 底座建立完成：<code>${escHtml(br.base_image)}</code> · 独立提交 <code>${escHtml(br.commit)}</code> · ${br.pushed ? '已推送至 origin' : '已提交至本地分支'} <button class="btn btn-secondary btn-xs" style="margin-left:10px" onclick="window._gotoWizard()">返回发布向导</button>`;
      ab.classList.remove('hidden');
    } else if (job.smb_publish_result && job.smb_publish_result.target_unc) {
      const sr = job.smb_publish_result;
      ab.innerHTML = `✓ 已发布到公用服务器：<code class="mono">${escHtml(sr.target_unc)}</code>（镜像: <code class="mono">${escHtml(sr.image_filename)}</code>${sr.changelog_filename ? ` · 日志: <code class="mono">${escHtml(sr.changelog_filename)}</code>` : ''}） <button class="btn btn-primary btn-xs" style="margin-left:10px" onclick="window._copyText('${escJsAttr(sr.target_unc)}','已复制公用服务器 Windows 路径')">复制 Windows 路径</button>`;
      ab.classList.remove('hidden');
    } else {
      ab.classList.add('hidden');
    }

    // Diff summary box
    const db = $('jd-diff-box');
    const ds = job.diff_summary;
    if (ds && typeof ds.total === 'number') {
      $('jd-diff-summary').innerHTML =
        `差异提取变动摘要：共 <strong>${ds.total}</strong> 个文件（<span class="badge badge-success">+${ds.added}</span> <span class="badge badge-info">~${ds.modified}</span> <span class="badge badge-danger">-${ds.deleted}</span>）`;
      const sampleRows = (ds.samples || []).map((s) => {
        const cls = s.kind === 'A' ? 'ansi-32' : (s.kind === 'D' ? 'ansi-31' : 'ansi-36');
        return `<div class="${cls}">${escHtml(s.kind)}  ${escHtml(s.path)}</div>`;
      });
      if (ds.total > (ds.samples || []).length) {
        sampleRows.push(`<div class="muted">... 共 ${ds.total} 项（仅展示前 ${ds.samples.length} 项）</div>`);
      }
      $('jd-diff-list').innerHTML = sampleRows.join('') || '<div class="muted">数据仓无新差异变动。</div>';
      db.classList.remove('hidden');
    } else {
      db.classList.add('hidden');
    }
  }

  window._gotoArchives = () => switchView('archives');
  window._gotoWizard = () => switchView('wizard');

  function renderTerminalText() {
    const filter = ($('term-filter').value || '').trim().toLowerCase();
    let text = state.rawLogText;
    if (filter) {
      text = text.split('\n').filter((ln) => ln.toLowerCase().includes(filter)).join('\n');
    }
    const term = $('jd-terminal');
    term.innerHTML = renderAnsi(text);
    if ($('term-autoscroll').checked) {
      term.scrollTop = term.scrollHeight;
    }
  }

  function openPromptModal(job) {
    if (!job || !job.pending_prompt) return;
    const p = job.pending_prompt;
    $('pm-job-id').textContent = job.id;
    $('pm-title').textContent = p.title || '需要交互确认';
    $('pm-detail').textContent = p.detail || '(无详细信息)';
    const optsEl = $('pm-options');
    optsEl.innerHTML = (p.options || []).map((o) => {
      let cls = 'btn-secondary';
      if (o.value === '1') cls = 'btn-primary';
      else if (o.value === '2') cls = 'btn-warn';
      else if (o.value === '3') cls = 'btn-danger';
      return `<button class="btn ${cls} prompt-opt-btn" data-val="${escHtml(o.value)}">[${escHtml(o.value)}] ${escHtml(o.label)}</button>`;
    }).join('');
    optsEl.querySelectorAll('button').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          await api(`/api/jobs/${encodeURIComponent(job.id)}/respond`, {
            method: 'POST',
            body: { value: btn.dataset.val },
          });
          $('prompt-modal').classList.add('hidden');
          showToast(`已提交选择 [${btn.dataset.val}]，任务继续执行`);
        } catch (err) {
          showToast(err.message, 'err');
        }
      });
    });
    $('prompt-modal').classList.remove('hidden');
  }

  $('btn-open-prompt-modal').addEventListener('click', () => openPromptModal(state.selectedJob));
  $('pm-close').addEventListener('click', () => $('prompt-modal').classList.add('hidden'));
  $('term-filter').addEventListener('input', renderTerminalText);
  $('btn-refresh-jobs').addEventListener('click', loadJobs);

  $('jd-download-log').addEventListener('click', async (e) => {
    e.preventDefault();
    const jobId = state.selectedJobId;
    if (!jobId) return;
    const url = `/api/jobs/${encodeURIComponent(jobId)}/log`;
    const fname = `rootfs-kit_${jobId}.log`;
    try {
      const resp = await fetch(url, { credentials: 'same-origin' });
      if (!resp.ok) {
        let msg = `下载日志失败 (HTTP ${resp.status})`;
        try {
          const j = await resp.json();
          if (j && j.error) msg = j.error;
        } catch (_) {}
        showToast(msg, 'err');
        return;
      }
      const raw = await resp.text();
      const cleaned = normalizeTerminalText(raw).replace(/\x1b\[[0-9;]*m/g, '');
      const blob = new Blob([cleaned], { type: 'text/plain;charset=utf-8' });
      const blobUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = blobUrl;
      a.download = fname;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(blobUrl), 4000);
      showToast(`已下载 ${fname}`);
    } catch (err) {
      showToast(`下载日志失败: ${err.message}`, 'err');
    }
  });

  $('jd-cancel-btn').addEventListener('click', async () => {
    if (!state.selectedJob) return;
    if (!confirm(`确定要安全中止任务 ${state.selectedJob.id} 吗？系统将向构建进程组发送 SIGTERM 并释放并发锁。`)) return;
    try {
      await api(`/api/jobs/${encodeURIComponent(state.selectedJob.id)}/cancel`, { method: 'POST' });
      showToast('已发送安全中止信号');
    } catch (err) {
      showToast(err.message, 'err');
    }
  });

  function selectJob(jobId) {
    state.selectedJobId = jobId;
    renderJobsList();
    closeJobStream();

    const es = new EventSource(`/api/jobs/${encodeURIComponent(jobId)}/stream`);
    state.eventSource = es;

    es.addEventListener('snapshot', (e) => {
      const payload = JSON.parse(e.data);
      state.selectedJob = payload.job;
      state.rawLogText = payload.log || '';
      renderJobDetailHeader(state.selectedJob);
      renderTerminalText();
      if (state.selectedJob.status === 'waiting_input' && state.selectedJob.pending_prompt) {
        openPromptModal(state.selectedJob);
      }
    });

    es.addEventListener('log', (e) => {
      const payload = JSON.parse(e.data);
      state.rawLogText += (payload.text || '');
      if (state.rawLogText.length > 2 * 1024 * 1024) {
        state.rawLogText = state.rawLogText.slice(-2 * 1024 * 1024);
      }
      renderTerminalText();
    });

    es.addEventListener('stage', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.stage = payload.stage;
        state.selectedJob.stage_label = payload.stage_label;
        state.selectedJob.stages_history = payload.stages_history;
        renderJobDetailHeader(state.selectedJob);
      }
    });

    es.addEventListener('prompt', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.status = payload.status;
        state.selectedJob.pending_prompt = payload.pending_prompt;
        renderJobDetailHeader(state.selectedJob);
        openPromptModal(state.selectedJob);
        notifyJobEvent(state.selectedJob, 'waiting_input');
        loadJobs();
      }
    });

    es.addEventListener('prompt_resolved', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.status = payload.status;
        state.selectedJob.pending_prompt = null;
        renderJobDetailHeader(state.selectedJob);
        loadJobs();
      }
    });

    es.addEventListener('archive', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.archive_info = payload;
        renderJobDetailHeader(state.selectedJob);
      }
    });

    es.addEventListener('diff_summary', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.diff_summary = payload;
        renderJobDetailHeader(state.selectedJob);
      }
    });

    es.addEventListener('base_init_result', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.base_init_result = payload;
        renderJobDetailHeader(state.selectedJob);
      }
    });

    es.addEventListener('smb_publish_result', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        state.selectedJob.smb_publish_result = payload;
        renderJobDetailHeader(state.selectedJob);
      }
    });

    es.addEventListener('done', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        Object.assign(state.selectedJob, payload);
        renderJobDetailHeader(state.selectedJob);
        notifyJobEvent(state.selectedJob, state.selectedJob.status);
      }
      closeJobStream();
      loadJobs();
    });

    es.onerror = () => {
      // Closed naturally when finished
      if (state.selectedJob && state.selectedJob.status !== 'running' && state.selectedJob.status !== 'waiting_input') {
        closeJobStream();
      }
    };
  }

  // ---- Archives ----
  function updateArchiveKindTabs(items) {
    const allCnt = items.length;
    const bakCnt = items.filter((a) => a.is_backup).length;
    const relCnt = allCnt - bakCnt;
    document.querySelectorAll('#arch-kind-tabs .seg-btn').forEach((btn) => {
      const k = btn.dataset.kind;
      btn.classList.toggle('active', k === state.archiveKindFilter);
      if (k === 'all') btn.textContent = `全部 (${allCnt})`;
      else if (k === 'release') btn.textContent = `正式归档 (${relCnt})`;
      else if (k === 'backup') btn.textContent = `覆盖前备份 (${bakCnt})`;
    });
    document.querySelectorAll('.arch-legend-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.kind === state.archiveKindFilter);
    });
  }

  function setArchiveKindFilter(kind) {
    state.archiveKindFilter = (kind === 'release' || kind === 'backup') ? kind : 'all';
    renderArchivesList();
  }
  window._setArchiveKindFilter = (kind) => setArchiveKindFilter(kind);

  document.querySelectorAll('#arch-kind-tabs .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => setArchiveKindFilter(btn.dataset.kind));
  });

  async function loadArchives() {
    try {
      if (!state.profiles.length) {
        const pr = await api('/api/profiles');
        state.profiles = pr.profiles || [];
      }
      const sel = $('arch-profile-filter');
      const cur = sel.value;
      sel.innerHTML = '<option value="">全部 Profile</option>' + state.profiles.map((p) => {
        const ownerTag = p.owner ? ` (${p.owner})` : '';
        return `<option value="${escHtml(p.profile_safe)}">${p.visibility === 'private' ? '[私有] ' : ''}${escHtml(p.PROFILE_NAME)}${escHtml(ownerTag)}</option>`;
      }).join('');
      if (cur) sel.value = cur;

      const q = sel.value ? `?profile=${encodeURIComponent(sel.value)}` : '';
      const res = await api(`/api/archives${q}`);
      const items = res.archives || [];
      state.archivesItems = items;
      const sum = res.summary || null;
      const dash = $('archives-dashboard');
      if (sum && sum.total_count > 0) {
        const relPct = sum.total_bytes > 0 ? Math.round((sum.release_bytes / sum.total_bytes) * 1000) / 10 : 0;
        const bakPct = sum.total_bytes > 0 ? Math.max(0, Math.round((100 - relPct) * 10) / 10) : 0;
        const profRows = (sum.by_profile || []).map((pr) => `
          <div class="arch-prof-row" onclick="window._filterArchiveProfile('${escJsAttr(pr.profile_safe)}')" title="点击按该 Profile 筛选">
            <div class="arch-prof-top">
              <span class="arch-prof-name">${escHtml(pr.profile_name)}${pr.profile_owner ? ` <span class="muted">(${escHtml(pr.profile_owner)})</span>` : ''}</span>
              <span class="mono small">${formatBytes(pr.total_bytes)} <span class="muted">(${pr.share_pct}%)</span></span>
            </div>
            <div class="bar-track"><div class="bar-fill" style="width:${Math.min(100, pr.share_pct)}%"></div></div>
          </div>`).join('');
        const diskRows = (sum.disks || []).map((dk) => {
          const freeGb = dk.free_bytes / (1024 ** 3);
          const lvl = dk.used_pct >= 90 || freeGb < 20 ? 'danger' : (dk.used_pct >= 80 || freeGb < 50 ? 'warn' : '');
          return `
            <div class="disk-item" style="margin-bottom:6px">
              <div class="disk-row">
                <div class="disk-head-left">
                  <span class="disk-mount">${escHtml(dk.mount)}</span>
                  <span class="disk-pct ${lvl}">${dk.used_pct}%</span>
                </div>
                <span class="disk-cap"><span class="muted">剩</span> ${formatBytes(dk.free_bytes)} <span class="muted">/ ${formatBytes(dk.total_bytes)}</span></span>
              </div>
              <div class="bar-track"><div class="bar-fill ${lvl}" style="width:${Math.min(100, dk.used_pct)}%"></div></div>
              <div class="disk-sub">本页归档占 ${formatBytes(dk.archive_bytes)} (${dk.archive_pct}%)</div>
            </div>`;
        }).join('');

        dash.innerHTML = `
          <div class="arch-stat-card">
            <div class="arch-stat-head">
              <span>归档总占用</span>
              <span class="badge badge-neutral">共 ${sum.total_count} 项</span>
            </div>
            <div class="arch-big-num">${formatBytes(sum.total_bytes)}</div>
            <div class="arch-stack-bar">
              <div class="arch-stack-rel" style="width:${relPct}%"></div>
              <div class="arch-stack-bak" style="width:${bakPct}%"></div>
            </div>
            <div class="arch-legend">
              <button type="button" class="arch-legend-btn" data-kind="release" onclick="window._setArchiveKindFilter('release')" title="点击仅查看正式归档"><i class="arch-dot rel"></i>正式归档 ${sum.release_count} 份 · ${formatBytes(sum.release_bytes)}</button>
              <button type="button" class="arch-legend-btn" data-kind="backup" onclick="window._setArchiveKindFilter('backup')" title="点击仅查看覆盖前备份"><i class="arch-dot bak"></i>覆盖前备份 ${sum.backup_count} 份 · ${formatBytes(sum.backup_bytes)}</button>
            </div>
          </div>
          <div class="arch-stat-card">
            <div class="arch-stat-head">
              <span>Profile 占用分布</span>
              <span class="small muted">${sel.value ? '当前筛选' : '点击可筛选'}</span>
            </div>
            <div class="arch-prof-list">${profRows || '<span class="muted small">无数据</span>'}</div>
          </div>
          <div class="arch-stat-card">
            <div class="arch-stat-head">
              <span>归档磁盘余量</span>
            </div>
            <div>${diskRows || '<span class="muted small">无数据</span>'}</div>
          </div>`;
        dash.classList.remove('hidden');
      } else {
        dash.innerHTML = '';
        dash.classList.add('hidden');
      }

      renderArchivesList();
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  function renderArchivesList() {
    const allItems = state.archivesItems || [];
    updateArchiveKindTabs(allItems);
    const items = allItems.filter((a) => {
      if (state.archiveKindFilter === 'release') return !a.is_backup;
      if (state.archiveKindFilter === 'backup') return Boolean(a.is_backup);
      return true;
    });
    const wrap = $('archives-list');
    if (!items.length) {
      const emptyMsg = !allItems.length
        ? '当前未发现发布归档记录。'
        : (state.archiveKindFilter === 'release'
          ? '当前筛选下没有正式归档记录（可切换到「覆盖前备份」或「全部」查看）。'
          : '当前筛选下没有覆盖前备份 (pre_backup) 记录（可切换到「正式归档」或「全部」查看）。');
      wrap.innerHTML = `<div class="card"><div class="card-body muted">${emptyMsg}</div></div>`;
      return;
    }
    wrap.innerHTML = items.map((a) => {
        const opParam = a.operator ? `&operator=${encodeURIComponent(a.operator)}` : '';
        const winPath = a.smb_path || '';
        const latestWinPath = a.latest_smb_path || '';
        const pathBarHtml = winPath
          ? `<div class="archive-path-bar">
               <div class="archive-path-text" title="可直接复制到 Windows 文件管理器地址栏">${escHtml(winPath)}</div>
               <div class="header-actions">
                 <button type="button" class="btn btn-primary btn-xs" onclick="window._copyText('${escJsAttr(winPath)}','已复制 Windows 路径，可直接粘贴到文件管理器')">复制 Windows 路径</button>
                 ${latestWinPath ? `<button type="button" class="btn btn-secondary btn-xs" onclick="window._copyText('${escJsAttr(latestWinPath)}','已复制 latest 路径')">复制 latest</button>` : ''}
                 <button type="button" class="btn btn-ghost btn-xs" onclick="window._copyText('${escJsAttr(a.dir_path)}','已复制 Linux 路径')">Linux 路径</button>
               </div>
             </div>`
          : `<div class="archive-path-bar">
               <div class="archive-path-text muted">${escHtml(a.dir_path)} <span class="small">（不在 Samba 共享目录内，可在 Profile 中将归档目录设为共享路径）</span></div>
               <div class="header-actions">
                 <button type="button" class="btn btn-secondary btn-xs" onclick="window._copyText('${escJsAttr(a.dir_path)}','已复制 Linux 路径')">复制 Linux 路径</button>
               </div>
             </div>`;
        return `
        <div class="archive-card">
          <div class="archive-head">
            <div>
              <div class="job-title-row">
                <strong>${escHtml(a.profile_name)} / <span class="mono">${escHtml(a.release)}</span></strong>
                ${a.build_operator ? `<span class="badge badge-neutral">用户: ${escHtml(a.build_operator)}</span>` : ''}
                ${a.profile_visibility === 'private' ? '<span class="badge badge-private">私有</span>' : ''}
                ${a.is_latest ? '<span class="badge badge-success">LATEST</span>' : ''}
                ${a.is_backup ? '<span class="badge badge-warn">覆盖前备份</span>' : '<span class="badge badge-info">正式发布</span>'}
                ${a.display_time ? `<span class="small muted mono">${escHtml(a.display_time)}</span>` : ''}
              </div>
              <div class="mt-4" style="white-space:pre-wrap">${escHtml(a.commit_message || '(无版本说明)')}</div>
              <div class="small muted mono mt-4">
                Kernel: ${escHtml(a.kernel_branch || '-')} @ ${escHtml(a.kernel_commit || '-')} (${escHtml(a.kernel_version || '-')})
                · ROOTFS: ${escHtml(a.repo_branch || '-')} @ ${escHtml(a.repo_commit || '-')}
                ${a.board_host ? `· 板子: ${escHtml(a.board_host)}` : ''}
              </div>
            </div>
            <div class="inline-action" style="gap:8px;flex-wrap:wrap">
              <span class="small mono muted">总计 ${formatBytes(a.total_bytes)}</span>
              ${!a.is_backup && (a.files || []).length ? `<button type="button" class="btn btn-primary btn-xs" onclick="window._openSmbPublish('${escJsAttr(a.profile_safe)}','${escJsAttr(a.release)}','${escJsAttr(a.operator || '')}')">发布到公用服务器</button>` : ''}
              ${a.can_delete ? `<button type="button" class="btn btn-danger btn-xs" onclick="window._deleteArchive('${escJsAttr(a.profile_safe)}','${escJsAttr(a.release)}','${escJsAttr(formatBytes(a.total_bytes))}','${escJsAttr(a.operator || '')}')">${a.is_backup ? '删除备份' : '删除归档'}</button>` : ''}
            </div>
          </div>
          ${pathBarHtml}
          <div class="archive-files">
            ${(a.files || []).map((f) => {
              const dlUrl = `/api/archives/download?profile=${encodeURIComponent(a.profile_safe)}&release=${encodeURIComponent(a.release)}&file=${encodeURIComponent(f.name)}${opParam}`;
              const canPreview = isPreviewableArchiveFile(f.name, f.size_bytes);
              const titleHtml = canPreview
                ? `<button type="button" class="file-preview-link" title="点击直接查看内容" onclick="window._previewArchiveFile('${escJsAttr(dlUrl)}','${escJsAttr(f.name)}','${escJsAttr(`${a.profile_name} / ${a.release} · ${formatBytes(f.size_bytes)}`)}')">${escHtml(f.name)}</button>`
                : `<strong class="mono">${escHtml(f.name)}</strong>`;
              return `
                <div class="archive-file-row">
                  <div>
                    ${titleHtml}
                    <span class="small muted"> · ${formatBytes(f.size_bytes)}</span>
                    ${f.md5 ? `<div class="small mono muted">MD5: ${escHtml(f.md5)}</div>` : (f.sha256 ? `<div class="small mono muted">SHA256: ${escHtml(f.sha256)}</div>` : '')}
                  </div>
                  <div class="header-actions">
                    ${canPreview ? `<button type="button" class="btn btn-secondary btn-xs" onclick="window._previewArchiveFile('${escJsAttr(dlUrl)}','${escJsAttr(f.name)}','${escJsAttr(`${a.profile_name} / ${a.release} · ${formatBytes(f.size_bytes)}`)}')">查看</button>` : ''}
                    ${f.md5 ? `<button type="button" class="btn btn-ghost btn-xs" onclick="window._copyText('${escJsAttr(f.md5)}','已复制 MD5')">复制 MD5</button>` : (f.sha256 ? `<button type="button" class="btn btn-ghost btn-xs" onclick="window._copyText('${escJsAttr(f.sha256)}','已复制 SHA-256')">复制 SHA256</button>` : '')}
                    <a class="btn btn-primary btn-xs" href="${dlUrl}" download="${escHtml(f.name)}">下载文件</a>
                  </div>
                </div>`;
            }).join('')}
          </div>
        </div>`;
      }).join('');
  }

  function isPreviewableArchiveFile(name, sizeBytes) {
    if (sizeBytes > 5 * 1024 * 1024) return false;
    const base = String(name || '');
    if (base === 'MD5SUMS' || base === 'SHA256SUMS' || base === 'MANIFEST') return true;
    return /\.(txt|env|log|conf|list|tsv|md|json|yaml|yml|sh)$/i.test(base);
  }

  let _lastPreviewText = '';
  window._previewArchiveFile = async (dlUrl, filename, metaText) => {
    const inlineUrl = `${dlUrl}&inline=1`;
    $('tp-title').textContent = filename;
    $('tp-meta').textContent = metaText || '';
    $('tp-content').textContent = '正在加载文件内容...';
    $('tp-open-tab').href = inlineUrl;
    $('tp-download-btn').href = dlUrl;
    $('tp-download-btn').setAttribute('download', filename);
    _lastPreviewText = '';
    $('text-preview-modal').classList.remove('hidden');
    try {
      const resp = await fetch(inlineUrl, { credentials: 'same-origin' });
      if (!resp.ok) {
        let msg = `读取失败 (HTTP ${resp.status})`;
        try { const j = await resp.json(); if (j && j.error) msg = j.error; } catch (_) {}
        $('tp-content').textContent = msg;
        return;
      }
      const txt = await resp.text();
      _lastPreviewText = txt;
      $('tp-content').textContent = txt || '(空文件)';
    } catch (err) {
      $('tp-content').textContent = `加载失败: ${err.message}`;
    }
  };
  $('tp-close').addEventListener('click', () => $('text-preview-modal').classList.add('hidden'));
  $('tp-copy-btn').addEventListener('click', () => window._copyText(_lastPreviewText, '已复制文件内容'));
  $('text-preview-modal').addEventListener('click', (e) => {
    if (e.target === $('text-preview-modal')) $('text-preview-modal').classList.add('hidden');
  });

  window._filterArchiveProfile = (profileSafe) => {
    const sel = $('arch-profile-filter');
    if (!sel) return;
    sel.value = sel.value === profileSafe ? '' : profileSafe;
    loadArchives();
  };

  window._deleteArchive = async (profileSafe, release, sizeStr, operator = '') => {
    const label = operator ? `${operator} / ${profileSafe} / ${release}` : `${profileSafe} / ${release}`;
    if (!confirm(`确定要永久删除归档 "${label}"（约 ${sizeStr}）吗？此操作不可恢复。`)) return;
    try {
      const opParam = operator ? `&operator=${encodeURIComponent(operator)}` : '';
      const res = await api(`/api/archives?profile=${encodeURIComponent(profileSafe)}&release=${encodeURIComponent(release)}${opParam}`, { method: 'DELETE' });
      showToast(`已删除归档 ${release}，释放空间 ${formatBytes(res.freed_bytes || 0)}`);
      await loadArchives();
    } catch (err) {
      showToast(err.message, 'err');
    }
  };

  window._copyText = async (txt, msg) => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(txt);
        showToast(msg || '已复制');
        return;
      }
    } catch (_) {}
    try {
      const ta = document.createElement('textarea');
      ta.value = txt;
      ta.style.position = 'fixed';
      ta.style.left = '-9999px';
      ta.style.top = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      if (ok) {
        showToast(msg || '已复制');
        return;
      }
    } catch (_) {}
    showToast('复制失败，请直接选中路径按 Ctrl+C', 'err');
  };

  $('arch-profile-filter').addEventListener('change', loadArchives);
  $('btn-refresh-archives').addEventListener('click', loadArchives);

  // ---- Configs, Users & Audit ----
  document.querySelectorAll('#admin-tabs .sub-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#admin-tabs .sub-tab').forEach((b) => b.classList.toggle('active', b === btn));
      document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `tab-${btn.dataset.tab}`));
      if (btn.dataset.tab === 'user-mgr') loadUsers();
      if (btn.dataset.tab === 'audit-log') loadAudit();
    });
  });

  async function loadConfigsAndAdmin() {
    try {
      const res = await api('/api/configs');
      state.configs = res.configs || [];
      const listEl = $('cfg-file-list');
      listEl.innerHTML = state.configs.map((c) => {
        const badge = c.kind === 'profile'
          ? (c.visibility === 'private' ? '<span class="badge badge-private">私有</span>' : '<span class="badge badge-neutral">公开</span>')
          : '';
        return `
        <button class="cfg-item ${c.key === state.selectedConfigKey ? 'active' : ''}" data-key="${escHtml(c.key)}">
          <div class="inline-action" style="justify-content:space-between">
            <strong>${escHtml(c.name)}</strong>
            ${badge}
          </div>
          <div class="small muted">${c.kind === 'profile' ? `SDK Profile${c.owner ? ` · ${escHtml(c.owner)}` : ''}` : '分支 .ko 规则'}${c.exists ? '' : ' (尚未创建)'}</div>
        </button>`;
      }).join('');
      listEl.querySelectorAll('.cfg-item').forEach((b) => {
        b.addEventListener('click', () => openConfigFile(b.dataset.key));
      });
      if ((!state.selectedConfigKey || !state.configs.some((c) => c.key === state.selectedConfigKey)) && state.configs.length) {
        openConfigFile(state.configs[0].key);
      }
      if (state.user.role === 'admin') loadUsers();
      loadAudit();
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  async function openConfigFile(key) {
    state.selectedConfigKey = key;
    document.querySelectorAll('#cfg-file-list .cfg-item').forEach((b) => b.classList.toggle('active', b.dataset.key === key));
    $('cfg-msg').classList.add('hidden');
    try {
      const res = await api(`/api/configs/file?key=${encodeURIComponent(key)}`);
      $('cfg-cur-title').textContent = key;
      $('cfg-cur-path').textContent = res.path || '';
      $('cfg-textarea').value = res.content || '';
      const canWriteText = Boolean(res.writable);
      const isProfileFile = key.startsWith('profile:');
      const canGuiEdit = isProfileFile ? Boolean(res.can_gui_edit) : false;
      $('cfg-textarea').readOnly = !canWriteText;
      $('btn-save-cfg').classList.toggle('hidden', !canWriteText);
      $('btn-gui-edit-cfg').classList.toggle('hidden', !canGuiEdit);
      $('btn-del-profile-cfg').classList.toggle('hidden', !canGuiEdit);
      const tipEl = $('cfg-readonly-tip');
      if (!canWriteText) {
        tipEl.textContent = canGuiEdit
          ? '原始源码编辑仅限管理员；您可点击右上角“编辑”修改此 Profile。'
          : '当前为只读模式（仅管理员或对应创建者可修改）。';
        tipEl.classList.remove('hidden');
      } else {
        tipEl.classList.add('hidden');
      }
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  $('btn-del-profile-cfg').addEventListener('click', async () => {
    if (!state.selectedConfigKey || !state.selectedConfigKey.startsWith('profile:')) return;
    const pid = state.selectedConfigKey.slice('profile:'.length);
    if (!confirm(`确定要删除 Profile "${pid}" 吗？（旧文件会自动备份为 .bak.deleted_* 以便必要时恢复）`)) return;
    try {
      await api(`/api/profiles/${encodeURIComponent(pid)}`, { method: 'DELETE' });
      showToast(`已删除 Profile ${pid}`);
      state.selectedConfigKey = null;
      state.profiles = [];
      await loadConfigsAndAdmin();
    } catch (err) {
      showToast(err.message, 'err');
    }
  });

  $('btn-save-cfg').addEventListener('click', async () => {
    if (!state.selectedConfigKey) return;
    const msgEl = $('cfg-msg');
    msgEl.classList.add('hidden');
    try {
      const res = await api('/api/configs/file', {
        method: 'PUT',
        body: { key: state.selectedConfigKey, content: $('cfg-textarea').value },
      });
      msgEl.className = 'alert alert-success';
      msgEl.textContent = `✓ 已通过语法校验并保存${res.backup_path ? `（旧文件已备份至 ${res.backup_path}）` : ''}`;
      msgEl.classList.remove('hidden');
      showToast('配置已保存');
      await loadConfigsAndAdmin();
    } catch (err) {
      msgEl.className = 'alert alert-danger';
      msgEl.textContent = err.message;
      msgEl.classList.remove('hidden');
    }
  });

  async function loadUsers() {
    if (state.user.role !== 'admin') return;
    try {
      const res = await api('/api/users');
      const users = res.users || [];
      $('users-table-wrap').innerHTML = `
        <table>
          <thead><tr><th>用户名</th><th>显示名</th><th>角色</th><th>绑定 Git 身份</th><th>Git / Gitea 凭据</th><th>密码状态</th><th>操作</th></tr></thead>
          <tbody>
            ${users.map((u) => `
              <tr>
                <td class="mono"><strong>${escHtml(u.username)}</strong></td>
                <td>${escHtml(u.display_name)}</td>
                <td><span class="badge ${u.role === 'admin' ? 'badge-warn' : 'badge-info'}">${escHtml(u.role)}</span></td>
                <td class="small mono">${u.git_name || u.git_email ? escHtml(`${u.git_name} <${u.git_email}>`) : '<span class="muted">未绑定</span>'}</td>
                <td>${u.has_git_http_password ? `<span class="badge badge-success">已保存${(u.preferences && u.preferences.git_push_user) ? ` (${escHtml(u.preferences.git_push_user)})` : ''}</span>` : '<span class="badge badge-neutral">未配置</span>'}</td>
                <td>${u.must_change_password ? '<span class="badge badge-warn">首次登录需改密</span>' : '<span class="badge badge-success">正常</span>'}</td>
                <td>
                  <button class="btn btn-ghost btn-xs" onclick="window._editUser('${escJsAttr(u.username)}')">编辑</button>
                  ${u.username !== state.user.username ? `<button class="btn btn-danger btn-xs" onclick="window._delUser('${escJsAttr(u.username)}')">删除</button>` : ''}
                </td>
              </tr>`).join('')}
          </tbody>
        </table>`;
      loadUsers._cache = users;
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  window._editUser = (uname) => {
    const u = (loadUsers._cache || []).find((x) => x.username === uname);
    if (!u) return;
    $('uf-username').value = u.username;
    $('uf-display').value = u.display_name || '';
    $('uf-role').value = u.role || 'operator';
    $('uf-git-name').value = u.git_name || '';
    $('uf-git-email').value = u.git_email || '';
    $('uf-git-http-user').value = (u.preferences && u.preferences.git_push_user) || '';
    $('uf-git-http-pass').value = '';
    $('uf-password').value = '';
  };

  window._delUser = async (uname) => {
    if (!confirm(`确定要删除用户 "${uname}" 吗？`)) return;
    try {
      await api(`/api/users/${encodeURIComponent(uname)}`, { method: 'DELETE' });
      showToast(`已删除用户 ${uname}`);
      loadUsers();
    } catch (err) {
      showToast(err.message, 'err');
    }
  };

  $('user-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const msgEl = $('uf-msg');
    msgEl.classList.add('hidden');
    try {
      const body = {
        username: $('uf-username').value.trim(),
        display_name: $('uf-display').value.trim(),
        role: $('uf-role').value,
        git_name: $('uf-git-name').value.trim(),
        git_email: $('uf-git-email').value.trim(),
        git_http_user: $('uf-git-http-user').value.trim(),
        password: $('uf-password').value,
      };
      const ghPass = $('uf-git-http-pass').value;
      if (ghPass) body.git_http_password = ghPass;
      await api('/api/users', {
        method: 'POST',
        body,
      });
      $('uf-password').value = '';
      $('uf-git-http-pass').value = '';
      msgEl.className = 'alert alert-success';
      msgEl.textContent = '✓ 用户信息已保存';
      msgEl.classList.remove('hidden');
      loadUsers();
    } catch (err) {
      msgEl.className = 'alert alert-danger';
      msgEl.textContent = err.message;
      msgEl.classList.remove('hidden');
    }
  });

  async function loadAudit() {
    try {
      const res = await api('/api/audit?limit=100');
      const rows = res.entries || [];
      $('audit-table-wrap').innerHTML = rows.length
        ? `<table>
            <thead><tr><th>时间</th><th>用户</th><th>IP</th><th>动作</th><th>结果</th><th>详情</th></tr></thead>
            <tbody>
              ${rows.map((r) => `
                <tr>
                  <td class="mono small">${escHtml((r.ts || '').replace('T', ' '))}</td>
                  <td><strong>${escHtml(r.username)}</strong></td>
                  <td class="mono small">${escHtml(r.ip)}</td>
                  <td class="mono small">${escHtml(r.action)}</td>
                  <td><span class="badge ${r.ok ? 'badge-success' : 'badge-danger'}">${r.ok ? '成功' : '失败'}</span></td>
                  <td class="mono small muted">${escHtml(JSON.stringify(r.detail || {}))}</td>
                </tr>`).join('')}
            </tbody>
          </table>`
        : '<div class="card-body muted small">暂无审计记录。</div>';
    } catch (err) {
      showToast(err.message, 'err');
    }
  }
  $('btn-refresh-audit').addEventListener('click', loadAudit);

  // ---- Server Filesystem Browser Modal ----
  const fsState = {
    targetInputId: null,
    mode: 'any', // dir | file | any
    currentPath: '',
    parentPath: '',
    selectedPath: '',
    entries: [],
  };

  function hintBadgesHtml(hints) {
    return (hints || []).map((h) => {
      if (h === 'SDK') return '<span class="badge badge-info">SDK</span>';
      if (h === 'ROOTFS 仓') return '<span class="badge badge-success">ROOTFS 仓</span>';
      return `<span class="badge badge-neutral">${escHtml(h)}</span>`;
    }).join(' ');
  }

  function updateFsSelectedPreview() {
    const val = fsState.selectedPath || (fsState.mode !== 'file' ? fsState.currentPath : '');
    $('fs-selected-preview').textContent = val || '(请点击选择一个路径)';
    $('fs-confirm-btn').disabled = !val;
  }

  function renderFsEntries() {
    const filter = ($('fs-filter').value || '').trim().toLowerCase();
    const listEl = $('fs-list');
    const total = (fsState.entries || []).length;
    const items = (fsState.entries || []).filter((e) => !filter || e.name.toLowerCase().includes(filter));
    const cntEl = $('fs-count-badge');
    if (cntEl) {
      cntEl.textContent = filter ? `匹配 ${items.length} / 共 ${total} 项` : `共 ${total} 项`;
    }
    if (!items.length) {
      listEl.innerHTML = '<div class="card-body muted small">当前目录下没有匹配的条目。</div>';
      return;
    }
    listEl.innerHTML = items.map((e) => {
      const isSel = fsState.selectedPath === e.path;
      const icon = e.is_dir ? '📁' : '📄';
      const meta = e.is_dir ? (e.mtime || '') : `${formatBytes(e.size_bytes)} · ${e.mtime || ''}`;
      return `
        <div class="fs-row ${isSel ? 'selected' : ''}" data-path="${escHtml(e.path)}" data-dir="${e.is_dir ? '1' : '0'}">
          <div class="fs-row-left">
            <span>${icon}</span>
            <span class="fs-name" title="${escHtml(e.path)}">${escHtml(e.name)}</span>
            ${hintBadgesHtml(e.hints)}
          </div>
          <div class="inline-action" style="gap:6px;flex-shrink:0">
            <span class="small muted mono">${escHtml(meta)}</span>
            ${e.is_dir ? `<button type="button" class="btn btn-ghost btn-xs fs-enter-btn" data-enter="${escHtml(e.path)}">打开</button>` : ''}
          </div>
        </div>`;
    }).join('');

    listEl.querySelectorAll('.fs-row').forEach((row) => {
      row.addEventListener('click', () => {
        const p = row.dataset.path;
        const isDir = row.dataset.dir === '1';
        if (fsState.mode === 'file' && isDir) {
          loadFsDir(p);
          return;
        }
        fsState.selectedPath = p;
        renderFsEntries();
        updateFsSelectedPreview();
      });
      row.addEventListener('dblclick', () => {
        const p = row.dataset.path;
        const isDir = row.dataset.dir === '1';
        if (isDir) {
          loadFsDir(p);
        } else {
          fsState.selectedPath = p;
          confirmFsSelection();
        }
      });
    });

    listEl.querySelectorAll('.fs-enter-btn').forEach((btn) => {
      btn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        loadFsDir(btn.dataset.enter);
      });
    });
  }

  async function loadFsDir(pathStr) {
    const showHidden = $('fs-show-hidden').checked ? '1' : '0';
    const qs = `path=${encodeURIComponent(pathStr || '')}&mode=${encodeURIComponent(fsState.mode)}&hidden=${showHidden}`;
    try {
      const data = await api(`/api/fs/browse?${qs}`);
      fsState.currentPath = data.current_path || '/';
      fsState.parentPath = data.parent || '';
      fsState.entries = data.entries || [];
      fsState.selectedPath = '';
      $('fs-path-input').value = fsState.currentPath;
      $('fs-up-btn').disabled = !fsState.parentPath;
      $('fs-mkdir-btn').classList.toggle('hidden', !data.can_mkdir);
      $('fs-filter').value = '';

      // Quick roots
      const rootsEl = $('fs-quick-roots');
      rootsEl.innerHTML = '<div class="small muted" style="padding:2px 6px 6px">快捷位置</div>' +
        (data.quick_roots || []).map((r) => `
          <button type="button" class="fs-root-btn ${fsState.currentPath === r.path ? 'active' : ''}" data-root="${escHtml(r.path)}" title="${escHtml(r.path)}">${escHtml(r.label)}</button>
        `).join('');
      rootsEl.querySelectorAll('.fs-root-btn').forEach((b) => {
        b.addEventListener('click', () => loadFsDir(b.dataset.root));
      });

      // Breadcrumbs
      const bcEl = $('fs-breadcrumbs');
      bcEl.innerHTML = (data.breadcrumbs || []).map((c, idx) => `
        ${idx > 0 ? '<span class="muted">/</span>' : ''}
        <button type="button" class="fs-crumb" data-crumb="${escHtml(c.path)}">${escHtml(c.name)}</button>
      `).join('') + (data.current_hints && data.current_hints.length ? ` <span style="margin-left:6px">${hintBadgesHtml(data.current_hints)}</span>` : '');
      bcEl.querySelectorAll('.fs-crumb').forEach((b) => {
        b.addEventListener('click', () => loadFsDir(b.dataset.crumb));
      });

      // Notes / errors
      const noteEl = $('fs-note');
      const notes = [];
      if (data.error) notes.push(`⚠ ${data.error}`);
      if (data.fallback_note) notes.push(data.fallback_note);
      if (data.truncated) notes.push('当前目录条目过多，仅显示前 500 项，可使用上方关键字过滤或手动输入完整路径。');
      if (notes.length) {
        noteEl.textContent = notes.join(' · ');
        noteEl.classList.remove('hidden');
      } else {
        noteEl.classList.add('hidden');
      }

      renderFsEntries();
      updateFsSelectedPreview();
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  function openFsBrowser(targetInputId, mode = 'any', title = '浏览构建机文件系统', fallbackFromId = '') {
    fsState.targetInputId = targetInputId;
    fsState.mode = mode || 'any';
    fsState.selectedPath = '';
    $('fs-title').textContent = title;
    const badgeMap = { dir: '仅选择目录', file: '选择文件', any: '选择文件或目录' };
    $('fs-mode-badge').textContent = badgeMap[fsState.mode] || '选择路径';
    $('fs-pick-cur-btn').classList.toggle('hidden', fsState.mode === 'file');

    const inputEl = $(targetInputId);
    let initPath = inputEl ? inputEl.value.trim() : '';
    if (!initPath && targetInputId === 'bc-image' && state.currentProfileDetail && state.currentProfileDetail.profile) {
      initPath = state.currentProfileDetail.profile.ROOTFS_REPO || '';
    }
    if (!initPath && fallbackFromId && $(fallbackFromId)) {
      initPath = $(fallbackFromId).value.trim();
    }
    $('fs-browser-modal').classList.remove('hidden');
    loadFsDir(initPath);
  }

  function confirmFsSelection(forceCurrent = false) {
    const chosen = forceCurrent ? fsState.currentPath : (fsState.selectedPath || (fsState.mode !== 'file' ? fsState.currentPath : ''));
    if (!chosen || !fsState.targetInputId) return;
    const inputEl = $(fsState.targetInputId);
    if (inputEl) {
      inputEl.value = chosen;
      inputEl.dispatchEvent(new Event('input', { bubbles: true }));
      inputEl.dispatchEvent(new Event('change', { bubbles: true }));
    }
    $('fs-browser-modal').classList.add('hidden');
  }

  document.querySelectorAll('.btn-fs-pick').forEach((btn) => {
    btn.addEventListener('click', () => {
      openFsBrowser(
        btn.dataset.target,
        btn.dataset.mode || 'any',
        btn.dataset.title || '浏览构建机文件系统',
        btn.dataset.fallbackFrom || ''
      );
    });
  });

  $('fs-close').addEventListener('click', () => $('fs-browser-modal').classList.add('hidden'));
  $('fs-cancel-btn').addEventListener('click', () => $('fs-browser-modal').classList.add('hidden'));
  $('fs-up-btn').addEventListener('click', () => { if (fsState.parentPath) loadFsDir(fsState.parentPath); });
  $('fs-go-btn').addEventListener('click', () => loadFsDir($('fs-path-input').value.trim()));
  $('fs-mkdir-btn').addEventListener('click', async () => {
    const name = prompt(`在 ${fsState.currentPath} 下新建子目录，请输入目录名称：`);
    if (!name || !name.trim()) return;
    try {
      const res = await api('/api/fs/mkdir', {
        method: 'POST',
        body: { parent: fsState.currentPath, name: name.trim() },
      });
      showToast(`已创建目录: ${res.path}`);
      await loadFsDir(fsState.currentPath);
      fsState.selectedPath = res.path;
      renderFsEntries();
      updateFsSelectedPreview();
    } catch (err) {
      showToast(err.message, 'err');
    }
  });
  $('fs-path-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); loadFsDir($('fs-path-input').value.trim()); }
  });
  $('fs-filter').addEventListener('input', renderFsEntries);
  $('fs-show-hidden').addEventListener('change', () => loadFsDir(fsState.currentPath));
  $('fs-pick-cur-btn').addEventListener('click', () => confirmFsSelection(true));
  $('fs-confirm-btn').addEventListener('click', () => confirmFsSelection(false));

  // ---- Strong Multi-Channel Job Completion Alerts ----
  (function initFaviconOrigin() {
    const lnk = document.querySelector('link[rel="icon"]');
    if (lnk) state.origFaviconHref = lnk.getAttribute('href') || '';
  })();

  function setFaviconState(kind) {
    const lnk = document.querySelector('link[rel="icon"]');
    if (!lnk) return;
    if (!kind || kind === 'default') {
      if (state.origFaviconHref) lnk.setAttribute('href', state.origFaviconHref);
      return;
    }
    const palette = {
      ok: { bg: '%2316a34a', sym: '%E2%9C%93' },     // green ✓
      err: { bg: '%23dc2626', sym: '%E2%9C%95' },    // red ✕
      warn: { bg: '%23d97706', sym: '!' },           // amber !
    }[kind];
    if (!palette) return;
    const svg = `data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='${palette.bg}'/%3E%3Ctext x='50%25' y='55%25' dominant-baseline='middle' text-anchor='middle' fill='white' font-family='sans-serif' font-weight='800' font-size='36'%3E${palette.sym}%3C/text%3E%3C/svg%3E`;
    lnk.setAttribute('href', svg);
  }

  function startTitleFlash(prefix, faviconKind) {
    stopTitleFlash();
    setFaviconState(faviconKind || 'ok');
    let tick = 0;
    document.title = `${prefix} · ${state.origTitle}`;
    state.titleFlashTimer = setInterval(() => {
      tick += 1;
      document.title = (tick % 2 === 1) ? `　${prefix}　` : `${prefix} · ${state.origTitle}`;
    }, 850);
  }

  function stopTitleFlash() {
    if (state.titleFlashTimer) {
      clearInterval(state.titleFlashTimer);
      state.titleFlashTimer = null;
    }
    document.title = state.origTitle;
    setFaviconState('default');
  }

  window.addEventListener('focus', stopTitleFlash);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) stopTitleFlash();
  });

  let sharedAudioCtx = null;
  function unlockSharedAudioCtx() {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      if (!sharedAudioCtx || sharedAudioCtx.state === 'closed') {
        sharedAudioCtx = new Ctx();
      }
      if (sharedAudioCtx.state === 'suspended') {
        sharedAudioCtx.resume().catch(() => {});
      }
      return sharedAudioCtx;
    } catch (_) {
      return null;
    }
  }
  ['click', 'keydown'].forEach((evt) => {
    document.addEventListener(evt, () => {
      if (sharedAudioCtx && sharedAudioCtx.state === 'suspended') {
        sharedAudioCtx.resume().catch(() => {});
      }
    }, { passive: true });
  });

  function playNotifySound(kind = 'ok') {
    const prefs = (state.user && state.user.preferences) || {};
    if (prefs.notify_sound === false) return;
    try {
      const ctx = unlockSharedAudioCtx();
      if (!ctx) return;
      const now = ctx.currentTime + 0.02;
      const seq = kind === 'err'
        ? [[440, 0.0, 0.14], [349, 0.18, 0.14], [293, 0.36, 0.28]]
        : (kind === 'warn'
          ? [[587, 0.0, 0.15], [587, 0.22, 0.18]]
          : [[523.25, 0.0, 0.13], [659.25, 0.14, 0.13], [783.99, 0.28, 0.26]]);
      seq.forEach(([freq, offset, dur]) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = kind === 'err' ? 'triangle' : 'sine';
        osc.frequency.setValueAtTime(freq, now + offset);
        gain.gain.setValueAtTime(0.001, now + offset);
        gain.gain.exponentialRampToValueAtTime(0.18, now + offset + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + offset);
        osc.stop(now + offset + dur + 0.02);
      });
    } catch (_) {}
  }

  function triggerDesktopNotification(title, body, jobId) {
    const prefs = (state.user && state.user.preferences) || {};
    if (prefs.notify_desktop === false) return false;
    if (typeof window.Notification === 'undefined' || Notification.permission !== 'granted') {
      return false;
    }
    try {
      const n = new Notification(title, {
        body,
        requireInteraction: true,
        tag: jobId ? `rk-job-${jobId}` : 'rk-notify',
      });
      n.onclick = () => {
        try { window.focus(); } catch (_) {}
        n.close();
        if (jobId && jobId !== '__test__') {
          switchView('jobs', { jobId });
        }
      };
      return true;
    } catch (_) {
      return false;
    }
  }

  let lastDoneModalJobId = '';
  function openJobDoneModal(job) {
    if (!job) return;
    lastDoneModalJobId = job.id || '';
    const ok = job.status === 'succeeded';
    const cancelled = job.status === 'cancelled';
    const badge = $('jdm-badge');
    if (ok) {
      badge.textContent = '构建与发布已完成';
      badge.className = 'badge badge-success';
    } else if (cancelled) {
      badge.textContent = '任务已中止';
      badge.className = 'badge badge-neutral';
    } else {
      badge.textContent = '任务执行失败';
      badge.className = 'badge badge-danger';
    }
    $('jdm-title').textContent = `${job.profile_name || '构建任务'} · ${formatJobMode(job.mode)}${job.dry_run ? ' (预检)' : ''}`;
    const metaLines = [
      `<div><strong>任务 ID：</strong><code class="mono">${escHtml(job.id || '-')}</code> · <strong>操作人：</strong>${escHtml(job.operator_display || '-')}</div>`,
      job.commit_msg ? `<div class="mt-4"><strong>版本说明：</strong>${escHtml(job.commit_msg)}</div>` : '',
      job.stage_label ? `<div class="mt-4"><strong>最终阶段：</strong>${escHtml(job.stage_label)}${typeof job.exit_code === 'number' ? ` (退出码 ${job.exit_code})` : ''}</div>` : '',
    ].filter(Boolean);
    $('jdm-summary').innerHTML = metaLines.join('');

    const archEl = $('jdm-archive');
    const gotoArchBtn = $('jdm-goto-archives');
    if (job.archive_info && job.archive_info.dir) {
      archEl.innerHTML = `已生成发布归档：<code class="mono">${escHtml(job.archive_info.dir)}</code>`;
      archEl.classList.remove('hidden');
      gotoArchBtn.classList.remove('hidden');
    } else if (job.base_init_result && job.base_init_result.base_image) {
      const br = job.base_init_result;
      archEl.innerHTML = `分支 <code>${escHtml(br.branch)}</code> 底座已就绪：<code>${escHtml(br.base_image)}</code> (${escHtml(br.commit)})`;
      archEl.classList.remove('hidden');
      gotoArchBtn.classList.add('hidden');
    } else if (job.smb_publish_result && job.smb_publish_result.target_unc) {
      const sr = job.smb_publish_result;
      archEl.innerHTML = `公用服务器路径：<code class="mono">${escHtml(sr.target_unc)}</code> · 镜像：<code class="mono">${escHtml(sr.image_filename)}</code> <button type="button" class="btn btn-primary btn-xs" style="margin-left:8px" onclick="window._copyText('${escJsAttr(sr.target_unc)}','已复制公用服务器 Windows 路径')">复制路径</button>`;
      archEl.classList.remove('hidden');
      gotoArchBtn.classList.add('hidden');
    } else {
      archEl.classList.add('hidden');
      gotoArchBtn.classList.add('hidden');
    }
    $('jdm-goto-job').classList.toggle('hidden', !job.id || job.id === '__test__');
    $('job-done-modal').classList.remove('hidden');
  }

  $('jdm-close').addEventListener('click', () => {
    $('job-done-modal').classList.add('hidden');
    stopTitleFlash();
  });
  $('jdm-goto-job').addEventListener('click', () => {
    $('job-done-modal').classList.add('hidden');
    stopTitleFlash();
    if (lastDoneModalJobId && lastDoneModalJobId !== '__test__') {
      switchView('jobs', { jobId: lastDoneModalJobId });
    }
  });
  $('jdm-goto-archives').addEventListener('click', () => {
    $('job-done-modal').classList.add('hidden');
    stopTitleFlash();
    switchView('archives');
  });

  function notifyJobEvent(job, eventKind) {
    if (!job || !job.id || !eventKind) return;
    const dedupKey = `${job.id}:${eventKind}`;
    if (state.notifiedEvents.has(dedupKey)) return;
    state.notifiedEvents.add(dedupKey);

    const prefs = (state.user && state.user.preferences) || {};
    const allowVisual = prefs.notify_desktop !== false;
    const modeLabel = formatJobMode(job.mode);

    if (eventKind === 'waiting_input') {
      playNotifySound('warn');
      if (allowVisual) {
        startTitleFlash('【⚠ 等待确认】', 'warn');
        triggerDesktopNotification(
          `[rootfs-kit] 任务等待交互确认`,
          `${job.profile_name} (${modeLabel}) 检测到残留文件，需要您的决定`,
          job.id
        );
      }
      showToast(`⚠ 任务 ${job.profile_name} 正在等待您的交互确认`, 'warn');
      return;
    }

    const isOk = eventKind === 'succeeded';
    const isCancel = eventKind === 'cancelled';
    const soundKind = isOk ? 'ok' : 'err';
    const prefix = isOk ? '【✓ 构建完成】' : (isCancel ? '【■ 任务中止】' : '【✕ 构建失败】');
    const favKind = isOk ? 'ok' : (isCancel ? 'warn' : 'err');
    const notifTitle = isOk
      ? `[rootfs-kit] ✓ 构建完成：${job.profile_name}`
      : (isCancel ? `[rootfs-kit] 任务已中止：${job.profile_name}` : `[rootfs-kit] ✕ 构建失败：${job.profile_name}`);
    const notifBody = [
      `${modeLabel}${job.dry_run ? ' (预检)' : ''}`,
      job.archive_info && job.archive_info.dir ? `归档: ${job.archive_info.dir}` : (job.commit_msg || ''),
    ].filter(Boolean).join(' · ');

    playNotifySound(soundKind);
    if (allowVisual) {
      startTitleFlash(prefix, favKind);
      triggerDesktopNotification(notifTitle, notifBody, job.id);
      openJobDoneModal(job);
    }
  }

  function reconcileJobNotifications(jobs) {
    const list = jobs || [];
    if (!state.jobsSeeded) {
      list.forEach((j) => {
        if (j && j.id) state.knownJobStatuses.set(j.id, j.status);
      });
      state.jobsSeeded = true;
      return;
    }
    const isActive = (st) => st === 'running' || st === 'waiting_input';
    const isTerminal = (st) => st === 'succeeded' || st === 'failed' || st === 'cancelled';
    list.forEach((j) => {
      if (!j || !j.id) return;
      const prev = state.knownJobStatuses.get(j.id);
      if (prev && isActive(prev) && isTerminal(j.status)) {
        notifyJobEvent(j, j.status);
      } else if (prev === 'running' && j.status === 'waiting_input') {
        notifyJobEvent(j, 'waiting_input');
      }
      state.knownJobStatuses.set(j.id, j.status);
    });
  }

  function updateNotifyPermBtn() {
    const btn = $('btn-notify-perm');
    if (!btn) return;
    const supported = typeof window.Notification !== 'undefined';
    if (!supported) {
      btn.textContent = '🔔 强提醒已启用 (局域网 HTTP)';
      btn.title = '当前为局域网 HTTP 模式：提示音 + 标签页闪烁 + 图标变色 + 完成弹窗已自动启用；点击查看如何开启桌面弹窗';
      return;
    }
    if (Notification.permission === 'granted') {
      btn.textContent = '🔔 桌面强提醒已开启';
    } else if (Notification.permission === 'denied') {
      btn.textContent = '🔔 桌面通知被拒 (已启用页内强提醒)';
    } else {
      btn.textContent = '🔔 开启桌面强提醒';
    }
  }

  $('btn-notify-perm').addEventListener('click', async () => {
    const isSecure = Boolean(window.isSecureContext);
    if (typeof window.Notification === 'undefined' || !isSecure) {
      alert(
        '【局域网 HTTP 强提醒说明】\n\n' +
        '1. 当前已自动开启 4 重强提醒（无需权限，最小化/切标签页均有效）：\n' +
        '   • 任务结束或等待确认时播放提示音\n' +
        '   • 浏览器标签页标题持续闪烁（【✓ 构建完成】/【✕ 构建失败】）\n' +
        '   • 标签页图标切换为绿色 ✓ / 红色 ✕ / 黄色 !\n' +
        '   • 页面弹出持久完成提醒卡片（切回即可一眼看到结果）\n\n' +
        '2. 如还希望在 Windows/macOS 右下角弹出系统桌面横幅（Chrome/Edge 对非 HTTPS 局域网默认屏蔽 Notification API）：\n' +
        `   可在浏览器地址栏打开 chrome://flags/#unsafely-treat-insecure-origin-as-secure\n` +
        `   填入 ${window.location.origin} 并设为 Enabled 后重启浏览器即可。`
      );
      return;
    }
    try {
      const perm = await Notification.requestPermission();
      updateNotifyPermBtn();
      if (perm === 'granted') {
        showToast('✓ 已开启系统桌面强提醒（含提示音与标题闪烁）');
      } else {
        showToast('未授予桌面通知权限，仍将使用提示音 + 标签页闪烁 + 页面弹窗提醒', 'warn');
      }
    } catch (err) {
      showToast(`请求通知权限失败: ${err.message}`, 'err');
    }
  });

  $('btn-test-notify').addEventListener('click', () => {
    playNotifySound('ok');
    startTitleFlash('【✓ 测试提醒】', 'ok');
    triggerDesktopNotification(
      '[rootfs-kit] 提醒测试成功',
      '当后台构建完成或等待交互确认时，您将收到类似强提醒',
      '__test__'
    );
    openJobDoneModal({
      id: '__test__',
      profile_name: '提醒测试预览',
      mode: 'board',
      status: 'succeeded',
      operator_display: (state.user && (state.user.display_name || state.user.username)) || '当前用户',
      commit_msg: '此为任务完成强提醒预览：包含提示音 + 标签页标题闪烁 + 图标变色 + 页面完成卡片（若已开启桌面通知还会弹出系统横幅）。',
      stage_label: '全部阶段完成',
      exit_code: 0,
    });
  });

  // ---- In-App Packing & Cleanup Process Viewer ----
  function formatPipeBullet(text) {
    // Highlight Unix paths & filenames inside cleanup descriptions for clean wrapping
    return escHtml(text).replace(
      /(^|[\s：:（(、，,])(\/[A-Za-z0-9._\-\/*{},]+(?:\.[A-Za-z0-9_*]+)?)/g,
      '$1<code>$2</code>'
    );
  }

  function renderPipelineDocs() {
    const wrap = $('pipeline-content');
    const data = state.pipelineDocs;
    if (!wrap || !data) return;
    const q = ($('pipe-search').value || '').trim().toLowerCase();

    const matchText = (...parts) => !q || parts.join(' ').toLowerCase().includes(q);

    // 1. Storage & Backup Concepts (matching backend keys: name, where, when, purpose, note)
    const concepts = (data.concepts || []).filter((c) => matchText(c.name, c.when, c.where, c.purpose, c.note));
    const conceptsHtml = concepts.length ? `
      <div class="card">
        <div class="card-header">
          <div>
            <h3>一、备份、输出、发布归档与 Git 数据仓的区别</h3>
            <div class="small muted mt-4">每次构建涉及的 4 处存储位置与各自职责</div>
          </div>
          <span class="badge badge-info">${concepts.length} 项核心概念</span>
        </div>
        <div class="card-body">
          <div class="pipe-concept-grid">
            ${concepts.map((c) => `
              <div class="pipe-concept-card">
                <div class="pipe-concept-head">
                  <strong>${escHtml(c.name || '')}</strong>
                  <span class="badge badge-neutral">${escHtml(c.when || '')}</span>
                </div>
                <div class="small" style="line-height:1.6">${escHtml(c.purpose || '')}</div>
                <div class="pipe-path">${escHtml(c.where || '')}</div>
                ${c.note ? `<div class="pipe-concept-note">${escHtml(c.note)}</div>` : ''}
              </div>`).join('')}
          </div>
        </div>
      </div>` : '';

    // 2. Cleanup & Sealing Details
    const groups = (data.cleanup_groups || []).filter((g) => matchText(
      g.title, g.trigger, (g.removed || []).join(' '), (g.preserved || []).join(' ')
    ));
    const cleanupHtml = groups.length ? `
      <div class="card">
        <div class="card-header">
          <div>
            <h3>二、每次打包自动执行的清理与封包规则</h3>
            <div class="small muted mt-4">所有清理仅作用在宿主机打包暂存区（STAGE_DIR），<strong>不会破坏开发板当前正在运行的环境</strong></div>
          </div>
          <span class="badge badge-warn">${groups.length} 类规则</span>
        </div>
        <div class="card-body form-stack">
          ${groups.map((g) => `
            <div class="pipe-clean-card">
              <div class="pipe-clean-head">
                <strong>${escHtml(g.title)}</strong>
                <span class="badge badge-info pipe-trigger-badge">${escHtml(g.trigger)}</span>
              </div>
              <div class="pipe-clean-cols">
                <div class="pipe-clean-box is-rm">
                  <div class="small" style="color:var(--danger-fg);font-weight:600">✕ 会被清理 / 卸载 / 重置</div>
                  <ul>
                    ${(g.removed || []).map((r) => `<li>${formatPipeBullet(r)}</li>`).join('')}
                  </ul>
                </div>
                <div class="pipe-clean-box is-keep">
                  <div class="small" style="color:var(--success-fg);font-weight:600">✓ 明确保留 / 保护</div>
                  <ul>
                    ${(g.preserved || []).map((p) => `<li>${formatPipeBullet(p)}</li>`).join('')}
                  </ul>
                </div>
              </div>
            </div>`).join('')}
        </div>
      </div>` : '';

    // 3. Full Pipeline Steps (3-column grid: step tag | title | detail)
    const steps = (data.pipeline_steps || []).filter((s) => matchText(s.step, s.title, s.detail));
    const stepsHtml = steps.length ? `
      <div class="card">
        <div class="card-header">
          <div>
            <h3>三、完整构建与发布流水线（Step 0 ~ Step 9）</h3>
            <div class="small muted mt-4">按实际执行顺序展示每个阶段的作用与生效条件</div>
          </div>
          <span class="badge badge-neutral">${steps.length} 个阶段</span>
        </div>
        <div class="card-body">
          <div class="pipe-timeline">
            ${steps.map((s) => `
              <div class="pipe-step-row">
                <span class="pipe-step-tag">${escHtml(s.step)}</span>
                <strong>${escHtml(s.title)}</strong>
                <div class="muted">${escHtml(s.detail)}</div>
              </div>`).join('')}
          </div>
        </div>
      </div>` : '';

    // 4. Live Script Source Snippets
    const showCode = !q || matchText('seal_firstboot_remote_tools', 'sanitize_board_stage', data.script_path || '', data.sync_rule || '', data.seal_script_snippet || '', data.sanitize_script_snippet || '');
    const codeHtml = showCode ? `
      <div class="card">
        <div class="card-header">
          <div>
            <h3>四、当前服务器实际执行的封包清理脚本源码</h3>
            <div class="small muted mt-4">实时截取自 <code>${escHtml(data.script_path || 'scripts/release_build.sh')}</code>${data.sync_rule ? ` · ${escHtml(data.sync_rule)}` : ''}</div>
          </div>
        </div>
        <div class="card-body form-stack">
          <details class="advanced-box">
            <summary>查看 <code>seal_firstboot_remote_tools()</code>（远程软件卸载与首次开机指纹封包清理）</summary>
            <div class="advanced-body">
              <pre class="terminal terminal-compact">${escHtml(data.seal_script_snippet || '(未读取到源码)')}</pre>
            </div>
          </details>
          <details class="advanced-box">
            <summary>查看 <code>sanitize_board_stage()</code>（母机敏感残留探测、NetworkManager 与垃圾桶交互处理）</summary>
            <div class="advanced-body">
              <pre class="terminal terminal-compact">${escHtml(data.sanitize_script_snippet || '(未读取到源码)')}</pre>
            </div>
          </details>
        </div>
      </div>` : '';

    const combined = [conceptsHtml, cleanupHtml, stepsHtml, codeHtml].filter(Boolean).join('');
    wrap.innerHTML = combined || '<div class="card"><div class="card-body muted">未找到匹配的流程或清理项，请尝试其他关键词。</div></div>';
  }

  async function loadPipelineDocs(force = false) {
    const wrap = $('pipeline-content');
    if (state.pipelineDocs && !force) {
      renderPipelineDocs();
      return;
    }
    if (wrap) wrap.innerHTML = '<div class="card"><div class="card-body muted small">正在读取服务器构建流程与清理规则...</div></div>';
    try {
      state.pipelineDocs = await api('/api/pipeline-docs');
      renderPipelineDocs();
    } catch (err) {
      if (wrap) wrap.innerHTML = `<div class="alert alert-danger">${escHtml(err.message)}</div>`;
    }
  }

  $('btn-refresh-pipeline').addEventListener('click', () => loadPipelineDocs(true));
  $('pipe-search').addEventListener('input', renderPipelineDocs);
  $('btn-wiz-view-pipeline').addEventListener('click', () => switchView('pipeline'));

  // ---- Interactive Spotlight Onboarding Tour ----
  const TOUR_STEPS = [
    {
      selector: '.nav-list',
      view: 'dashboard',
      title: '欢迎使用 rootfs-kit 控制台',
      desc: '左侧导航栏包含 6 大核心模块：总览监控、4 步构建发布向导、实时任务日志、个人发布归档、打包流程与清理规则查阅，以及系统管理。',
    },
    {
      selector: '#btn-goto-wizard',
      view: 'dashboard',
      title: '一键开始构建发布',
      desc: '点击「+ 开始构建」（或点击下方任意 SDK Profile 卡片）即可进入分步向导，执行开发板直拉、本地镜像导入或 Git 离线还原。',
    },
    {
      selector: '#wiz-stepper',
      view: 'wizard',
      title: '4 步分步发布向导，告别漏选项',
      desc: '按「1. 环境与分支 → 2. 镜像来源 → 3. 构建与说明 → 4. 总览确认」依次配置；第 1 步支持像 VSCode 一样模糊搜索切换分支与管理底座，第 4 步统一核对后启动。',
    },
    {
      selector: '.nav-item[data-view="pipeline"]',
      view: null,
      title: '随时查阅打包流程与清理规则',
      desc: '想知道每次打包会自动清理哪些向日葵/ToDesk/WiFi/网络残留、以及「备份旧镜像 / 输出区 / 发布归档 / Git 仓」的区别？点这里直接查阅并支持关键词搜索。',
    },
    {
      selector: '.nav-item[data-view="jobs"]',
      view: null,
      title: '实时日志与后台完成强提醒',
      desc: '可把浏览器切到后台继续工作：当任务完成、失败或需要交互确认（如 NetworkManager / 垃圾桶处理）时，会自动响铃 + 标签页闪烁 + 变色图标 + 弹出结果卡片。',
    },
    {
      selector: '.nav-item[data-view="archives"]',
      view: null,
      title: '按账号隔离的发布归档中心',
      desc: '您编译产出的 update.img / rootfs.ext4 归档按个人账号独立存放，支持一键复制 Windows 文件管理器路径、浏览器直接预览 buildinfo 与 SHA256SUMS。',
    },
    {
      selector: '#btn-user-menu-toggle',
      view: null,
      title: '配置个人 Git / Gitea 凭据与偏好',
      desc: '点击左下角头像打开「个人偏好与 Git 凭据」，可加密保存您的 Gitea 用户名与 Personal Access Token（推荐仅勾选 repository 读写权限），后续拉取、建底座、自动推送将由后台自动临时改道 HTTP 鉴权，不修改磁盘 SSH 配置。',
    },
  ];

  const tourState = {
    active: false,
    stepIdx: 0,
    prevView: 'dashboard',
  };

  function getActiveViewName() {
    const active = document.querySelector('.view.active');
    return active ? active.id.replace(/^view-/, '') : 'dashboard';
  }

  function positionTourElements(targetEl) {
    const spot = $('tour-spotlight');
    const pop = $('tour-popover');
    if (!spot || !pop) return;
    const vw = window.innerWidth;
    const vh = window.innerHeight;

    if (!targetEl || targetEl.offsetParent === null) {
      spot.style.top = `${Math.round(vh / 2)}px`;
      spot.style.left = `${Math.round(vw / 2)}px`;
      spot.style.width = '0px';
      spot.style.height = '0px';
      pop.style.top = `${Math.max(20, Math.round((vh - pop.offsetHeight) / 2))}px`;
      pop.style.left = `${Math.max(16, Math.round((vw - pop.offsetWidth) / 2))}px`;
      return;
    }

    const r = targetEl.getBoundingClientRect();
    const pad = 8;
    const top = Math.max(4, r.top - pad);
    const left = Math.max(4, r.left - pad);
    const width = Math.min(vw - left - 4, r.width + pad * 2);
    const height = Math.min(vh - top - 4, r.height + pad * 2);
    spot.style.top = `${Math.round(top)}px`;
    spot.style.left = `${Math.round(left)}px`;
    spot.style.width = `${Math.round(Math.max(24, width))}px`;
    spot.style.height = `${Math.round(Math.max(24, height))}px`;

    const popW = pop.offsetWidth || 360;
    const popH = pop.offsetHeight || 200;
    const gap = 14;
    let pTop = top + height + gap;
    let pLeft = left;

    // Prefer right side for left-sidebar targets
    if (left < 240 && left + width + gap + popW < vw - 12) {
      pLeft = left + width + gap;
      pTop = Math.max(16, Math.min(vh - popH - 16, top));
    } else if (pTop + popH > vh - 16) {
      // Place above target if bottom overflows
      if (top - gap - popH >= 16) {
        pTop = top - gap - popH;
      } else {
        pTop = Math.max(16, vh - popH - 16);
      }
    }
    pLeft = Math.max(12, Math.min(vw - popW - 12, pLeft));
    pop.style.top = `${Math.round(pTop)}px`;
    pop.style.left = `${Math.round(pLeft)}px`;
  }

  async function renderTourStep(idx) {
    const step = TOUR_STEPS[idx];
    if (!step) return;
    tourState.stepIdx = idx;

    if (step.view && getActiveViewName() !== step.view) {
      await switchView(step.view);
    }

    $('tour-step-badge').textContent = `${idx + 1} / ${TOUR_STEPS.length}`;
    $('tour-title').textContent = step.title;
    $('tour-desc').textContent = step.desc;
    $('tour-prev-btn').disabled = idx === 0;
    $('tour-next-btn').textContent = idx === TOUR_STEPS.length - 1 ? '完成引导' : '下一步';

    const targetEl = step.selector ? document.querySelector(step.selector) : null;
    if (targetEl && typeof targetEl.scrollIntoView === 'function') {
      try { targetEl.scrollIntoView({ behavior: 'auto', block: 'center', inline: 'nearest' }); } catch (_) {}
    }
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        positionTourElements(step.selector ? document.querySelector(step.selector) : null);
      });
    });
    setTimeout(() => {
      if (tourState.active && tourState.stepIdx === idx) {
        positionTourElements(step.selector ? document.querySelector(step.selector) : null);
      }
    }, 260);
  }

  async function startOnboardingTour(manual = false) {
    if (!state.user || state.user.must_change_password) return;
    tourState.active = true;
    tourState.prevView = getActiveViewName();
    const curHide = Boolean(state.user.preferences && state.user.preferences.hide_onboarding_tour);
    $('tour-dont-show-chk').checked = manual ? curHide : false;
    $('tour-layer').classList.remove('hidden');
    await renderTourStep(0);
  }

  async function closeOnboardingTour() {
    if (!tourState.active) return;
    tourState.active = false;
    $('tour-layer').classList.add('hidden');
    const wantHide = $('tour-dont-show-chk').checked;
    const prevHide = Boolean(state.user && state.user.preferences && state.user.preferences.hide_onboarding_tour);
    if (state.user && wantHide !== prevHide) {
      try {
        const res = await api('/api/auth/preferences', {
          method: 'PUT',
          body: {
            display_name: state.user.display_name || state.user.username,
            git_name: state.user.git_name || '',
            git_email: state.user.git_email || '',
            preferences: {
              ...(state.user.preferences || {}),
              hide_onboarding_tour: wantHide,
            },
          },
        });
        state.user = res.user;
        showToast(wantHide ? '已记住：下次不再自动弹出新手引导（可随时在左下角菜单重开）' : '已开启下次登录自动显示新手引导');
      } catch (_) {}
    }
    if (tourState.prevView && getActiveViewName() !== tourState.prevView) {
      switchView(tourState.prevView);
    }
  }

  function maybeAutoStartOnboardingTour() {
    if (!state.user || state.user.must_change_password) return;
    const hide = Boolean(state.user.preferences && state.user.preferences.hide_onboarding_tour);
    if (hide) return;
    if (state.tourBootedForUser === state.user.username) return;
    state.tourBootedForUser = state.user.username;
    setTimeout(() => {
      if (!tourState.active && state.user && !state.user.must_change_password) {
        startOnboardingTour(false);
      }
    }, 420);
  }

  $('btn-open-tour').addEventListener('click', () => {
    closeUserMenu();
    startOnboardingTour(true);
  });
  $('tour-skip-btn').addEventListener('click', () => closeOnboardingTour());
  $('tour-prev-btn').addEventListener('click', () => {
    if (tourState.stepIdx > 0) renderTourStep(tourState.stepIdx - 1);
  });
  $('tour-next-btn').addEventListener('click', () => {
    if (tourState.stepIdx < TOUR_STEPS.length - 1) {
      renderTourStep(tourState.stepIdx + 1);
    } else {
      closeOnboardingTour();
    }
  });
  window.addEventListener('resize', () => {
    if (!tourState.active) return;
    const step = TOUR_STEPS[tourState.stepIdx];
    positionTourElements(step && step.selector ? document.querySelector(step.selector) : null);
  });
  document.addEventListener('keydown', (e) => {
    if (!tourState.active) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      closeOnboardingTour();
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      if (tourState.stepIdx < TOUR_STEPS.length - 1) renderTourStep(tourState.stepIdx + 1);
      else closeOnboardingTour();
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      if (tourState.stepIdx > 0) renderTourStep(tourState.stepIdx - 1);
    }
  });

  // ---- Version Badge & Release Changelog Modal ----
  function updateVersionBadges(ver) {
    if (!ver) return;
    state.appVersion = ver;
    const b1 = $('sidebar-version-btn');
    const b2 = $('login-version-btn');
    if (b1) b1.textContent = ver;
    if (b2) b2.textContent = ver;
  }

  function renderChangelogDetail(rel, isLatest) {
    const box = $('cl-detail');
    if (!box) return;
    if (!rel) {
      box.innerHTML = '<div class="muted small">暂无版本更新记录。</div>';
      return;
    }
    const secs = (rel.sections || []).map((sec) => {
      const cls = sec.kind === 'fix' ? 'is-fix' : 'is-feat';
      const icon = sec.kind === 'fix' ? '🛠' : '✨';
      return `
        <div class="cl-sec-card ${cls}">
          <div class="cl-sec-head">${icon} ${escHtml(sec.label || '更新内容')}</div>
          <ul class="cl-sec-list">
            ${(sec.items || []).map((it) => `<li>${escHtml(it)}</li>`).join('')}
          </ul>
        </div>`;
    }).join('');
    box.innerHTML = `
      <div class="cl-detail-head">
        <div class="inline-action" style="gap:8px;flex-wrap:wrap">
          <span class="cl-detail-ver">${escHtml(rel.version)}</span>
          ${isLatest ? '<span class="badge badge-success">当前最新</span>' : ''}
          ${rel.date ? `<span class="badge badge-neutral mono">${escHtml(rel.date)}</span>` : ''}
        </div>
        ${rel.title ? `<div class="cl-detail-title">${escHtml(rel.title)}</div>` : ''}
        ${rel.summary ? `<div class="cl-detail-summary">${escHtml(rel.summary)}</div>` : ''}
      </div>
      ${secs || '<div class="muted small">该版本无详细条目。</div>'}`;
    box.scrollTop = 0;
  }

  function renderChangelogList() {
    const listEl = $('cl-ver-list');
    const rels = (state.changelogData && state.changelogData.releases) || [];
    if (!rels.length) {
      listEl.innerHTML = '<div class="muted small" style="padding:10px">暂无版本记录</div>';
      renderChangelogDetail(null, false);
      return;
    }
    if (!state.selectedChangelogVer || !rels.some((r) => r.version === state.selectedChangelogVer)) {
      state.selectedChangelogVer = rels[0].version;
    }
    listEl.innerHTML = rels.map((r, idx) => `
      <button type="button" class="cl-ver-item ${r.version === state.selectedChangelogVer ? 'active' : ''}" data-ver="${escHtml(r.version)}">
        <div class="cl-ver-top">
          <span class="cl-ver-code">${escHtml(r.version)}</span>
          ${idx === 0 ? '<span class="badge badge-success">最新</span>' : ''}
        </div>
        <div class="cl-ver-date">${escHtml(r.date || '')}</div>
        <div class="cl-ver-sub" title="${escHtml(r.title || '')}">${escHtml(r.title || '')}</div>
      </button>`).join('');

    listEl.querySelectorAll('.cl-ver-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.selectedChangelogVer = btn.dataset.ver;
        renderChangelogList();
      });
    });

    const curIdx = rels.findIndex((r) => r.version === state.selectedChangelogVer);
    renderChangelogDetail(rels[curIdx >= 0 ? curIdx : 0], curIdx === 0);
  }

  async function openChangelogModal() {
    $('changelog-modal').classList.remove('hidden');
    if (!state.changelogData) {
      $('cl-ver-list').innerHTML = '<div class="muted small" style="padding:12px">加载中...</div>';
      $('cl-detail').innerHTML = '<div class="muted small">正在加载版本更新记录...</div>';
      try {
        const res = await api('/api/changelog');
        state.changelogData = res;
        if (res.current) updateVersionBadges(res.current);
      } catch (err) {
        $('cl-detail').innerHTML = `<div class="alert alert-danger">${escHtml(err.message)}</div>`;
        return;
      }
    }
    renderChangelogList();
  }

  $('sidebar-version-btn').addEventListener('click', openChangelogModal);
  $('login-version-btn').addEventListener('click', openChangelogModal);
  $('cl-close-btn').addEventListener('click', () => $('changelog-modal').classList.add('hidden'));
  $('changelog-modal').addEventListener('click', (e) => {
    if (e.target === $('changelog-modal')) $('changelog-modal').classList.add('hidden');
  });

  // ---- Optional First-Use Credentials Setup Modal (Git & Public SMB Server) ----
  function openCredSetupModal() {
    if (!state.user) return;
    const prefs = state.user.preferences || {};
    const hasGit = Boolean(state.user.has_git_http_password);
    const hasSmb = Boolean(state.user.has_smb_password);

    $('cs-git-user').value = prefs.git_push_user || '';
    $('cs-git-pass').value = '';
    $('cs-git-pass').placeholder = hasGit
      ? '已加密保存（留空保持不变）'
      : '可选：推荐填写仅含 repository 权限的 Gitea Access Token';
    const gb = $('cs-git-badge');
    gb.textContent = hasGit ? '✓ 已加密保存' : '未配置';
    gb.className = `badge ${hasGit ? 'badge-success' : 'badge-neutral'}`;

    $('cs-smb-server').value = prefs.smb_server || '';
    $('cs-smb-user').value = prefs.smb_user || '';
    $('cs-smb-pass').value = '';
    $('cs-smb-pass').placeholder = hasSmb ? '已加密保存（留空保持不变）' : '可选：个人 SMB 密码';
    const sb = $('cs-smb-badge');
    sb.textContent = hasSmb ? '✓ 已加密保存' : '未配置';
    sb.className = `badge ${hasSmb ? 'badge-success' : 'badge-neutral'}`;

    $('cs-dont-show-chk').checked = false;
    $('cs-error').classList.add('hidden');
    $('cred-setup-modal').classList.remove('hidden');
  }

  async function finishCredSetupModal(saveDismissOnly = false) {
    $('cred-setup-modal').classList.add('hidden');
    if (saveDismissOnly && $('cs-dont-show-chk').checked && state.user) {
      try {
        const res = await api('/api/auth/preferences', {
          method: 'PUT',
          body: {
            display_name: state.user.display_name || state.user.username,
            git_name: state.user.git_name || '',
            git_email: state.user.git_email || '',
            preferences: {
              ...(state.user.preferences || {}),
              dismissed_cred_setup: true,
            },
          },
        });
        state.user = res.user;
      } catch (_) {}
    }
    maybeAutoStartOnboardingTour();
  }

  function runFirstUseFlows() {
    if (!state.user || state.user.must_change_password) return;
    const prefs = state.user.preferences || {};
    const missingAny = !state.user.has_git_http_password || !state.user.has_smb_password;
    if (!prefs.dismissed_cred_setup && missingAny && state.credSetupBootedForUser !== state.user.username) {
      state.credSetupBootedForUser = state.user.username;
      setTimeout(() => {
        if (state.user && !state.user.must_change_password) {
          openCredSetupModal();
        }
      }, 320);
      return;
    }
    maybeAutoStartOnboardingTour();
  }

  $('cs-close-btn').addEventListener('click', () => finishCredSetupModal(true));
  $('cs-skip-btn').addEventListener('click', () => finishCredSetupModal(true));
  $('cs-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = $('cs-error');
    errEl.classList.add('hidden');
    if (!state.user) return;
    const gitUser = $('cs-git-user').value.trim();
    const gitPass = $('cs-git-pass').value;
    const smbSrv = $('cs-smb-server').value.trim();
    const smbUser = $('cs-smb-user').value.trim();
    const smbPass = $('cs-smb-pass').value;
    const dontShow = $('cs-dont-show-chk').checked;
    const filledBoth = Boolean((state.user.has_git_http_password || gitPass) && (state.user.has_smb_password || smbPass));
    try {
      const reqBody = {
        display_name: state.user.display_name || state.user.username,
        git_name: state.user.git_name || '',
        git_email: state.user.git_email || '',
        preferences: {
          ...(state.user.preferences || {}),
          git_push_user: gitUser || (state.user.preferences && state.user.preferences.git_push_user) || '',
          smb_server: smbSrv || (state.user.preferences && state.user.preferences.smb_server) || '',
          smb_user: smbUser || (state.user.preferences && state.user.preferences.smb_user) || '',
          dismissed_cred_setup: dontShow || filledBoth,
        },
      };
      if (gitPass) reqBody.git_http_password = gitPass;
      if (smbPass) reqBody.smb_password = smbPass;
      const res = await api('/api/auth/preferences', { method: 'PUT', body: reqBody });
      state.user = res.user;
      $('cs-git-pass').value = '';
      $('cs-smb-pass').value = '';
      applyUserPreferencesToWizard();
      bmUpdateCredVisibility();
      showToast('个人凭据已加密保存');
      await finishCredSetupModal(false);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- 4-Step SMB Public Server Publish Wizard ----
  const spState = {
    archive: null,
    step: 1,
    browsed: null,       // last /api/smb/browse response
    refsData: null,      // last /api/smb/suggest-names response
    refsLoadedFor: '',
    userEditedName: false,
    md5Cache: {},        // filename -> md5 hex
    browseSeq: 0,
    rootfsTitle: 'Rootfs 修改',
    rootfsIsRefMode: false,
  };

  function spShowError(msg) {
    const el = $('sp-error');
    if (!msg) {
      el.classList.add('hidden');
      el.textContent = '';
    } else {
      el.textContent = msg;
      el.classList.remove('hidden');
    }
  }

  function spRefreshCredSummary() {
    const prefs = (state.user && state.user.preferences) || {};
    const srv = $('sp-cred-server').value.trim() || prefs.smb_server || '';
    const usr = $('sp-cred-user').value.trim() || prefs.smb_user || '';
    const hasSaved = Boolean(state.user && state.user.has_smb_password);
    const hasTemp = Boolean($('sp-cred-pass').value);
    $('sp-cred-summary').textContent = (usr || srv) ? `${usr || '(未填用户)'}@${srv || '(未填服务器)'}` : '尚未配置个人 SMB 账号';
    const b = $('sp-cred-badge');
    if (hasTemp) {
      b.textContent = '已输入新密码';
      b.className = 'badge badge-info';
    } else if (hasSaved) {
      b.textContent = '个人凭据已加密保存';
      b.className = 'badge badge-success';
    } else {
      b.textContent = '未保存密码';
      b.className = 'badge badge-warn';
    }
  }

  function spAuthPayload(includeSave = false) {
    const body = {
      server: $('sp-cred-server').value.trim(),
      smb_user: $('sp-cred-user').value.trim(),
      smb_password: $('sp-cred-pass').value,
    };
    if (includeSave) {
      body.save_credentials = $('sp-cred-save').checked;
    }
    return body;
  }

  function spGetCurrentSourceMd5() {
    const srcFile = $('sp-source-file').value;
    if (!srcFile) return '';
    if (spState.md5Cache[srcFile]) return spState.md5Cache[srcFile];
    const fobj = ((spState.archive && spState.archive.files) || []).find((f) => f.name === srcFile);
    return (fobj && fobj.md5) || '';
  }

  function spBuildGitRestoreRefLine(archive) {
    const br = String((archive && archive.repo_branch) || '').replace(/\s*\(回溯\)\s*$/, '').trim();
    const sha = String((archive && archive.repo_commit) || '').trim();
    if (br && br !== 'none' && sha && sha !== 'none') return `沿用现有版本：${br} @ ${sha}`;
    if (br && br !== 'none') return `沿用现有版本：${br}`;
    if (sha && sha !== 'none') return `沿用现有版本：${sha}`;
    return '沿用现有版本（Git 离线还原）';
  }

  function spApplyRootfsNotesMode(useVersionRef) {
    const archive = spState.archive || {};
    const isGitRestore = archive.source_mode === 'from-git';
    const hasCommitMsg = Boolean((archive.commit_message || '').trim());
    const toggleBtn = $('sp-rootfs-toggle-mode-btn');
    const labelEl = $('sp-rootfs-label');

    spState.rootfsIsRefMode = Boolean(useVersionRef);
    if (spState.rootfsIsRefMode) {
      spState.rootfsTitle = 'Rootfs 版本';
      if (labelEl) labelEl.textContent = 'Rootfs 版本（Git 离线还原，默认写沿用版本）';
      $('sp-rootfs-notes').value = spBuildGitRestoreRefLine(archive);
      if (toggleBtn) {
        toggleBtn.textContent = '填入原提交说明';
        toggleBtn.classList.toggle('hidden', !hasCommitMsg);
      }
    } else {
      spState.rootfsTitle = 'Rootfs 修改';
      if (labelEl) labelEl.textContent = isGitRestore
        ? 'Rootfs 侧修改（已填入所还原版本的原提交说明）'
        : 'Rootfs 侧修改（默认预填归档 commit 说明）';
      $('sp-rootfs-notes').value = archive.commit_message || '';
      if (toggleBtn) {
        toggleBtn.textContent = '恢复为版本引用';
        toggleBtn.classList.toggle('hidden', !isGitRestore);
      }
    }
    spRenderChangelogPreview();
  }

  function spBuildChangelogPreviewText() {
    const k = ($('sp-kernel-notes').value || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
    const r = ($('sp-rootfs-notes').value || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
    const rTitle = spState.rootfsTitle || 'Rootfs 修改';
    const incMd5 = $('sp-include-md5').checked;
    const remoteName = $('sp-remote-name').value.trim();
    const md5Val = spGetCurrentSourceMd5();
    const blocks = [];
    if (k) {
      blocks.push(`【Kernel 修改】\n${k}`);
    }
    if (r) {
      blocks.push(`【${rTitle}】\n${r}`);
    }
    if (incMd5) {
      const md5Display = md5Val || '(发布时将自动计算并写入该镜像的 MD5)';
      if (remoteName) {
        blocks.push(`【镜像校验】\n文件：${remoteName}\nMD5：${md5Display}`);
      } else {
        blocks.push(`【镜像校验】\nMD5：${md5Display}`);
      }
    }
    if (!blocks.length) return '(未填写发布日志内容，发布时将跳过日志上传)';
    return blocks.join('\n\n');
  }

  function spRenderChangelogPreview() {
    const inc = $('sp-include-changelog').checked;
    const incMd5 = $('sp-include-md5').checked;
    $('sp-changelog-fields').classList.toggle('hidden', !inc);
    $('sp-md5-strip').classList.toggle('hidden', !inc || !incMd5);
    const md5Val = spGetCurrentSourceMd5();
    const calcBtn = $('sp-calc-md5-btn');
    if (inc && incMd5) {
      if (md5Val) {
        $('sp-md5-status').textContent = `✓ 已读取镜像 MD5: ${md5Val}`;
        calcBtn.classList.add('hidden');
      } else {
        $('sp-md5-status').textContent = 'ℹ 当前旧归档尚未生成 MD5SUMS，发布时将自动计算并写入（也可点击右侧提前计算预览）';
        calcBtn.classList.remove('hidden');
      }
    }
    const fn = ($('sp-changelog-name').value || '更新日志.txt').trim() || '更新日志.txt';
    $('sp-preview-fname').textContent = fn;
    $('sp-changelog-preview').textContent = spBuildChangelogPreviewText();
    spCheckConflicts();
  }

  function spGetSelectedExtraFiles() {
    const out = [];
    document.querySelectorAll('#sp-extra-files input[type="checkbox"]:checked').forEach((chk) => {
      out.push(chk.value);
    });
    return out;
  }

  function spCheckConflicts() {
    const warnEl = $('sp-conflict-warn');
    if (!warnEl) return;
    const existing = new Set(((spState.refsData && spState.refsData.existing_files) || []).map((f) => f.name));
    if (!existing.size) {
      warnEl.classList.add('hidden');
      return;
    }
    const planned = [];
    const rname = $('sp-remote-name').value.trim();
    if (rname) planned.push(rname);
    spGetSelectedExtraFiles().forEach((ef) => planned.push(ef));
    if ($('sp-include-changelog').checked && spBuildChangelogPreviewText() !== '(未填写发布日志内容，发布时将跳过日志上传)') {
      planned.push(($('sp-changelog-name').value || '更新日志.txt').trim() || '更新日志.txt');
    }
    const conflicts = planned.filter((nm) => existing.has(nm));
    if (conflicts.length) {
      $('sp-conflict-text').innerHTML = `<strong>⚠ 目标目录已存在同名文件：</strong><code>${escHtml(conflicts.join('、'))}</code>`;
      warnEl.classList.remove('hidden');
    } else {
      warnEl.classList.add('hidden');
    }
  }

  function spRenderDirList() {
    const data = spState.browsed;
    const listEl = $('sp-dir-list');
    if (!data) return;
    const q = ($('sp-dir-filter').value || '').trim().toLowerCase();
    const curUnc = $('sp-unc-input').value.trim();

    if (data.mode === 'shares') {
      const shares = (data.shares || []).filter((s) => !q || s.name.toLowerCase().includes(q));
      listEl.innerHTML = shares.length
        ? shares.map((s) => `
          <div class="sp-dir-row" data-share="${escHtml(s.name)}">
            <div class="inline-action" style="gap:8px;min-width:0">
              <span>🗂</span>
              <strong class="mono">${escHtml(s.name)}</strong>
              ${s.comment ? `<span class="small muted">${escHtml(s.comment)}</span>` : ''}
            </div>
            <span class="btn btn-ghost btn-xs">进入共享 →</span>
          </div>`).join('')
        : '<div class="muted small" style="padding:14px">未找到匹配的共享目录。</div>';
      listEl.querySelectorAll('.sp-dir-row[data-share]').forEach((row) => {
        row.addEventListener('click', () => {
          const unc = `\\\\${data.server}\\${row.dataset.share}`;
          $('sp-unc-input').value = unc;
          spBrowse(unc);
        });
      });
      return;
    }

    const dirs = (data.dirs || []).filter((d) => !q || d.name.toLowerCase().includes(q));
    const files = (data.files || []).filter((f) => !q || f.name.toLowerCase().includes(q));
    const rows = [];
    dirs.forEach((d) => {
      const childUnc = `${data.unc_path}\\${d.name}`;
      const isSel = curUnc === childUnc;
      rows.push(`
        <div class="sp-dir-row ${isSel ? 'selected' : ''}" data-unc="${escHtml(childUnc)}">
          <div class="inline-action" style="gap:8px;min-width:0;flex:1">
            <span>📁</span>
            <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(d.name)}">${escHtml(d.name)}</span>
          </div>
          <div class="inline-action" style="gap:8px;flex-shrink:0">
            <span class="small muted mono">${escHtml(d.mtime || '')}</span>
            <button type="button" class="btn btn-ghost btn-xs sp-enter-dir" data-unc="${escHtml(childUnc)}">打开</button>
          </div>
        </div>`);
    });
    files.forEach((f) => {
      rows.push(`
        <div class="sp-dir-row is-file">
          <div class="inline-action" style="gap:8px;min-width:0;flex:1">
            <span>📄</span>
            <span class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(f.name)}">${escHtml(f.name)}</span>
          </div>
          <span class="small muted mono">${formatBytes(f.size_bytes)} · ${escHtml(f.mtime || '')}</span>
        </div>`);
    });
    listEl.innerHTML = rows.length
      ? rows.join('')
      : '<div class="muted small" style="padding:14px">当前目录为空（可直接发布到此目录，或点击右上角「+ 新建文件夹」）。</div>';

    listEl.querySelectorAll('.sp-dir-row[data-unc]').forEach((row) => {
      row.addEventListener('click', () => {
        $('sp-unc-input').value = row.dataset.unc;
        spState.refsLoadedFor = '';
        spRenderDirList();
        $('sp-path-status').textContent = `已选定发布目录: ${row.dataset.unc}（双击可进入查看内部文件）`;
      });
      row.addEventListener('dblclick', () => {
        $('sp-unc-input').value = row.dataset.unc;
        spBrowse(row.dataset.unc);
      });
    });
    listEl.querySelectorAll('.sp-enter-dir').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        $('sp-unc-input').value = btn.dataset.unc;
        spBrowse(btn.dataset.unc);
      });
    });
  }

  async function spBrowse(targetUnc, saveCred = false) {
    spShowError('');
    const seq = ++spState.browseSeq;
    const listEl = $('sp-dir-list');
    if (spState.browsed) {
      listEl.classList.add('loading');
      $('sp-path-status').textContent = '正在读取公用服务器目录...';
    } else {
      listEl.innerHTML = '<div class="muted small" style="padding:14px">正在连接公用服务器并读取目录...</div>';
    }
    try {
      const body = {
        ...spAuthPayload(saveCred),
        unc_path: (targetUnc || '').trim(),
      };
      const res = await api('/api/smb/browse', { method: 'POST', body });
      if (seq !== spState.browseSeq) return;
      if (res.user) {
        state.user = res.user;
        $('sp-cred-pass').value = '';
      }
      if (res.server && !$('sp-cred-server').value.trim()) {
        $('sp-cred-server').value = res.server;
      }
      spRefreshCredSummary();
      spState.browsed = res;
      if (res.requested_unc && res.leaf_not_found) {
        $('sp-unc-input').value = res.requested_unc;
      } else if (res.unc_path) {
        $('sp-unc-input').value = res.unc_path;
      }

      // Breadcrumbs
      const bc = $('sp-breadcrumbs');
      bc.innerHTML = (res.breadcrumbs || []).map((c, idx) => `
        ${idx > 0 ? '<span class="muted">\\</span>' : ''}
        <button type="button" class="fs-crumb" data-unc="${escHtml(c.unc)}">${escHtml(c.label)}</button>
      `).join('');
      bc.querySelectorAll('.fs-crumb').forEach((btn) => {
        btn.addEventListener('click', () => {
          $('sp-unc-input').value = btn.dataset.unc;
          spBrowse(btn.dataset.unc);
        });
      });

      $('sp-up-btn').disabled = res.mode === 'shares';
      $('sp-mkdir-btn').disabled = res.mode === 'shares';

      const statusParts = [];
      if (res.mode === 'shares') {
        statusParts.push(`已连接 \\\\${res.server}，共 ${(res.shares || []).length} 个可用共享，请选择一个共享目录`);
      } else if (res.leaf_not_found) {
        statusParts.push(`ℹ 目标末级目录尚不存在（当前显示其上级目录内容）；可点击「+ 新建文件夹」立即创建，或直接下一步并在发布时自动创建。`);
      } else if (!res.exists) {
        statusParts.push(`ℹ 目标路径尚不存在，发布时将自动逐级创建。`);
      } else {
        const fc = (res.files || []).length;
        const dc = (res.dirs || []).length;
        statusParts.push(`✓ 目录已存在（${dc} 个子文件夹，${fc} 个文件）`);
      }
      if (res.free_bytes > 0) {
        statusParts.push(`剩余空间 ${formatBytes(res.free_bytes)}`);
      }
      $('sp-path-status').textContent = statusParts.join(' · ');
      spRenderDirList();
      listEl.scrollTop = 0;
    } catch (err) {
      if (seq !== spState.browseSeq) return;
      if (!spState.browsed) {
        listEl.innerHTML = `<div class="muted small" style="padding:14px">无法读取目录：${escHtml(err.message)}</div>`;
      }
      spShowError(err.message);
      if (err.message.includes('认证') || err.message.includes('用户名') || err.message.includes('密码')) {
        $('sp-cred-editor').classList.remove('hidden');
      }
    } finally {
      if (seq === spState.browseSeq) {
        listEl.classList.remove('loading');
      }
    }
  }

  async function spLoadReferences(force = false) {
    const targetUnc = $('sp-unc-input').value.trim();
    if (!targetUnc) return;
    if (!force && spState.refsLoadedFor === targetUnc && spState.refsData) {
      spRenderReferences();
      return;
    }
    const refBox = $('sp-ref-list');
    refBox.innerHTML = '<div class="muted small">正在扫描上一级目录的历史镜像命名作为参考...</div>';
    spShowError('');
    try {
      const a = spState.archive || {};
      const res = await api('/api/smb/suggest-names', {
        method: 'POST',
        body: {
          ...spAuthPayload(false),
          target_unc: targetUnc,
          fallback_stem: a.kernel_branch || a.profile_name || 'update',
        },
      });
      spState.refsData = res;
      spState.refsLoadedFor = targetUnc;
      if (res.target_unc) $('sp-unc-input').value = res.target_unc;
      if (!spState.userEditedName || force) {
        $('sp-remote-name').value = res.suggested_filename || '';
      }
      spRenderReferences();
      spCheckConflicts();
    } catch (err) {
      refBox.innerHTML = `<div class="small" style="color:var(--danger-fg)">参考扫描失败：${escHtml(err.message)}</div>`;
      spShowError(err.message);
    }
  }

  function spRenderReferences() {
    const res = spState.refsData;
    const refBox = $('sp-ref-list');
    if (!res) return;
    $('sp-ref-parent').textContent = res.parent_unc
      ? `参考目录: ${res.parent_unc}${res.target_exists ? '' : '（目标发布文件夹将于发布时自动创建）'}`
      : '';
    const refs = res.references || [];
    if (!refs.length) {
      refBox.innerHTML = '<div class="muted small">上一级目录下未扫描到历史 .img 镜像文件，已按分支/日期生成默认名称，可直接自定义。</div>';
      return;
    }
    refBox.innerHTML = refs.map((r) => `
      <div class="sp-ref-row">
        <div style="min-width:0;flex:1">
          <div class="mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(r.filename)}">
            <strong>${escHtml(r.filename)}</strong>
          </div>
          <div class="small muted">目录: ${escHtml(r.folder)} · ${formatBytes(r.size_bytes)} · ${escHtml(r.mtime || '')}</div>
        </div>
        <button type="button" class="btn btn-secondary btn-xs sp-use-ref" data-suggested="${escHtml(r.suggested)}">套用 (${escHtml(r.suggested)})</button>
      </div>`).join('');
    refBox.querySelectorAll('.sp-use-ref').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('sp-remote-name').value = btn.dataset.suggested;
        spState.userEditedName = true;
        spCheckConflicts();
        showToast(`已套用命名: ${btn.dataset.suggested}`);
      });
    });
  }

  function spRenderReview() {
    const a = spState.archive || {};
    const targetUnc = $('sp-unc-input').value.trim();
    const srcFile = $('sp-source-file').value;
    const srcObj = (a.files || []).find((f) => f.name === srcFile);
    const remoteName = $('sp-remote-name').value.trim();
    const extras = spGetSelectedExtraFiles();
    const incLog = $('sp-include-changelog').checked;
    const logName = ($('sp-changelog-name').value || '更新日志.txt').trim() || '更新日志.txt';
    const logPreview = spBuildChangelogPreviewText();
    const prefs = (state.user && state.user.preferences) || {};
    const smbUser = $('sp-cred-user').value.trim() || prefs.smb_user || '-';
    const willCreateDir = spState.refsData && !spState.refsData.target_exists;
    const overwrite = $('sp-overwrite').checked;

    $('sp-review-box').innerHTML = `
      <div class="review-card">
        <div class="review-card-head">
          <strong>发布目标与账号</strong>
          <button type="button" class="btn btn-ghost btn-xs sp-jump" data-goto="1">修改</button>
        </div>
        <div class="review-row"><span class="review-key">目标目录 (UNC)</span><span class="review-val mono">${escHtml(targetUnc)}</span></div>
        <div class="review-row"><span class="review-key">目录状态</span><span class="review-val">${willCreateDir ? '尚不存在（发布时自动创建）' : '已存在'}</span></div>
        <div class="review-row"><span class="review-key">使用个人 SMB 账号</span><span class="review-val mono">${escHtml(smbUser)}</span></div>
      </div>

      <div class="review-card">
        <div class="review-card-head">
          <strong>上传文件与重命名</strong>
          <button type="button" class="btn btn-ghost btn-xs sp-jump" data-goto="2">修改</button>
        </div>
        <div class="review-row"><span class="review-key">本地归档来源</span><span class="review-val mono">${escHtml(`${a.profile_name} / ${a.release} / ${srcFile}`)} ${srcObj ? `(${formatBytes(srcObj.size_bytes)})` : ''}</span></div>
        <div class="review-row"><span class="review-key">发布后文件名</span><span class="review-val mono">${escHtml(remoteName)}</span></div>
        ${extras.length ? `<div class="review-row"><span class="review-key">附加文件</span><span class="review-val mono">${escHtml(extras.join(', '))}</span></div>` : ''}
        ${overwrite ? '<div class="review-row"><span class="review-key">同名覆盖</span><span class="review-val" style="color:var(--warn-fg)">已确认允许覆盖同名文件</span></div>' : ''}
      </div>

      <div class="review-card">
        <div class="review-card-head">
          <strong>发布日志 (${escHtml(incLog ? logName : '不上传')})</strong>
          <button type="button" class="btn btn-ghost btn-xs sp-jump" data-goto="3">修改</button>
        </div>
        <div class="review-msg-box">${incLog ? escHtml(logPreview) : '<span class="muted">已取消上传更新日志</span>'}</div>
      </div>`;

    $('sp-review-box').querySelectorAll('.sp-jump').forEach((btn) => {
      btn.addEventListener('click', () => spSetStep(Number(btn.dataset.goto)));
    });
  }

  async function spSetStep(step) {
    const s = Math.max(1, Math.min(4, Number(step) || 1));
    spShowError('');
    if (s >= 2) {
      const unc = $('sp-unc-input').value.trim();
      const parts = unc.replace(/\//g, '\\').replace(/^\\+/, '').split('\\').filter(Boolean);
      if (!unc || parts.length < 2) {
        spShowError('请先在步骤 1 选择或粘贴有效的公用服务器目标目录（至少包含服务器地址与共享名，例如 \\\\192.168.x.x\\共享名\\目录）。');
        return;
      }
    }
    if (s >= 3) {
      if (!$('sp-remote-name').value.trim()) {
        spShowError('请先在步骤 2 填写发布后的镜像文件名。');
        return;
      }
    }
    spState.step = s;
    document.querySelectorAll('#sp-stepper .sp-step-btn').forEach((b) => {
      const n = Number(b.dataset.step);
      b.classList.toggle('active', n === s);
      b.classList.toggle('done', n < s);
    });
    document.querySelectorAll('#smb-publish-modal .sp-pane').forEach((p) => {
      p.classList.toggle('active', Number(p.dataset.step) === s);
    });
    $('sp-prev-btn').disabled = s === 1;
    $('sp-next-btn').classList.toggle('hidden', s === 4);
    $('sp-submit-btn').classList.toggle('hidden', s !== 4);

    const isGitRestore = Boolean(spState.archive && spState.archive.source_mode === 'from-git');
    const hintMap = {
      1: '步骤 1/4：支持粘贴 Windows 路径或浏览/新建目录',
      2: '步骤 2/4：已参考同级目录镜像命名，可修改日期或自定义',
      3: isGitRestore
        ? '步骤 3/4：当前归档为 Git 离线还原，Rootfs 已预填沿用版本（可按需切回原提交说明）'
        : '步骤 3/4：Kernel 可留空，Rootfs 已预填本次归档提交说明',
      4: '步骤 4/4：确认无误后将在后台上传，完成后自动强提醒',
    };
    $('sp-footer-hint').textContent = hintMap[s] || '';

    if (s === 2) {
      await spLoadReferences(false);
    } else if (s === 3) {
      spRenderChangelogPreview();
    } else if (s === 4) {
      spRenderReview();
    }
  }

  async function openSmbPublishModal(archive) {
    if (!archive) return;
    spState.archive = archive;
    spState.step = 1;
    spState.browsed = null;
    spState.refsData = null;
    spState.refsLoadedFor = '';
    spState.userEditedName = false;
    spState.md5Cache = {};
    spShowError('');

    $('sp-modal-title').textContent = `发布归档：${archive.profile_name} / ${archive.release}`;
    $('sp-modal-sub').textContent = `Kernel: ${archive.kernel_branch || '-'} @ ${archive.kernel_commit || '-'} · ROOTFS: ${archive.repo_branch || '-'} @ ${archive.repo_commit || '-'}`;

    const prefs = (state.user && state.user.preferences) || {};
    $('sp-cred-server').value = prefs.smb_server || '';
    $('sp-cred-user').value = prefs.smb_user || '';
    $('sp-cred-pass').value = '';
    $('sp-cred-save').checked = true;
    const hasSavedCred = Boolean(prefs.smb_user && state.user && state.user.has_smb_password);
    $('sp-cred-editor').classList.toggle('hidden', hasSavedCred);
    spRefreshCredSummary();

    const initUnc = prefs.smb_last_path || (prefs.smb_server ? `\\\\${prefs.smb_server}` : '');
    $('sp-unc-input').value = initUnc;
    $('sp-dir-filter').value = '';
    $('sp-path-status').textContent = '';

    // Populate source files (default update.img if present)
    const files = archive.files || [];
    const primaryCandidates = files.filter((f) => /\.(img|ext4|7z|zip|zst)$/i.test(f.name));
    const selList = primaryCandidates.length ? primaryCandidates : files;
    const srcSel = $('sp-source-file');
    srcSel.innerHTML = selList.map((f) => `<option value="${escHtml(f.name)}">${escHtml(f.name)} (${formatBytes(f.size_bytes)})</option>`).join('');
    const defPrimary = selList.find((f) => f.name === 'update.img') || selList[0];
    if (defPrimary) srcSel.value = defPrimary.name;

    // Extra optional files (e.g. rootfs.ext4, MD5SUMS)
    const extras = files.filter((f) => f.name !== (defPrimary && defPrimary.name) && /^(rootfs\.ext4|MD5SUMS|SHA256SUMS|buildinfo_entry\.txt)$/i.test(f.name));
    const exWrap = $('sp-extra-files-wrap');
    if (extras.length) {
      $('sp-extra-files').innerHTML = extras.map((f) => `
        <label class="inline-check small">
          <input type="checkbox" value="${escHtml(f.name)}" />
          <span class="mono">${escHtml(f.name)} (${formatBytes(f.size_bytes)})</span>
        </label>`).join('');
      $('sp-extra-files').querySelectorAll('input').forEach((chk) => {
        chk.addEventListener('change', spCheckConflicts);
      });
      exWrap.classList.remove('hidden');
    } else {
      $('sp-extra-files').innerHTML = '';
      exWrap.classList.add('hidden');
    }

    $('sp-remote-name').value = '';
    $('sp-overwrite').checked = false;
    $('sp-conflict-warn').classList.add('hidden');

    // Step 3 changelog defaults: Kernel blank, Rootfs prefilled from archive commit_message
    $('sp-include-changelog').checked = true;
    $('sp-include-md5').checked = true;
    $('sp-changelog-name').value = '更新日志.txt';
    $('sp-kernel-ref').textContent = archive.kernel_branch
      ? `参考分支: ${archive.kernel_branch}${archive.kernel_commit ? ` @ ${archive.kernel_commit}` : ''}`
      : '（无 SDK Kernel 信息）';
    $('sp-rootfs-ref').textContent = archive.repo_branch
      ? `来源分支: ${archive.repo_branch}${archive.repo_commit ? ` @ ${archive.repo_commit}` : ''}`
      : '（来源于当前归档提交说明）';
    $('sp-kernel-notes').value = '';
    spApplyRootfsNotesMode(archive.source_mode === 'from-git');

    $('smb-publish-modal').classList.remove('hidden');
    await spSetStep(1);
    if (hasSavedCred && initUnc) {
      spBrowse(initUnc, false);
    }
  }

  window._openSmbPublish = (profileSafe, release, operator) => {
    const found = (state.archivesItems || []).find(
      (a) => a.profile_safe === profileSafe && a.release === release && (a.operator || '') === (operator || '')
    );
    if (!found) {
      showToast('未找到对应归档条目，请先刷新列表', 'err');
      return;
    }
    openSmbPublishModal(found);
  };

  $('sp-close').addEventListener('click', () => $('smb-publish-modal').classList.add('hidden'));
  $('sp-toggle-cred-btn').addEventListener('click', () => $('sp-cred-editor').classList.toggle('hidden'));
  ['sp-cred-server', 'sp-cred-user', 'sp-cred-pass'].forEach((id) => {
    $(id).addEventListener('input', spRefreshCredSummary);
  });
  $('sp-cred-connect-btn').addEventListener('click', () => {
    const srv = $('sp-cred-server').value.trim();
    const cur = $('sp-unc-input').value.trim();
    spBrowse(cur || (srv ? `\\\\${srv}` : ''), $('sp-cred-save').checked);
  });
  $('sp-unc-go').addEventListener('click', () => spBrowse($('sp-unc-input').value.trim(), false));
  $('sp-unc-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      spBrowse($('sp-unc-input').value.trim(), false);
    }
  });
  $('sp-dir-filter').addEventListener('input', spRenderDirList);
  $('sp-up-btn').addEventListener('click', () => {
    if (spState.browsed && spState.browsed.parent_unc) {
      $('sp-unc-input').value = spState.browsed.parent_unc;
      spBrowse(spState.browsed.parent_unc);
    }
  });
  $('sp-mkdir-btn').addEventListener('click', async () => {
    if (!spState.browsed || spState.browsed.mode === 'shares') {
      showToast('请先进入具体的共享目录再新建文件夹', 'warn');
      return;
    }
    const todayPrefix = (() => {
      const d = new Date();
      return String(d.getFullYear()).slice(-2) + String(d.getMonth() + 1).padStart(2, '0') + String(d.getDate()).padStart(2, '0');
    })();
    const name = prompt(`在 ${spState.browsed.unc_path} 下新建文件夹：`, `${todayPrefix}_`);
    if (!name || !name.trim()) return;
    spShowError('');
    try {
      const res = await api('/api/smb/mkdir', {
        method: 'POST',
        body: {
          ...spAuthPayload(false),
          parent_unc: spState.browsed.unc_path,
          name: name.trim(),
        },
      });
      showToast(`已在公用服务器创建目录: ${res.name}`);
      $('sp-unc-input').value = res.unc_path;
      spState.refsLoadedFor = '';
      await spBrowse(res.unc_path);
    } catch (err) {
      spShowError(err.message);
    }
  });
  $('sp-rescan-refs-btn').addEventListener('click', () => spLoadReferences(true));
  $('sp-remote-name').addEventListener('input', () => {
    spState.userEditedName = true;
    spCheckConflicts();
  });
  $('sp-rootfs-toggle-mode-btn').addEventListener('click', () => {
    spApplyRootfsNotesMode(!spState.rootfsIsRefMode);
  });
  ['sp-include-changelog', 'sp-include-md5', 'sp-changelog-name', 'sp-kernel-notes', 'sp-rootfs-notes', 'sp-source-file'].forEach((id) => {
    $(id).addEventListener('input', spRenderChangelogPreview);
    $(id).addEventListener('change', spRenderChangelogPreview);
  });
  $('sp-calc-md5-btn').addEventListener('click', () => withBusyButton($('sp-calc-md5-btn'), '计算 MD5 中...', async () => {
    const a = spState.archive;
    const srcFile = $('sp-source-file').value;
    if (!a || !srcFile) return;
    spShowError('');
    try {
      const opParam = a.operator ? `&operator=${encodeURIComponent(a.operator)}` : '';
      const res = await api(`/api/archives/md5?profile=${encodeURIComponent(a.profile_safe)}&release=${encodeURIComponent(a.release)}&file=${encodeURIComponent(srcFile)}${opParam}`);
      spState.md5Cache[srcFile] = res.md5 || '';
      const fobj = (a.files || []).find((f) => f.name === srcFile);
      if (fobj && res.md5) fobj.md5 = res.md5;
      spRenderChangelogPreview();
      showToast(`已计算并缓存 MD5: ${res.md5}`);
    } catch (err) {
      spShowError(err.message);
    }
  }));
  document.querySelectorAll('#sp-stepper .sp-step-btn').forEach((btn) => {
    btn.addEventListener('click', () => spSetStep(Number(btn.dataset.step)));
  });
  $('sp-prev-btn').addEventListener('click', () => spSetStep(spState.step - 1));
  $('sp-next-btn').addEventListener('click', () => spSetStep(spState.step + 1));

  $('sp-submit-btn').addEventListener('click', () => withBusyButton($('sp-submit-btn'), '启动发布中...', async () => {
    spShowError('');
    const a = spState.archive;
    if (!a) return;
    const targetUnc = $('sp-unc-input').value.trim();
    const remoteName = $('sp-remote-name').value.trim();
    if (!targetUnc || !remoteName) {
      spShowError('请确认目标发布目录与发布镜像文件名均已填写。');
      return;
    }
    try {
      const res = await api('/api/smb/publish', {
        method: 'POST',
        body: {
          ...spAuthPayload(true),
          profile: a.profile_safe,
          release: a.release,
          operator: a.operator || '',
          source_file: $('sp-source-file').value,
          extra_files: spGetSelectedExtraFiles(),
          target_unc: targetUnc,
          remote_image_name: remoteName,
          include_changelog: $('sp-include-changelog').checked,
          include_md5: $('sp-include-md5').checked,
          changelog_filename: ($('sp-changelog-name').value || '更新日志.txt').trim() || '更新日志.txt',
          kernel_notes: $('sp-kernel-notes').value,
          rootfs_notes: $('sp-rootfs-notes').value,
          rootfs_title: spState.rootfsTitle || 'Rootfs 修改',
          overwrite: $('sp-overwrite').checked,
        },
      });
      if (res.user) state.user = res.user;
      $('sp-cred-pass').value = '';
      $('smb-publish-modal').classList.add('hidden');
      showToast(`已启动公用服务器发布任务 #${res.job.id}`);
      switchView('jobs', { jobId: res.job.id });
    } catch (err) {
      spShowError(err.message);
    }
  }));

  boot();
})();
