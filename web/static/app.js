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
    dashboardTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function escHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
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
  function renderAnsi(text) {
    const clean = String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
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
    $('btn-new-profile-cfg').classList.toggle('hidden', !isAdmin);

    if (state.user.must_change_password) {
      openChangePasswordModal(true);
      return;
    }
    $('chpw-modal').classList.add('hidden');
    loadDashboard();
    startDashboardPoll();
  }

  async function boot() {
    try {
      const st = await api('/api/auth/status');
      state.hostname = st.hostname || '';
      state.isRoot = Boolean(st.is_root);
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
      $('login-password').value = '';
      showApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  $('btn-logout').addEventListener('click', async () => {
    try { await api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
    state.user = null;
    $('chpw-modal').classList.add('hidden');
    showLogin(`构建机: ${state.hostname}`);
  });

  $('btn-open-chpw').addEventListener('click', () => openChangePasswordModal(false));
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
        loadDashboard();
        startDashboardPoll();
      }
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  });

  // ---- Navigation ----
  function switchView(name) {
    document.querySelectorAll('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.view === name));
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${name}`));
    if (name === 'dashboard') loadDashboard();
    if (name === 'wizard') initWizard();
    if (name === 'jobs') loadJobs();
    if (name === 'archives') loadArchives();
    if (name === 'configs') loadConfigsAndAdmin();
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
          <div class="job-row" onclick="window._openJob('${escHtml(j.id)}')">
            <div class="job-row-top">
              <strong>${escHtml(j.profile_name)}</strong>
              ${statusBadgeHtml(j.status)}
            </div>
            <div class="small muted mt-4">阶段: ${escHtml(j.stage_label)} · 操作人: ${escHtml(j.operator_display)}</div>
          </div>`).join('')
        : '<div class="muted small">当前没有正在运行的 Web 构建任务。</div>';

      // Disks
      const disks = d.disks || [];
      $('dash-disks').innerHTML = disks.map((dk) => {
        const cls = dk.used_pct >= 90 ? 'danger' : (dk.warn ? 'warn' : '');
        return `
          <div class="disk-item">
            <div class="disk-row">
              <span>${escHtml(dk.labels.join(' / '))}</span>
              <span class="mono">剩余 ${dk.free_gb} GB / ${dk.total_gb} GB</span>
            </div>
            <div class="bar-track"><div class="bar-fill ${cls}" style="width:${Math.min(100, dk.used_pct)}%"></div></div>
          </div>`;
      }).join('');

      // Profiles
      $('dash-profiles').innerHTML = state.profiles.length
        ? state.profiles.map((p) => {
          const busy = p.sdk_locked || p.repo_locked;
          return `
            <div class="profile-tile" onclick="window._selectProfileForWizard('${escHtml(p.id)}')">
              <div class="profile-tile-head">
                <div class="profile-tile-title">${escHtml(p.PROFILE_NAME)}</div>
                <span class="badge ${busy ? 'badge-warn' : 'badge-success'}">${busy ? '占用中' : '空闲'}</span>
              </div>
              <div class="small muted mt-4">${escHtml(p.PROFILE_DESC || p.file_name)}</div>
              <div class="mono small muted mt-8">芯片: ${escHtml(p.CHIP_FAMILY || '-')} · 数据仓: ${p.ROOTFS_REPO ? '已关联' : '未配置'}</div>
            </div>`;
        }).join('')
        : '<div class="card-body muted">profiles/ 下尚未找到 .local.conf 配置文件，请先在“配置与团队管理”中新建。</div>';

      // Recent Jobs
      const rj = d.recent_jobs || [];
      $('dash-recent-jobs').innerHTML = rj.length
        ? `<table>
            <thead><tr><th>任务ID</th><th>Profile</th><th>模式</th><th>操作人</th><th>状态</th><th>版本说明</th><th>时间</th></tr></thead>
            <tbody>
              ${rj.map((j) => `
                <tr style="cursor:pointer" onclick="window._openJob('${escHtml(j.id)}')">
                  <td class="mono small">${escHtml(j.id)}</td>
                  <td><strong>${escHtml(j.profile_name)}</strong></td>
                  <td class="small">${escHtml(j.mode)}${j.dry_run ? ' (预检)' : ''}</td>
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
    switchView('wizard');
    setTimeout(() => {
      if ($('wiz-profile').value !== profileId) {
        $('wiz-profile').value = profileId;
      }
      loadWizardProfileDetail(profileId);
    }, 50);
  };

  window._openJob = (jobId) => {
    switchView('jobs');
    setTimeout(() => selectJob(jobId), 80);
  };

  // ---- Wizard ----
  async function initWizard() {
    if (!state.profiles.length) {
      const d = await api('/api/profiles');
      state.profiles = d.profiles || [];
    }
    const sel = $('wiz-profile');
    const prev = sel.value;
    sel.innerHTML = state.profiles.map((p) =>
      `<option value="${escHtml(p.id)}">${escHtml(p.PROFILE_NAME)} — ${escHtml(p.PROFILE_DESC || p.file_name)}</option>`
    ).join('');
    if (prev && state.profiles.some((p) => p.id === prev)) {
      sel.value = prev;
    }
    if (sel.value) {
      await loadWizardProfileDetail(sel.value);
    }
    // Pre-fill Git author from logged-in user
    if (state.user) {
      if (!$('wiz-git-name').value && state.user.git_name) $('wiz-git-name').value = state.user.git_name;
      if (!$('wiz-git-email').value && state.user.git_email) $('wiz-git-email').value = state.user.git_email;
    }
  }

  function fillBranchSelect(selectEl, gitInfo) {
    if (!gitInfo || !gitInfo.is_git) {
      selectEl.innerHTML = '<option value="">(非 Git 仓库)</option>';
      selectEl.disabled = true;
      return;
    }
    selectEl.disabled = false;
    const opts = [];
    for (const b of gitInfo.local_branches || []) {
      const label = `${b.is_current ? '★ ' : ''}${b.name} (${b.tag}) @ ${b.commit}`;
      opts.push(`<option value="${escHtml(b.name)}" ${b.is_current ? 'selected' : ''}>${escHtml(label)}</option>`);
    }
    if ((gitInfo.remote_only_branches || []).length) {
      opts.push('<option disabled>── 远端独占分支 (检出将创建本地跟踪分支) ──</option>');
      for (const r of gitInfo.remote_only_branches) {
        opts.push(`<option value="${escHtml(r.ref)}">${escHtml(r.ref)} @ ${escHtml(r.commit)}</option>`);
      }
    }
    selectEl.innerHTML = opts.join('');
  }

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

    let html = `
      <div class="inline-action" style="justify-content:space-between;flex-wrap:wrap">
        <div><strong>.ko 同步规则预览</strong> <span class="muted">(${escHtml(ko.rule_source || '未配置')})</span></div>
        <div>
          <span class="badge badge-info">规则 ${ko.rule_count} 条</span>
          <span class="badge badge-success">就绪 ${ko.ok_count}</span>
          ${ko.miss_count ? `<span class="badge badge-warn">待编译/缺失 ${ko.miss_count}</span>` : ''}
        </div>
      </div>`;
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
    try {
      const detail = await api(`/api/profiles/${encodeURIComponent(profileId)}/detail`);
      state.currentProfileDetail = detail;
      const p = detail.profile;
      const kg = detail.kernel_git;
      const rg = detail.repo_git;

      $('wiz-profile-meta').innerHTML = `
        <span>SDK: <code class="mono">${escHtml(p.SDK_DIR || '无 SDK 独立模式')}</code></span>
        <span>数据仓: <code class="mono">${escHtml(p.ROOTFS_REPO || '未配置')}</code></span>
        <span>输出镜像: <code class="mono">${escHtml(p.SDK_ROOTFS_OUT || '默认')}</code></span>
        <span>执行用户: <code>${escHtml(p.SDK_USER)}</code></span>
      `;

      // Kernel Git
      if (kg && kg.is_git) {
        $('wiz-kernel-cur').textContent = `${kg.branch} @ ${kg.commit}  ${kg.commit_subject || ''}`;
        const dBadge = $('wiz-kernel-dirty');
        if (kg.dirty_count > 0) {
          dBadge.textContent = `${kg.dirty_count} 项未提交改动`;
          dBadge.className = 'badge badge-warn';
        } else {
          dBadge.textContent = '工作区干净';
          dBadge.className = 'badge badge-success';
        }
        $('btn-checkout-kernel').disabled = false;
      } else {
        $('wiz-kernel-cur').textContent = p.SDK_DIR ? '未检测到 Kernel Git 仓库' : '无 SDK 模式';
        $('wiz-kernel-dirty').className = 'badge hidden';
        $('btn-checkout-kernel').disabled = true;
      }
      fillBranchSelect($('wiz-kernel-select'), kg);

      // Repo Git
      const hasRepo = Boolean(rg && rg.is_git);
      if (hasRepo) {
        $('wiz-repo-cur').textContent = `${rg.branch} @ ${rg.commit}  ${rg.commit_subject || ''}`;
        const rBadge = $('wiz-repo-dirty');
        if (rg.dirty_count > 0) {
          rBadge.textContent = `${rg.dirty_count} 项未提交改动`;
          rBadge.className = 'badge badge-warn';
        } else {
          rBadge.textContent = '工作区干净';
          rBadge.className = 'badge badge-success';
        }
        $('btn-checkout-repo').disabled = false;
      } else {
        $('wiz-repo-cur').textContent = '未配置 ROOTFS_REPO';
        $('wiz-repo-dirty').className = 'badge hidden';
        $('btn-checkout-repo').disabled = true;
      }
      fillBranchSelect($('wiz-repo-select'), rg);

      // Default board
      if (p.DEFAULT_BOARD && !$('wiz-board-host').value) {
        $('wiz-board-host').value = p.DEFAULT_BOARD;
      }

      // Repo warning & local git author
      $('wiz-no-repo-warn').classList.toggle('hidden', hasRepo);
      if (rg && (rg.local_user_name || rg.local_user_email)) {
        $('wiz-repo-local-author').textContent = `仓库本地配置: ${rg.local_user_name} <${rg.local_user_email}>`;
      } else {
        $('wiz-repo-local-author').textContent = hasRepo ? '仓库本地 .git/config 未配置提交人' : '';
      }

      // Archive defaults
      $('wiz-archive-update').checked = String(p.ARCHIVE_UPDATE_IMG || '1') === '1';
      $('wiz-archive-rootfs').checked = String(p.ARCHIVE_ROOTFS_IMG || '0') === '1';

      renderKoPreview(detail.ko_preview);
      syncWizardVisibility();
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

    const skipExtract = $('wiz-no-extract').checked;
    const skipCommit = $('wiz-no-commit').checked;
    $('wiz-no-commit').disabled = skipExtract;
    $('wiz-auto-push').disabled = skipExtract || skipCommit;
    $('wiz-git-author-box').classList.toggle('hidden', skipExtract || skipCommit);
    $('wiz-git-push-cred').classList.toggle('hidden', skipExtract || skipCommit || !$('wiz-auto-push').checked);

    if (state.currentProfileDetail) {
      renderKoPreview(state.currentProfileDetail.ko_preview);
    }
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

  async function doCheckout(kind) {
    const pid = $('wiz-profile').value;
    const target = kind === 'kernel' ? $('wiz-kernel-select').value : $('wiz-repo-select').value;
    if (!pid || !target) return;
    if (!confirm(`确定要将 ${kind === 'kernel' ? 'SDK Kernel' : 'ROOTFS 数据仓'} 切换到分支 "${target}" 吗？`)) return;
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
  $('btn-checkout-kernel').addEventListener('click', () => doCheckout('kernel'));
  $('btn-checkout-repo').addEventListener('click', () => doCheckout('repo'));

  $('btn-test-board').addEventListener('click', async () => {
    const pid = $('wiz-profile').value || 'default';
    const host = $('wiz-board-host').value.trim();
    const pass = $('wiz-board-pass').value;
    const out = $('wiz-board-test-result');
    if (!host) { out.textContent = '请先输入板子 SSH 地址'; return; }
    out.textContent = '正在探测板子 SSH 连通性...';
    try {
      const r = await api(`/api/profiles/${encodeURIComponent(pid)}/test-board`, {
        method: 'POST',
        body: { board_host: host, board_password: pass },
      });
      out.textContent = `✓ 连通正常: ${r.hostname} | 内核 ${r.kernel} | ${r.os} | 根分区 ${r.root_df}${r.locked ? ' [⚠ 已被并发任务锁定]' : ''}`;
    } catch (err) {
      out.textContent = `✗ ${err.message}`;
    }
  });

  async function submitBuild(dryRun) {
    const errEl = $('wiz-error');
    errEl.classList.add('hidden');
    const payload = {
      profile_id: $('wiz-profile').value,
      mode: state.wizardMode,
      dry_run: dryRun,
      board_host: $('wiz-board-host').value.trim(),
      board_password: $('wiz-board-pass').value,
      board_img: $('wiz-board-img').value.trim(),
      output_path: $('wiz-output-path').value.trim(),
      build_uboot: $('wiz-build-uboot').checked,
      build_kernel: $('wiz-build-kernel').checked,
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
      git_push_user: $('wiz-git-push-user').value.trim(),
      git_push_password: $('wiz-git-push-pass').value,
      commit_msg: $('wiz-commit-msg').value.trim(),
    };

    try {
      const res = await api('/api/jobs', { method: 'POST', body: payload });
      // Clear ephemeral passwords immediately
      $('wiz-board-pass').value = '';
      $('wiz-git-push-pass').value = '';
      showToast(dryRun ? '已启动只读预检任务' : '已启动正式构建发布任务');
      switchView('jobs');
      await loadJobs();
      selectJob(res.job.id);
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove('hidden');
    }
  }

  $('btn-start-dryrun').addEventListener('click', () => submitBuild(true));
  $('btn-start-build').addEventListener('click', () => submitBuild(false));

  // ---- Jobs & Real-Time SSE Terminal ----
  async function loadJobs() {
    try {
      const res = await api('/api/jobs?limit=60');
      state.jobs = res.jobs || [];
      updateNavBadges(state.jobs);
      renderJobsList();
      if (!state.selectedJobId && state.jobs.length) {
        selectJob(state.jobs[0].id);
      }
    } catch (err) {
      showToast(err.message, 'err');
    }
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
          <div class="small muted mt-4">${escHtml(j.mode)}${j.dry_run ? ' · 预检' : ''} · ${escHtml(j.operator_display)}</div>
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
    $('jd-title').textContent = `${job.profile_name} · ${job.mode}${job.dry_run ? ' (预检)' : ''}`;
    $('jd-status-badge').outerHTML = statusBadgeHtml(job.status).replace('<span ', '<span id="jd-status-badge" ');
    $('jd-meta').textContent =
      `ID: ${job.id} | 操作人: ${job.operator_display} | Git 提交人: ${job.git_author || '未涉及/仓库本地'} | 开始: ${(job.created_at || '').replace('T', ' ')}`;
    $('jd-cmd').textContent = job.cmd_display || '';
    $('jd-download-log').href = `/api/jobs/${encodeURIComponent(job.id)}/log`;

    const canCancel = (job.status === 'running' || job.status === 'waiting_input') &&
      (state.user.role === 'admin' || state.user.username === job.operator);
    $('jd-cancel-btn').classList.toggle('hidden', !canCancel);

    // Stages pipeline
    const stages = job.stages_history || [];
    $('jd-stages').innerHTML = stages.map((st, idx) => {
      const isLast = idx === stages.length - 1;
      let cls = 'done';
      if (isLast && (job.status === 'running' || job.status === 'waiting_input')) cls = 'active';
      return `<span class="stage-pill ${cls}">${cls === 'done' ? '✓ ' : '● '}${escHtml(st.label || st.stage)}</span>`;
    }).join('');

    // Pending prompt
    if (job.status === 'waiting_input' && job.pending_prompt) {
      $('jd-prompt-title').textContent = job.pending_prompt.title || '需要交互确认';
      $('jd-prompt-banner').classList.remove('hidden');
    } else {
      $('jd-prompt-banner').classList.add('hidden');
      $('prompt-modal').classList.add('hidden');
    }

    // Archive banner
    const ab = $('jd-archive-banner');
    if (job.archive_info && job.archive_info.dir) {
      ab.innerHTML = `✓ 已生成发布归档：<code>${escHtml(job.archive_info.dir)}</code> <button class="btn btn-secondary btn-xs" style="margin-left:10px" onclick="window._gotoArchives()">前往下载</button>`;
      ab.classList.remove('hidden');
    } else {
      ab.classList.add('hidden');
    }
  }

  window._gotoArchives = () => switchView('archives');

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

    es.addEventListener('done', (e) => {
      const payload = JSON.parse(e.data);
      if (state.selectedJob) {
        Object.assign(state.selectedJob, payload);
        renderJobDetailHeader(state.selectedJob);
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
  async function loadArchives() {
    try {
      if (!state.profiles.length) {
        const pr = await api('/api/profiles');
        state.profiles = pr.profiles || [];
      }
      const sel = $('arch-profile-filter');
      const cur = sel.value;
      sel.innerHTML = '<option value="">全部 Profile</option>' + state.profiles.map((p) =>
        `<option value="${escHtml(p.profile_safe)}">${escHtml(p.PROFILE_NAME)}</option>`
      ).join('');
      if (cur) sel.value = cur;

      const q = sel.value ? `?profile=${encodeURIComponent(sel.value)}` : '';
      const res = await api(`/api/archives${q}`);
      const items = res.archives || [];
      const wrap = $('archives-list');
      if (!items.length) {
        wrap.innerHTML = '<div class="card"><div class="card-body muted">当前未发现发布归档记录。</div></div>';
        return;
      }
      wrap.innerHTML = items.map((a) => `
        <div class="archive-card">
          <div class="archive-head">
            <div>
              <div class="job-title-row">
                <strong>${escHtml(a.profile_name)} / <span class="mono">${escHtml(a.release)}</span></strong>
                ${a.is_latest ? '<span class="badge badge-success">LATEST</span>' : ''}
                ${a.is_backup ? '<span class="badge badge-warn">覆盖前备份</span>' : '<span class="badge badge-info">正式发布</span>'}
              </div>
              <div class="mt-4">${escHtml(a.commit_message || '(无版本说明)')}</div>
              <div class="small muted mono mt-4">
                Kernel: ${escHtml(a.kernel_branch || '-')} @ ${escHtml(a.kernel_commit || '-')} (${escHtml(a.kernel_version || '-')})
                · ROOTFS: ${escHtml(a.repo_branch || '-')} @ ${escHtml(a.repo_commit || '-')}
                ${a.board_host ? `· 板子: ${escHtml(a.board_host)}` : ''}
              </div>
            </div>
            <div class="small mono muted">总计 ${formatBytes(a.total_bytes)}</div>
          </div>
          <div class="archive-files">
            ${(a.files || []).map((f) => {
              const dlUrl = `/api/archives/download?profile=${encodeURIComponent(a.profile_safe)}&release=${encodeURIComponent(a.release)}&file=${encodeURIComponent(f.name)}`;
              const fullUrl = `${window.location.origin}${dlUrl}`;
              return `
                <div class="archive-file-row">
                  <div>
                    <strong class="mono">${escHtml(f.name)}</strong>
                    <span class="small muted"> · ${formatBytes(f.size_bytes)}</span>
                    ${f.sha256 ? `<div class="small mono muted">SHA256: ${escHtml(f.sha256)}</div>` : ''}
                  </div>
                  <div class="header-actions">
                    ${f.sha256 ? `<button class="btn btn-ghost btn-xs" onclick="window._copyText('${escHtml(f.sha256)}','已复制 SHA-256')">复制 SHA256</button>` : ''}
                    <a class="btn btn-primary btn-xs" href="${dlUrl}" download="${escHtml(f.name)}">下载文件</a>
                  </div>
                </div>`;
            }).join('')}
          </div>
        </div>`).join('');
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  window._copyText = async (txt, msg) => {
    try {
      await navigator.clipboard.writeText(txt);
      showToast(msg || '已复制');
    } catch (_) {
      showToast('浏览器不支持剪贴板直写，请手动复制', 'err');
    }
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
      listEl.innerHTML = state.configs.map((c) => `
        <button class="cfg-item ${c.key === state.selectedConfigKey ? 'active' : ''}" data-key="${escHtml(c.key)}">
          <div><strong>${escHtml(c.name)}</strong></div>
          <div class="small muted">${c.kind === 'profile' ? 'SDK Profile' : '分支 .ko 规则'}${c.exists ? '' : ' (尚未创建)'}</div>
        </button>`).join('');
      listEl.querySelectorAll('.cfg-item').forEach((b) => {
        b.addEventListener('click', () => openConfigFile(b.dataset.key));
      });
      if (!state.selectedConfigKey && state.configs.length) {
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
      const canWrite = state.user.role === 'admin' && res.writable;
      $('cfg-textarea').readOnly = !canWrite;
      $('btn-save-cfg').classList.toggle('hidden', !canWrite);
      $('cfg-readonly-tip').classList.toggle('hidden', canWrite);
    } catch (err) {
      showToast(err.message, 'err');
    }
  }

  $('btn-new-profile-cfg').addEventListener('click', () => {
    const raw = prompt('请输入新 Profile 名称（将创建 profiles/<名称>.local.conf，例如 rk3568-clientA）：');
    if (!raw) return;
    const clean = raw.trim().replace(/\.local\.conf$/i, '').replace(/\.conf$/i, '');
    if (!/^[A-Za-z0-9._-]+$/.test(clean)) {
      showToast('名称仅允许字母、数字、点、下划线和连字符', 'err');
      return;
    }
    const key = `profile:${clean}.local.conf`;
    state.selectedConfigKey = key;
    $('cfg-cur-title').textContent = `${key} (新建)`;
    $('cfg-cur-path').textContent = `profiles/${clean}.local.conf`;
    $('cfg-textarea').readOnly = false;
    $('cfg-textarea').value =
`PROFILE_NAME="${clean}"
PROFILE_DESC="${clean} SDK 配置"
CHIP_FAMILY="rk3588"

SDK_DIR=""
SDK_USER=""
ROOTFS_REPO=""
SDK_ROOTFS_OUT=""
SDK_KERNEL_GIT_DIR=""
SDK_UPDATE_IMG_PATH=""

SDK_BUILD_UBOOT_CMD="./build.sh uboot"
SDK_BUILD_KERNEL_CMD="./build.sh kernel"
SDK_BUILD_FIRMWARE_CMD="./build.sh firmware"
SDK_BUILD_UPDATEIMG_CMD="./build.sh updateimg"

KO_SYNC_BRANCH_MAP=(
)
KO_SYNC_MAP=(
)
KO_SYNC_STRICT=0

WORK_BASE="/tmp/rootfs_kit_work"
RELEASE_OUT_DIR=""
ARCHIVE_UPDATE_IMG=1
ARCHIVE_ROOTFS_IMG=0
DEFAULT_BOARD=""
`;
    $('btn-save-cfg').classList.remove('hidden');
    $('cfg-readonly-tip').classList.add('hidden');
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
          <thead><tr><th>用户名</th><th>显示名</th><th>角色</th><th>绑定 Git 身份</th><th>密码状态</th><th>操作</th></tr></thead>
          <tbody>
            ${users.map((u) => `
              <tr>
                <td class="mono"><strong>${escHtml(u.username)}</strong></td>
                <td>${escHtml(u.display_name)}</td>
                <td><span class="badge ${u.role === 'admin' ? 'badge-warn' : 'badge-info'}">${escHtml(u.role)}</span></td>
                <td class="small mono">${u.git_name || u.git_email ? escHtml(`${u.git_name} <${u.git_email}>`) : '<span class="muted">未绑定</span>'}</td>
                <td>${u.must_change_password ? '<span class="badge badge-warn">首次登录需改密</span>' : '<span class="badge badge-success">正常</span>'}</td>
                <td>
                  <button class="btn btn-ghost btn-xs" onclick="window._editUser('${escHtml(u.username)}')">编辑</button>
                  ${u.username !== state.user.username ? `<button class="btn btn-danger btn-xs" onclick="window._delUser('${escHtml(u.username)}')">删除</button>` : ''}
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
      await api('/api/users', {
        method: 'POST',
        body: {
          username: $('uf-username').value.trim(),
          display_name: $('uf-display').value.trim(),
          role: $('uf-role').value,
          git_name: $('uf-git-name').value.trim(),
          git_email: $('uf-git-email').value.trim(),
          password: $('uf-password').value,
        },
      });
      $('uf-password').value = '';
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

  boot();
})();
