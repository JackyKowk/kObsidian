/* kObsidian —— 管理后台前端（无构建，原生 JS） */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const esc = (s) =>
  String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtTime = (ts) => {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};
const fmtSize = (n) => {
  if (!n) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
};

const state = { me: null, meta: null, overview: null, vaults: [] };

/* 全局异常兜底：把脚本错误显性化，避免界面"点了没反应" */
window.addEventListener('unhandledrejection', (e) => {
  const msg = (e.reason && (e.reason.message || e.reason)) || '未知错误';
  if (document.body) toast(`操作失败：${msg}`, 'err');
  console.error('[kobs]', e.reason);
});
window.addEventListener('error', (e) => {
  if (e.message) console.error('[kobs]', e.message);
});

function toast(msg, kind = '') {
  const box = $('#toast');
  const el = document.createElement('div');
  el.className = `t ${kind}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3600);
}

async function api(path, opts = {}) {
  const { method = 'GET', body, query } = opts;
  let url = path;
  if (query) {
    const qs = new URLSearchParams(Object.entries(query).filter(([, v]) => v !== undefined && v !== null && v !== ''));
    if ([...qs].length) url += (url.includes('?') ? '&' : '?') + qs;
  }
  const init = { method, headers: {}, credentials: 'same-origin' };
  if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  const res = await fetch(url, init);
  if (res.status === 204) return {};
  let data = {};
  try { data = await res.json(); } catch (e) { /* empty */ }
  if (!res.ok) {
    if (res.status === 401 && !path.includes('/auth/login')) { boot(); }
    throw new Error(data.error || data.detail || `请求失败 (${res.status})`);
  }
  return data;
}

/* ------------------------------------------------------------------ */
/* 登录 */
/* ------------------------------------------------------------------ */
function renderLogin(msg = '') {
  document.body.innerHTML = `
  <div class="login-wrap">
    <form class="login-card" id="loginForm">
      <div class="brand"><div class="logo">K</div><div class="brand-name">kObsidian</div></div>
      <div class="brand-sub">企业知识库管理后台 · 多 Vault · 权限 · 同步 · AI</div>
      ${msg ? `<div class="warnbox" style="margin-bottom:14px">${esc(msg)}</div>` : ''}
      <label class="field"><span>用户名</span><input type="text" id="lgUser" autocomplete="username" required /></label>
      <label class="field"><span>口令</span><input type="password" id="lgPass" autocomplete="current-password" required /></label>
      <button class="btn primary" style="width:100%;justify-content:center;padding:10px" type="submit">登录</button>
      <div class="hint" style="margin-top:14px;text-align:center">会话基于 HttpOnly Cookie，12 小时有效</div>
    </form>
  </div>
  <div id="toast" class="toast"></div>`;
  $('#loginForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await api('/api/v1/auth/login', { method: 'POST', body: { username: $('#lgUser').value, password: $('#lgPass').value } });
      await boot();
    } catch (err) { toast(err.message, 'err'); }
  });
}

/* ------------------------------------------------------------------ */
/* 外壳 */
/* ------------------------------------------------------------------ */
const NAV = [
  ['#/overview', '概览', '▦', false],
  ['#/pipeline', 'AI 编排', '⬢', false],
  ['#/users', '用户与权限', '☰', true],
  ['#/browse', '知识库浏览', '▤', false],
  ['#/search', '全文检索', '⌕', false],
  ['#/maintenance', '维护巡检', '⚑', false],
  ['#/sync', '同步与索引', '⟳', true],
  ['#/audit', '审计日志', '≡', true],
  ['#/me', '账号设置', '◍', false],
];

function shell(active, title, sub) {
  const isAdmin = state.me?.role === 'admin';
  const nav = NAV.filter((n) => !n[3] || isAdmin)
    .map(([href, label, ico]) => `<a href="${href}" class="${href === active ? 'active' : ''}"><span class="ico">${ico}</span>${label}</a>`)
    .join('');
  document.body.innerHTML = `
  <div class="shell">
    <aside class="sidebar">
      <div class="brand"><div class="logo">K</div><div><div class="brand-name">kObsidian</div>
        <div class="brand-sub" style="margin:0">知识库管理台</div></div></div>
      <nav class="nav">${nav}</nav>
      <div class="sidebar-foot">
        <div>${esc(state.me?.display_name || state.me?.username || '')}</div>
        <div class="tag ${isAdmin ? 'blue' : ''}" style="margin-top:6px">${esc(state.me?.role || '')}</div>
        <a href="#" id="logout" style="display:block;margin-top:10px">退出登录</a>
        <div style="margin-top:10px;opacity:.55">v${esc(state.meta?.version || '')}</div>
      </div>
    </aside>
    <div class="main">
      <header class="topbar">
        <div><h1>${esc(title)}</h1>${sub ? `<div class="sub">${esc(sub)}</div>` : ''}</div>
        <div class="toolbar" style="margin:0" id="topActions"></div>
      </header>
      <div class="content" id="view"></div>
    </div>
  </div>
  <div id="toast" class="toast"></div>`;
  $('#logout').addEventListener('click', async (e) => {
    e.preventDefault();
    await api('/api/v1/auth/logout', { method: 'POST' });
    state.me = null;
    boot();
  });
}

function modal(title, bodyHtml, footHtml = '', wide = false) {
  const mask = document.createElement('div');
  mask.className = 'mask';
  mask.innerHTML = `<div class="modal ${wide ? 'wide' : ''}">
      <div class="modal-head"><h3>${esc(title)}</h3><button class="x">×</button></div>
      <div class="modal-body">${bodyHtml}</div>
      ${footHtml ? `<div class="modal-foot">${footHtml}</div>` : ''}
    </div>`;
  mask.addEventListener('click', (e) => { if (e.target === mask || e.target.classList.contains('x')) mask.remove(); });
  document.body.appendChild(mask);
  return mask;
}

function drawer(title, bodyHtml) {
  const mask = document.createElement('div');
  mask.className = 'mask';
  mask.style.placeItems = 'stretch';
  mask.style.padding = '0';
  mask.innerHTML = `<div class="drawer">
      <div class="modal-head"><h3>${esc(title)}</h3><button class="x">×</button></div>
      <div class="modal-body">${bodyHtml}</div>
    </div>`;
  mask.addEventListener('click', (e) => { if (e.target === mask || e.target.classList.contains('x')) mask.remove(); });
  document.body.appendChild(mask);
  return mask.querySelector('.drawer');
}

/* ------------------------------------------------------------------ */
/* 路由 */
/* ------------------------------------------------------------------ */
const ROUTES = {
  '#/overview': viewOverview,
  '#/pipeline': viewPipeline,
  '#/users': viewUsers,
  '#/browse': viewBrowse,
  '#/search': viewSearch,
  '#/maintenance': viewMaintenance,
  '#/sync': viewSync,
  '#/audit': viewAudit,
  '#/me': viewMe,
};

async function route() {
  if (state.timer) { clearInterval(state.timer); state.timer = null; }
  if (!state.me) return renderLogin();
  const hash = location.hash || '#/overview';
  const fn = ROUTES[hash] || viewOverview;
  try { await fn(); } catch (err) { toast(err.message, 'err'); }
}

async function boot() {
  try {
    const me = await api('/api/v1/auth/me');
    state.me = me.user;
    state.meta = state.meta || (await api('/api/v1/meta'));
    if (me.user?.must_change_password) {
      toast('当前口令为初始口令，请尽快在「账号设置」中修改', 'err');
    }
    await route();
  } catch (err) {
    renderLogin('');
  }
}

window.addEventListener('hashchange', route);
window.addEventListener('DOMContentLoaded', boot);

/* ------------------------------------------------------------------ */
/* 概览 */
/* ------------------------------------------------------------------ */
async function viewOverview() {
  const ov = await api('/api/v1/overview');
  state.overview = ov;
  state.vaults = ov.vaults;
  const totalNotes = ov.vaults.reduce((a, v) => a + (v.note_count || 0), 0);
  shell('#/overview', '概览', `服务时间 ${fmtTime(ov.server_time)}`);
  const cards = [
    ['Vault 数量', ov.vaults.length],
    ['已索引笔记', totalNotes],
    ...(state.me.role === 'admin'
      ? [['活跃用户', `${ov.users.active}<small>/ ${ov.users.total}</small>`], ['未解决维护问题', ov.open_issues]]
      : [['我的虚拟根', ov.root.label], ['未解决维护问题', ov.open_issues]]),
  ];
  $('#view').innerHTML = `
    <div class="grid c4">${cards
      .map(([k, v]) => `<div class="stat"><div class="k">${esc(k)}</div><div class="v">${v}</div></div>`)
      .join('')}</div>
    <div class="card" style="margin-top:16px">
      <h3>知识库（Vault）</h3>
      <table><thead><tr><th>库</th><th>别名</th><th>笔记</th><th>索引状态</th><th>最近索引</th><th>最近同步</th><th>操作</th></tr></thead>
      <tbody>${ov.vaults
        .map(
          (v) => `<tr>
            <td><strong>${esc(v.name)}</strong> <span class="tag">${esc(v.id)}</span>${v.is_root ? ' <span class="tag blue">默认根</span>' : ''}
              <div class="hint">${esc(v.description || '')}</div></td>
            <td class="mono">${esc(v.alias)}</td>
            <td>${v.note_count}</td>
            <td><span class="dot ${v.status === 'ok' ? 'ok' : v.status === 'missing' ? 'err' : 'warn'}"></span>${esc(v.status)}</td>
            <td class="hint">${fmtTime(v.last_index_at)}</td>
            <td class="hint">${fmtTime(v.last_sync_at)}</td>
            <td class="actions">
              <a class="btn sm" href="#/browse?vault=${encodeURIComponent(v.id)}">浏览</a>
              ${state.me.role === 'admin' ? `<button class="btn sm" data-reindex="${esc(v.id)}">重建索引</button>` : ''}
            </td></tr>`
        )
        .join('')}</tbody></table>
    </div>
    ${state.me.role === 'admin' && ov.scheduler ? `
    <div class="grid c2" style="margin-top:16px">
      <div class="card"><h3>后台守护任务 <span class="tag ${ov.scheduler.running ? 'ok' : 'err'}">${ov.scheduler.running ? '运行中' : '已停止'}</span></h3>
        <table><thead><tr><th>任务</th><th>周期</th><th>执行</th><th>下次</th></tr></thead><tbody>
        ${ov.scheduler.tasks.map((t) => `<tr><td class="mono">${esc(t.name)}</td><td>${Math.round(t.interval_seconds / 60)} 分钟</td>
          <td>${t.runs}${t.errors ? ` <span class="tag err">${t.errors} 错</span>` : ''}</td><td class="hint">${t.next_in}s</td></tr>`).join('')}
        </tbody></table></div>
      <div class="card"><h3>维护概览</h3>
        ${Object.keys(ov.maintenance.by_check).length
          ? `<div class="grid c2">${Object.entries(ov.maintenance.by_check)
              .map(([k, n]) => `<div class="stat" style="padding:10px 12px"><div class="k">${esc(k)}</div><div class="v" style="font-size:20px">${n}</div></div>`)
              .join('')}</div>`
          : '<div class="empty">暂无未解决问题</div>'}
        <div class="hint" style="margin-top:10px">AI 队列待处理：${ov.ai_pending ?? 0} ｜ 近 24h 审计：${ov.audit_24h ?? 0}</div>
      </div>
    </div>` : ''}`;
  $$('[data-reindex]').forEach((btn) =>
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      try { const r = await api(`/api/v1/vaults/${btn.dataset.reindex}/reindex?full=true`, { method: 'POST' });
        toast(`索引完成：新增 ${r.added} / 更新 ${r.updated} / 移除 ${r.removed}`, 'ok'); route();
      } catch (e) { toast(e.message, 'err'); btn.disabled = false; }
    })
  );
}

/* ------------------------------------------------------------------ */
/* 用户与权限 */
/* ------------------------------------------------------------------ */
async function viewUsers() {
  const [{ users }] = await Promise.all([api('/api/v1/users')]);
  shell('#/users', '用户与权限', '目录级读写授权 · 暂停服务 · API 密钥');
  $('#topActions').innerHTML = `<button class="btn primary" id="newUser">+ 新建用户</button>`;
  $('#newUser').addEventListener('click', () => openCreateUser());
  $('#view').innerHTML = `
    <div class="card">
      <table><thead><tr><th>用户</th><th>角色</th><th>状态</th><th>虚拟根</th><th>授权规则</th><th>最近登录</th><th>操作</th></tr></thead>
      <tbody>${users.map((u) => `
        <tr>
          <td><strong>${esc(u.display_name || u.username)}</strong><div class="hint mono">${esc(u.username)}</div></td>
          <td><span class="tag ${u.role === 'admin' ? 'blue' : ''}">${esc(u.role)}</span></td>
          <td><span class="dot ${u.status === 'active' ? 'ok' : 'off'}"></span>${u.status === 'active' ? '正常' : '已暂停'}</td>
          <td class="mono">${esc(u.root_vault || '—')}</td>
          <td>${u.rules.length} 条</td>
          <td class="hint">${fmtTime(u.last_login_at)}</td>
          <td class="actions">
            <button class="btn sm" data-edit="${u.id}">权限</button>
            <button class="btn sm ${u.status === 'active' ? 'danger' : ''}" data-toggle="${u.id}" data-status="${u.status}">
              ${u.status === 'active' ? '暂停服务' : '恢复服务'}</button>
          </td>
        </tr>`).join('')}</tbody></table>
    </div>`;
  $$('[data-edit]').forEach((b) => b.addEventListener('click', () => openUser(b.dataset.edit)));
  $$('[data-toggle]').forEach((b) =>
    b.addEventListener('click', async () => {
      const suspended = b.dataset.status === 'active';
      if (!confirm(suspended ? '暂停后该用户的登录、API Key 与 MCP 会话将立即失效，确认？' : '恢复该用户服务？')) return;
      try {
        await api(`/api/v1/users/${b.dataset.toggle}/suspend`, { method: 'POST', body: { suspended } });
        toast(suspended ? '已暂停服务' : '已恢复服务', 'ok');
        viewUsers();
      } catch (e) { toast(e.message, 'err'); }
    })
  );
}

async function openCreateUser() {
  const vaults = state.vaults.length ? state.vaults : ((await api('/api/v1/overview')).vaults);
  const m = modal(
    '新建用户',
    `<div class="grid c2">
      <label class="field"><span>用户名（登录名）</span><input type="text" id="uName" placeholder="如 alice" /></label>
      <label class="field"><span>显示名</span><input type="text" id="uDisplay" placeholder="张三" /></label>
    </div>
    <label class="field"><span>初始口令（至少 8 位，含字母与数字）</span><input type="text" id="uPass" value="${esc(genPass())}" /></label>
    <div class="grid c2">
      <label class="field"><span>角色</span><select id="uRole">
        <option value="editor">editor（可写授权目录）</option>
        <option value="viewer">viewer（只读）</option>
        <option value="agent">agent（服务账号 / AI）</option>
        <option value="admin">admin（管理员）</option></select></label>
      <label class="field"><span>虚拟根 Vault</span><select id="uVault">
        ${vaults.map((v) => `<option value="${esc(v.id)}">${esc(v.name)}（${esc(v.id)}）</option>`).join('')}</select></label>
    </div>
    <label class="field"><span>备注</span><input type="text" id="uNote" placeholder="用途说明，如：业务部资料查阅" /></label>
    <div class="hint">默认自动授予「虚拟根 Vault 的 / 目录」读取权限；写权限按角色决定（editor/agent/admin 可写）。创建后可在「权限」中细化到子目录。</div>`,
    `<button class="btn" id="cancel">取消</button><button class="btn primary" id="ok">创建</button>`
  );
  $('#cancel', m).addEventListener('click', () => m.remove());
  $('#ok', m).addEventListener('click', async () => {
    try {
      const res = await api('/api/v1/users', { method: 'POST', body: {
        username: $('#uName', m).value.trim(), password: $('#uPass', m).value,
        role: $('#uRole', m).value, display_name: $('#uDisplay', m).value.trim(),
        root_vault: $('#uVault', m).value, note: $('#uNote', m).value.trim(),
      }});
      m.remove();
      toast('用户已创建', 'ok');
      const k = res && res.api_key;
      if (k && k.token) showKeyOnce(k.token, res.user && res.user.username);
      viewUsers();
    } catch (e) { toast(e.message, 'err'); }
  });
}

// 密钥明文只出现一次，统一用这个弹窗给出，并尝试写入剪贴板
function showKeyOnce(token, username) {
  const mm = modal(`API Key 已生成${username ? ' · ' + esc(username) : ''}`,
    `<div class="hint">长度 ${token.length} 位，<b>只显示这一次</b>，关闭后无法再查看。请立即复制保存到调用方（MCP 客户端 / RAG 调度器 / 自研工具）的配置里。</div>
     <pre class="code" id="keyVal">${esc(token)}</pre>`,
    `<button class="btn primary" id="done">我已保存</button>`);
  $('#done', mm).addEventListener('click', () => mm.remove());
  navigator.clipboard.writeText(token).then(() => toast('已复制到剪贴板', 'ok')).catch(() => {});
}

function genPass() {
  const chars = 'abcdefhkmnpqrstuvwxyzABCDEFHJKLMNPQRSTUVWXYZ23456789';
  const digits = '23456789';
  const rnd = (n) => Math.floor(Math.random() * n);
  let body = 'Kb';
  for (let i = 0; i < 9; i++) body += chars[rnd(chars.length)];
  // 保证至少一位数字，避免生成的口令自己过不了强度校验
  if (!/[0-9]/.test(body)) {
    const pos = 2 + rnd(body.length - 2);
    body = body.slice(0, pos) + digits[rnd(digits.length)] + body.slice(pos + 1);
  }
  return body;
}

async function openUser(userId) {
  const [{ user }, vaults] = await Promise.all([api(`/api/v1/users/${userId}`), api('/api/v1/vaults')]);
  const d = drawer(`用户 · ${user.username}`, `
    <div class="grid c2">
      <label class="field"><span>显示名</span><input type="text" id="dDisplay" value="${esc(user.display_name)}" /></label>
      <label class="field"><span>角色</span><select id="dRole">${['admin', 'editor', 'viewer', 'agent']
        .map((r) => `<option ${r === user.role ? 'selected' : ''}>${r}</option>`).join('')}</select></label>
    </div>
    <div class="grid c2">
      <label class="field"><span>虚拟根 Vault</span><select id="dVault">${vaults
        .map((v) => `<option value="${esc(v.id)}" ${v.id === user.root_vault ? 'selected' : ''}>${esc(v.name)}</option>`).join('')}</select></label>
      <label class="field"><span>状态</span><input type="text" value="${user.status === 'active' ? '正常' : '已暂停'}" disabled /></label>
    </div>
    <label class="field"><span>备注</span><input type="text" id="dNote" value="${esc(user.note)}" /></label>
    <div class="toolbar">
      <button class="btn primary" id="saveUser">保存资料</button>
      <button class="btn" id="resetPwd">重置口令</button>
      <button class="btn ${user.status === 'active' ? 'danger' : ''}" id="toggleUser">
        ${user.status === 'active' ? '暂停服务' : '恢复服务'}</button>
    </div>
    <div class="hr"></div>
    <h3 style="font-size:14px;margin-bottom:8px">目录权限</h3>
    <div class="hint" style="margin-bottom:8px">勾选即在该目录建立显式规则；未勾选的上层规则会以浅色「继承」显示。写权限自动需要读权限。</div>
    <div class="toolbar" id="vaultTabs">${vaults.map((v, i) => `<button class="btn sm ${i === 0 ? 'primary' : ''}" data-v="${esc(v.id)}">${esc(v.name)}</button>`).join('')}</div>
    <div id="aclTree" class="card" style="background:#12161d"></div>
    <div class="hr"></div>
    <h3 style="font-size:14px;margin-bottom:8px">API 密钥（MCP / 上层调度调用）</h3>
    <div id="tokenList"></div>
    <div class="toolbar" style="margin-top:8px">
      <input type="text" id="tokenName" placeholder="密钥备注，如：RAG 调度器" style="max-width:220px" />
      <button class="btn" id="issueToken">签发密钥</button>
      <button class="btn" id="rotateToken">轮换密钥</button>
    </div>
    <div class="hint" style="margin-top:6px">每把密钥固定 32 位，可用于 REST / MCP 远程读写；轮换会立即作废该用户此前的全部密钥。</div>`);

  const rulesBox = $('#aclTree', d);
  let activeVault = vaults[0]?.id;
  let rules = user.rules || [];

  async function loadRules() {
    const r = await api(`/api/v1/users/${userId}/rules`);
    rules = r.rules;
  }

  function effective(vaultId, path) {
    let best = null;
    for (const r of rules) {
      if (r.vault_id !== vaultId) continue;
      const p = r.path_prefix === '/' ? '' : r.path_prefix;
      const hit = p === '' ? true : (path === p || path.startsWith(p + '/'));
      if (hit && (!best || r.path_prefix.length > best.path_prefix.length)) best = r;
    }
    return best;
  }
  function exact(vaultId, path) {
    return rules.find((r) => r.vault_id === vaultId && r.path_prefix === path);
  }

  async function renderTree(vaultId) {
    rulesBox.innerHTML = '<div class="empty">加载目录树…</div>';
    const tree = await api(`/api/v1/vaults/${vaultId}/tree`, { query: { depth: 3 } });
    const renderNode = (node) => {
      const p = node.path;
      const eff = effective(vaultId, p);
      const ex = exact(vaultId, p);
      const cls = ex ? '' : 'inherit';
      const kids = (node.children || []).map(renderNode).join('');
      return `<div class="node">
        <div class="row">
          <span class="name mono">${esc(p)}</span>
          <label class="chk ${cls}"><input type="checkbox" data-path="${esc(p)}" data-kind="r" ${eff?.can_read ? 'checked' : ''}/>读</label>
          <label class="chk ${cls}"><input type="checkbox" data-path="${esc(p)}" data-kind="w" ${eff?.can_write ? 'checked' : ''}/>写</label>
        </div>
        ${kids ? `<div class="children">${kids}</div>` : ''}</div>`;
    };
    const rootNode = { path: '/', children: tree.children || [] };
    rulesBox.innerHTML = `<div class="tree">${renderNode(rootNode)}</div>
      <div class="hint" style="margin-top:10px">当前规则：${
        rules.filter((r) => r.vault_id === vaultId).map((r) => `<span class="tag">${esc(r.path_prefix)} ${r.can_read ? 'R' : ''}${r.can_write ? 'W' : ''}</span>`).join(' ') || '无'
      }</div>`;
    $$('input[type=checkbox]', rulesBox).forEach((cb) =>
      cb.addEventListener('change', async () => {
        const path = cb.dataset.path;
        const row = cb.closest('.row');
        const rBox = $('input[data-kind=r]', row);
        const wBox = $('input[data-kind=w]', row);
        if (cb.dataset.kind === 'w' && cb.checked) rBox.checked = true;
        if (cb.dataset.kind === 'r' && !cb.checked) wBox.checked = false;
        const canRead = rBox.checked;
        const canWrite = wBox.checked;
        try {
          if (!canRead && !canWrite) {
            const ex = exact(vaultId, path);
            if (ex) await api(`/api/v1/users/${userId}/rules/${ex.id}`, { method: 'DELETE' });
            await loadRules();
          } else {
            await api(`/api/v1/users/${userId}/rules`, { method: 'PUT', body: { vault_id: vaultId, path_prefix: path, can_read: canRead, can_write: canWrite } });
            await loadRules();
          }
          await renderTree(vaultId);
          toast('权限已更新', 'ok');
        } catch (e) { toast(e.message, 'err'); await renderTree(vaultId); }
      })
    );
  }

  async function renderTokens() {
    const { tokens } = await api(`/api/v1/users/${userId}/tokens`);
    $('#tokenList', d).innerHTML = tokens.length
      ? `<table><thead><tr><th>名称</th><th>前缀</th><th>签发</th><th>最近使用</th><th></th></tr></thead><tbody>${tokens
          .map((t) => `<tr><td>${esc(t.name)}</td><td class="mono">${esc(t.prefix)}</td><td class="hint">${fmtTime(t.created_at)}</td>
            <td class="hint">${fmtTime(t.last_used_at)}</td>
            <td class="actions">${t.revoked ? '<span class="tag err">已吊销</span>' : `<button class="btn sm danger" data-revoke="${t.id}">吊销</button>`}</td></tr>`)
          .join('')}</tbody></table>`
      : '<div class="empty">尚未签发密钥</div>';
    $$('[data-revoke]', d).forEach((b) =>
      b.addEventListener('click', async () => {
        if (!confirm('吊销后使用该密钥的调用将立即失败，确认？')) return;
        await api(`/api/v1/tokens/${b.dataset.revoke}`, { method: 'DELETE' });
        toast('已吊销', 'ok'); renderTokens();
      })
    );
  }

  $$('#vaultTabs [data-v]', d).forEach((b) =>
    b.addEventListener('click', () => {
      $$('#vaultTabs [data-v]', d).forEach((x) => x.classList.remove('primary'));
      b.classList.add('primary');
      activeVault = b.dataset.v;
      renderTree(activeVault);
    })
  );

  $('#saveUser', d).addEventListener('click', async () => {
    try {
      await api(`/api/v1/users/${userId}`, { method: 'PATCH', body: {
        display_name: $('#dDisplay', d).value, role: $('#dRole', d).value,
        root_vault: $('#dVault', d).value, note: $('#dNote', d).value,
      }});
      toast('已保存', 'ok'); viewUsers();
    } catch (e) { toast(e.message, 'err'); }
  });

  $('#resetPwd', d).addEventListener('click', async () => {
    const pwd = prompt('输入新口令（至少 8 位，含字母与数字）：', genPass());
    if (!pwd) return;
    try {
      await api(`/api/v1/users/${userId}/password`, { method: 'POST', body: { new_password: pwd } });
      toast(`口令已重置为：${pwd}`, 'ok');
    } catch (e) { toast(e.message, 'err'); }
  });

  $('#toggleUser', d).addEventListener('click', async () => {
    const suspended = user.status === 'active';
    if (!confirm(suspended ? '暂停后该用户所有访问立即失效，确认？' : '恢复该用户服务？')) return;
    try {
      await api(`/api/v1/users/${userId}/suspend`, { method: 'POST', body: { suspended } });
      d.remove(); toast(suspended ? '已暂停服务' : '已恢复服务', 'ok'); viewUsers();
    } catch (e) { toast(e.message, 'err'); }
  });

  $('#issueToken', d).addEventListener('click', async () => {
    try {
      const t = await api(`/api/v1/users/${userId}/tokens`, { method: 'POST', body: { name: $('#tokenName', d).value || 'default' } });
      $('#tokenName', d).value = '';
      showKeyOnce(t.token, user.username);
      renderTokens();
    } catch (e) { toast(e.message, 'err'); }
  });

  $('#rotateToken', d).addEventListener('click', async () => {
    if (!confirm('将立即作废该用户此前所有有效密钥，并重新生成一把新密钥，确认？')) return;
    try {
      const t = await api(`/api/v1/users/${userId}/tokens/rotate`, { method: 'POST', body: { name: 'default' } });
      showKeyOnce(t.token, user.username);
      renderTokens();
    } catch (e) { toast(e.message, 'err'); }
  });

  await Promise.all([renderTree(activeVault), renderTokens()]);
}

/* ------------------------------------------------------------------ */
/* 知识库浏览 */
/* ------------------------------------------------------------------ */
const browse = { vault: '', path: '/', file: null };

async function viewBrowse() {
  const qs = new URLSearchParams(location.hash.split('?')[1] || '');
  const vaults = state.vaults.length ? state.vaults : (await api('/api/v1/vaults'));
  state.vaults = vaults;
  if (qs.get('vault')) browse.vault = qs.get('vault');
  if (!browse.vault || !vaults.find((v) => v.id === browse.vault)) browse.vault = vaults[0]?.id || '';
  if (qs.get('path')) browse.path = qs.get('path');
  shell('#/browse', '知识库浏览', '虚拟路径以 / 为根，不暴露本机目录');
  $('#topActions').innerHTML = `
    <select id="vaultSel" style="max-width:220px">${vaults.map((v) => `<option value="${esc(v.id)}" ${v.id === browse.vault ? 'selected' : ''}>${esc(v.name)}</option>`).join('')}</select>
    <button class="btn" id="newNote">+ 新建笔记</button>`;
  $('#vaultSel').addEventListener('change', (e) => { browse.vault = e.target.value; browse.path = '/'; browse.file = null; viewBrowse(); });
  $('#newNote').addEventListener('click', newNoteFlow);
  await renderBrowser();
}

async function renderBrowser() {
  const box = $('#view');
  box.innerHTML = `<div class="split">
      <div class="card" style="padding:12px">
        <div class="breadcrumb" id="crumb" style="margin-bottom:8px"></div>
        <div class="list" id="fileList"><div class="empty">加载中…</div></div>
      </div>
      <div class="card" id="editorBox"><div class="empty">从左侧选择笔记进行查看 / 编辑</div></div>
    </div>`;
  await loadDir(browse.path);
  if (browse.file) await openFile(browse.file);
}

async function loadDir(path) {
  browse.path = path;
  const crumb = $('#crumb');
  const parts = path.split('/').filter(Boolean);
  crumb.innerHTML = [`<a href="#" data-p="/">根目录</a>`]
    .concat(parts.map((p, i) => `<span>/</span><a href="#" data-p="/${parts.slice(0, i + 1).join('/')}">${esc(p)}</a>`))
    .join('');
  $$('#crumb a').forEach((a) => a.addEventListener('click', (e) => { e.preventDefault(); browse.file = null; loadDir(a.dataset.p); }));
  const data = await api(`/api/v1/vaults/${browse.vault}/dir`, { query: { path } });
  const list = $('#fileList');
  let html = '';
  if (path !== '/') {
    const up = path.split('/').slice(0, -1).join('/') || '/';
    html += `<div class="item" data-dir="${esc(up)}"><span>↩</span><span class="n">返回上一级</span></div>`;
  }
  const rows = data.entries || [];
  html += rows.length
    ? rows.map((e) => `<div class="item" data-${e.type === 'dir' ? 'dir' : 'file'}="${esc(e.path)}">
        <span>${e.type === 'dir' ? '📁' : '📄'}</span><span class="n">${esc(e.name)}</span>
        ${e.type === 'file' ? `<span class="hint">${fmtSize(e.size)}</span>` : ''}
        ${e.can_write ? '' : '<span class="tag">只读</span>'}</div>`).join('')
    : `<div class="empty">${path === '/' ? '空目录' : '没有可访问的条目'}</div>`;
  list.innerHTML = html;
  $$('[data-dir]', list).forEach((el) => el.addEventListener('click', () => { browse.file = null; loadDir(el.dataset.dir); }));
  $$('[data-file]', list).forEach((el) =>
    el.addEventListener('click', () => {
      $$('.item.active', list).forEach((x) => x.classList.remove('active'));
      el.classList.add('active');
      browse.file = el.dataset.file;
      openFile(browse.file);
    })
  );
}

async function openFile(path) {
  const box = $('#editorBox');
  box.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const f = await api(`/api/v1/vaults/${browse.vault}/file`, { query: { path } });
    box.innerHTML = `
      <div class="toolbar">
        <div class="grow"><strong>${esc(f.title)}</strong>
          <div class="hint mono">${esc(f.path)} · ${fmtSize(f.size)} · ${fmtTime(f.mtime)}</div></div>
        ${f.can_write ? '<button class="btn primary" id="save">保存</button>' : '<span class="tag">只读</span>'}
        ${f.can_write ? '<button class="btn danger" id="del">删除</button>' : ''}
      </div>
      ${f.tags?.length ? `<div style="margin-bottom:8px">${f.tags.map((t) => `<span class="tag">#${esc(t)}</span>`).join(' ')}</div>` : ''}
      <textarea id="editor" style="min-height:52vh" ${f.can_write ? '' : 'readonly'}>${esc(f.content)}</textarea>
      <div class="hint" style="margin-top:8px" id="saveHint"></div>`;
    $('#save')?.addEventListener('click', async () => {
      const btn = $('#save');
      btn.disabled = true;
      try {
        const r = await api(`/api/v1/vaults/${browse.vault}/file`, { method: 'PUT', body: { path, content: $('#editor').value } });
        $('#saveHint').textContent = `已保存 · ${fmtSize(r.size)}`;
        toast('已保存', 'ok');
      } catch (e) { toast(e.message, 'err'); } finally { btn.disabled = false; }
    });
    $('#del')?.addEventListener('click', async () => {
      if (!confirm(`删除「${path}」？该操作会写审计日志。`)) return;
      try {
        await api(`/api/v1/vaults/${browse.vault}/file`, { method: 'DELETE', query: { path } });
        toast('已删除', 'ok');
        browse.file = null;
        await loadDir(browse.path);
        $('#editorBox').innerHTML = '<div class="empty">已删除</div>';
      } catch (e) { toast(e.message, 'err'); }
    });
  } catch (e) {
    box.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

function newNoteFlow() {
  const folder = browse.path === '/' ? '' : browse.path;
  const m = modal('新建笔记', `
    <label class="field"><span>文件名（.md）</span><input type="text" id="nName" placeholder="新笔记.md" value="新笔记.md" /></label>
    <label class="field"><span>位置</span><input type="text" id="nDir" value="${esc(folder)}" /></label>
    <label class="field"><span>初始内容</span><textarea id="nBody" style="min-height:160px">---\ntags: []\n---\n\n# 新笔记\n</textarea></label>`,
    `<button class="btn" id="c">取消</button><button class="btn primary" id="ok">创建</button>`);
  $('#c', m).addEventListener('click', () => m.remove());
  $('#ok', m).addEventListener('click', async () => {
    let name = $('#nName', m).value.trim();
    if (!name.endsWith('.md')) name += '.md';
    const dir = $('#nDir', m).value.trim();
    const path = (dir && dir !== '/' ? dir.replace(/\/$/, '') : '') + '/' + name;
    try {
      await api(`/api/v1/vaults/${browse.vault}/file`, { method: 'PUT', body: { path, content: $('#nBody', m).value, mode: 'create_only' } });
      m.remove();
      toast('已创建', 'ok');
      browse.file = path;
      await loadDir(browse.path);
      openFile(path);
    } catch (e) { toast(e.message, 'err'); }
  });
}

/* ------------------------------------------------------------------ */
/* 全文检索 */
/* ------------------------------------------------------------------ */
async function viewSearch() {
  shell('#/search', '全文检索', 'FTS5 索引 · 结果已按目录权限过滤');
  $('#view').innerHTML = `
    <div class="card">
      <div class="toolbar">
        <input type="search" id="q" placeholder="输入关键词，支持多词与前缀（如 技术 笔记）" style="max-width:520px" />
        <select id="qv" style="max-width:200px"><option value="">全部可访问库</option>
          ${state.vaults.map((v) => `<option value="${esc(v.id)}">${esc(v.name)}</option>`).join('')}</select>
        <button class="btn primary" id="go">搜索</button>
      </div>
      <div id="results"><div class="empty">输入关键词开始检索</div></div>
    </div>`;
  const run = async () => {
    const q = $('#q').value.trim();
    if (!q) return;
    $('#results').innerHTML = '<div class="empty">检索中…</div>';
    try {
      const { results } = await api('/api/v1/search', { query: { q, vault: $('#qv').value, limit: 40 } });
      $('#results').innerHTML = results.length
        ? results.map((r) => `<div class="item" style="cursor:pointer" data-v="${esc(r.vault_id)}" data-p="${esc(r.path)}">
            <div><strong>${esc(r.title || r.path)}</strong>
              <div class="hint mono">${esc(r.vault_id)} · ${esc(r.path)}</div>
              <div style="margin-top:4px">${esc(r.snippet)}</div></div></div>`).join('')
        : '<div class="empty">没有命中结果</div>';
      $$('#results .item').forEach((el) =>
        el.addEventListener('click', () => {
          browse.vault = el.dataset.v;
          browse.path = el.dataset.p.split('/').slice(0, -1).join('/') || '/';
          browse.file = el.dataset.p;
          location.hash = `#/browse?vault=${encodeURIComponent(el.dataset.v)}&path=${encodeURIComponent(browse.path)}`;
        })
      );
    } catch (e) { toast(e.message, 'err'); }
  };
  $('#go').addEventListener('click', run);
  $('#q').addEventListener('keydown', (e) => { if (e.key === 'Enter') run(); });
}

/* ------------------------------------------------------------------ */
/* 维护巡检 */
/* ------------------------------------------------------------------ */
async function viewMaintenance() {
  shell('#/maintenance', '维护巡检', '坏链 · 孤儿笔记 · 重复标题 · 元数据缺失');
  const data = state.me.role === 'admin' ? await api('/api/v1/maintenance') : null;
  $('#topActions').innerHTML = state.me.role === 'admin'
    ? `<button class="btn" id="runAll">立即巡检全部库</button>` : '';
  $('#runAll')?.addEventListener('click', async () => {
    for (const v of state.vaults) {
      try { await api(`/api/v1/vaults/${v.id}/maintain`, { method: 'POST' }); } catch (e) {}
    }
    toast('巡检完成', 'ok'); viewMaintenance();
  });
  const issues = data?.issues || [];
  const summary = data?.summary || { by_check: {}, by_severity: {}, total: 0 };
  $('#view').innerHTML = `
    <div class="grid c4">${['error', 'warn', 'info'].map((s) => `
      <div class="stat"><div class="k">${s}</div><div class="v">${summary.by_severity[s] || 0}</div></div>`).join('')}
      <div class="stat"><div class="k">未解决合计</div><div class="v">${summary.total}</div></div></div>
    <div class="card" style="margin-top:16px">
      <h3>问题清单 <span class="hint">最多显示 200 条</span></h3>
      ${issues.length ? `<table><thead><tr><th>级别</th><th>检查项</th><th>文件</th><th>说明</th></tr></thead><tbody>
        ${issues.map((i) => `<tr><td><span class="tag ${i.severity === 'error' ? 'err' : i.severity === 'warn' ? 'warn' : ''}">${esc(i.severity)}</span></td>
          <td class="mono">${esc(i.check_name)}</td><td class="mono">${esc(i.rel_path)}</td><td>${esc(i.detail)}</td></tr>`).join('')}
      </tbody></table>` : '<div class="empty">暂无问题，知识库状态良好</div>'}
    </div>`;
}

/* ------------------------------------------------------------------ */
/* 同步与索引 */
/* ------------------------------------------------------------------ */
async function viewSync() {
  shell('#/sync', '同步与索引', 'Git 同步（dulwich）· 索引重建 · AI 队列');
  const vaults = await api('/api/v1/vaults');
  const infos = await Promise.all(vaults.map((v) => api(`/api/v1/vaults/${v.id}/git`)));
  $('#view').innerHTML = `
    <div class="grid c2">${vaults.map((v, i) => {
      const g = infos[i];
      return `<div class="card">
        <h3>${esc(v.name)} <span class="tag">${esc(v.id)}</span></h3>
        <div class="kv">
          <div class="k">Git 仓库</div><div>${g.info.is_repo ? '<span class="tag ok">已初始化</span>' : '<span class="tag warn">未初始化</span>'}</div>
          <div class="k">远端</div><div class="mono">${esc(g.info.remote || '未配置')}</div>
          <div class="k">分支</div><div class="mono">${esc(g.info.branch)}</div>
          <div class="k">HEAD</div><div class="mono">${esc(g.info.head || '—')}</div>
          <div class="k">工作区</div><div>${g.info.dirty ? `<span class="tag warn">${g.info.changed_count} 处变更</span>` : '<span class="tag ok">干净</span>'}</div>
          <div class="k">笔记数</div><div>${v.note_count}</div>
          <div class="k">最近索引</div><div class="hint">${fmtTime(v.last_index_at)}</div>
          <div class="k">最近同步</div><div class="hint">${fmtTime(v.last_sync_at)}</div>
        </div>
        <div class="toolbar" style="margin-top:12px">
          <button class="btn primary" data-sync="${esc(v.id)}">立即同步</button>
          <button class="btn" data-reindex="${esc(v.id)}">增量索引</button>
          <button class="btn" data-full="${esc(v.id)}">全量重建</button>
          <button class="btn" data-ai="${esc(v.id)}">AI 加工队列</button>
        </div>
        ${g.log?.length ? `<div class="hint" style="margin-top:6px">最近提交：</div>
          <table style="margin-top:4px">${g.log.slice(0, 5).map((c) => `<tr><td class="mono">${esc(c.short)}</td><td>${esc(c.message)}</td><td class="hint">${fmtTime(c.time)}</td></tr>`).join('')}</table>` : ''}
      </div>`;
    }).join('')}</div>`;
  $$('[data-sync]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try { const r = await api(`/api/v1/vaults/${b.dataset.sync}/git/sync`, { method: 'POST' });
      const rep = r.report;
      toast(rep.ok ? `同步完成：${rep.message || '无变化'}` : `同步未完全成功：${rep.message}`, rep.ok ? 'ok' : 'err');
      viewSync();
    } catch (e) { toast(e.message, 'err'); b.disabled = false; }
  }));
  $$('[data-reindex]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try { const r = await api(`/api/v1/vaults/${b.dataset.reindex}/reindex`, { method: 'POST' });
      toast(`索引：+${r.added} ~${r.updated} -${r.removed}`, 'ok'); viewSync();
    } catch (e) { toast(e.message, 'err'); b.disabled = false; }
  }));
  $$('[data-full]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try { const r = await api(`/api/v1/vaults/${b.dataset.full}/reindex?full=true`, { method: 'POST' });
      toast(`全量重建完成：${r.total} 篇`, 'ok'); viewSync();
    } catch (e) { toast(e.message, 'err'); b.disabled = false; }
  }));
  $$('[data-ai]').forEach((b) => b.addEventListener('click', async () => {
    b.disabled = true;
    try {
      const q = await api(`/api/v1/vaults/${b.dataset.ai}/ai/enqueue`, { method: 'POST', body: { missing: true } });
      const r = await api(`/api/v1/vaults/${b.dataset.ai}/ai/run?limit=5`, { method: 'POST' });
      toast(`已入队 ${q.queued} 篇，本次处理 ${r.results.length} 篇`, 'ok');
      viewSync();
    } catch (e) { toast(e.message, 'err'); b.disabled = false; }
  }));
}

/* ------------------------------------------------------------------ */
/* 审计 */
/* ------------------------------------------------------------------ */
async function viewAudit() {
  shell('#/audit', '审计日志', '所有读写、权限与登录操作均记录');
  const { audit } = await api('/api/v1/audit', { query: { limit: 200 } });
  $('#topActions').innerHTML = `<input type="text" id="af" placeholder="按动作过滤，如 note.write" style="max-width:240px" />`;
  const render = (rows) => {
    $('#view').innerHTML = `<div class="card">${rows.length
      ? `<table><thead><tr><th>时间</th><th>用户</th><th>动作</th><th>库</th><th>路径</th><th>结果</th><th>细节</th></tr></thead><tbody>
        ${rows.map((a) => `<tr><td class="hint">${fmtTime(a.ts)}</td><td>${esc(a.username)}</td>
          <td class="mono">${esc(a.action)}</td><td class="mono">${esc(a.vault_id)}</td>
          <td class="mono">${esc(a.rel_path)}</td>
          <td><span class="tag ${a.result === 'ok' ? 'ok' : 'err'}">${esc(a.result)}</span></td>
          <td class="hint">${esc(a.detail)}</td></tr>`).join('')}</tbody></table>`
      : '<div class="empty">暂无记录</div>'}</div>`;
  };
  render(audit);
  $('#af').addEventListener('input', (e) => {
    const k = e.target.value.trim().toLowerCase();
    render(audit.filter((a) => !k || a.action.toLowerCase().includes(k)));
  });
}

/* ------------------------------------------------------------------ */
/* 账号设置 */
/* ------------------------------------------------------------------ */
async function viewMe() {
  const me = await api('/api/v1/auth/me');
  shell('#/me', '账号设置', '口令与身份信息');
  $('#view').innerHTML = `
    <div class="grid c2">
      <div class="card">
        <h3>我的身份</h3>
        <div class="kv">
          <div class="k">用户名</div><div class="mono">${esc(me.user.username)}</div>
          <div class="k">显示名</div><div>${esc(me.user.display_name)}</div>
          <div class="k">角色</div><div><span class="tag blue">${esc(me.user.role)}</span></div>
          <div class="k">虚拟根目录</div><div>${esc(me.root.label)} <span class="mono hint">${esc(me.root.virtual_root)}</span></div>
          <div class="k">状态</div><div>${me.user.status === 'active' ? '<span class="tag ok">正常</span>' : '<span class="tag err">已暂停</span>'}</div>
          <div class="k">最近登录</div><div class="hint">${fmtTime(me.user.last_login_at)}</div>
        </div>
        <div class="hr"></div>
        <h3>我的授权目录</h3>
        ${me.user.rules.length ? `<table><thead><tr><th>库</th><th>目录</th><th>权限</th></tr></thead><tbody>
          ${me.user.rules.map((r) => `<tr><td class="mono">${esc(r.vault_id)}</td><td class="mono">${esc(r.path_prefix)}</td>
            <td>${r.can_read ? '<span class="tag ok">读</span>' : ''}${r.can_write ? ' <span class="tag blue">写</span>' : ''}</td></tr>`).join('')}
        </tbody></table>` : '<div class="empty">暂无授权</div>'}
      </div>
      <div class="card">
        <h3>修改口令</h3>
        <label class="field"><span>原口令</span><input type="password" id="oldPwd" /></label>
        <label class="field"><span>新口令（至少 8 位，含字母与数字）</span><input type="password" id="newPwd" /></label>
        <label class="field"><span>确认新口令</span><input type="password" id="newPwd2" /></label>
        <button class="btn primary" id="chg">更新口令</button>
      </div>
    </div>`;
  $('#chg').addEventListener('click', async () => {
    const a = $('#newPwd').value, b = $('#newPwd2').value;
    if (a !== b) return toast('两次输入不一致', 'err');
    try {
      await api('/api/v1/auth/password', { method: 'POST', body: { old_password: $('#oldPwd').value, new_password: a } });
      toast('口令已更新', 'ok');
      state.me.must_change_password = false;
    } catch (e) { toast(e.message, 'err'); }
  });
}

/* ------------------------------------------------------------------ */
/* AI 编排（检索 → 分析 → 执行 → 审核 → 人工）                        */
/* ------------------------------------------------------------------ */
const PIPE_STATUS = {
  running: ['进行中', 'warn'],
  waiting_human: ['待人工', 'warn'],
  auto_approved: ['自动通过', 'ok'],
  approved: ['已批准', 'ok'],
  rejected: ['已驳回', 'err'],
  failed: ['失败', 'err'],
};
const RISK_TAG = { low: ['低风险', 'ok'], medium: ['中风险', 'warn'], high: ['高风险', 'err'] };
const KIND_LABEL = { write: '写入', create: '新建', move: '移动', delete: '删除', reorganize: '重新编排' };
const STEP_TAG = { done: 'ok', running: 'warn', blocked: 'err', skipped: '', failed: 'err', rejected: 'err' };

function pipeChips(stats) {
  const mode = { auto: '自动放行（低风险）', strict: '全部转人工', off: '闸门关闭' }[stats.mode] || stats.mode;
  return `<div class="chips">
    <span class="chip ${stats.enabled ? 'on' : 'off'}"><i class="dot ${stats.enabled ? 'ok' : 'off'}"></i>流程${stats.enabled ? '启用' : '停用'}</span>
    <span class="chip">模式 · <b>${esc(mode)}</b></span>
    <span class="chip">闸门动作 · ${esc((stats.gate_actions || ['write']).join(' / '))}</span>
    <span class="chip">自动放行阈值 · ${esc(stats.auto_approve_max_risk || 'low')}</span>
    <span class="chip">审核通过线 · ${esc(stats.review_min_score ?? 60)} 分</span>
  </div>`;
}

function nodeState(latest, key) {
  if (!latest) return ['待命', 'idle'];
  if (latest.node === key && latest.status === 'running') return ['进行中', 'active'];
  const st = (latest.steps || []).find((s) => s.node === key);
  if (!st) return ['待命', 'idle'];
  if (st.status === 'done') return ['已完成', 'done'];
  if (st.status === 'running') return ['进行中', 'active'];
  if (st.status === 'blocked') return ['等待人工', 'blocked'];
  if (st.status === 'rejected') return ['已驳回', 'blocked'];
  if (st.status === 'skipped') return ['直接放行', 'skipped'];
  return [st.status, 'idle'];
}

async function viewPipeline() {
  const isAdmin = state.me?.role === 'admin';
  shell('#/pipeline', 'AI 编排', '任何写入 / 重新编排都必须走完五个节点');
  $('#topActions').innerHTML = `
    ${isAdmin ? '<button class="btn primary" id="pNew">发起重新编排</button>' : ''}
    <button class="btn" id="pReload">刷新</button>
    <button class="btn ghost" id="pAuto">自动刷新</button>`;

  async function draw() {
    let stats, nodes, reqs, evs;
    try {
      const [s, r, e] = await Promise.all([
        api('/api/v1/console/pipeline/stats'),
        api('/api/v1/console/pipeline/requests', { query: { limit: 40 } }),
        api('/api/v1/console/pipeline/events', { query: { limit: 26 } }),
      ]);
      stats = s.stats; nodes = s.nodes; reqs = r.requests; evs = e.events;
    } catch (err) { toast(err.message, 'err'); return; }

    let latest = reqs[0] || null;
    if (latest && !latest.steps) latest = (await api(`/api/v1/console/pipeline/requests/${latest.id}`)).request;
    const flow = nodes.map((n, i) => {
      const [txt, cls] = nodeState(latest, n.key);
      const badge = n.key === 'human' && stats.waiting_human ? `<span class="badge">${stats.waiting_human}</span>` : '';
      return `${i ? '<div class="flow-arrow">→</div>' : ''}
        <div class="flow-node ${cls}" title="${esc(n.desc)}">
          ${badge}
          <div class="ring">${n.icon}</div>
          <div class="nm">${esc(n.label.replace('子 Agent', ''))}</div>
          <div class="st">${esc(txt)}</div>
        </div>`;
    }).join('');

    const cards = [
      ['待人工处理', stats.waiting_human, stats.waiting_human ? 'err' : ''],
      ['今日编排请求', stats.today, ''],
      ['自动通过 / 已批准', `${stats.auto_approved + stats.approved}`, 'ok'],
      ['驳回 / 失败', `${stats.rejected + stats.failed}`, ''],
    ];

    const rows = reqs.map((q) => {
      const [sl, sc] = PIPE_STATUS[q.status] || [q.status, ''];
      const [rl, rc] = RISK_TAG[q.risk] || [q.risk || '—', ''];
      return `<tr data-open="${q.id}" style="cursor:pointer">
        <td class="mono">#${q.id}</td>
        <td>${esc(KIND_LABEL[q.kind] || q.kind)}</td>
        <td>${esc(q.title)}</td>
        <td><span class="tag ${rc}">${esc(rl)}</span></td>
        <td class="mono">${q.score ?? '—'}</td>
        <td><span class="tag ${sc}">${esc(sl)}</span></td>
        <td>${esc(q.actor)}</td>
        <td class="hint">${fmtTime(q.created_at)}</td>
      </tr>`;
    }).join('');

    const evRow = (e) => `<div class="ev lv-${esc(e.level || 'info')}">
        <span class="ev-node">${esc(e.node || '系统')}</span>
        <span class="ev-msg">${esc(e.message)}</span>
        <span class="ev-ts">${fmtTime(e.ts)}</span>
      </div>`;

    $('#view').innerHTML = `
      ${pipeChips(stats)}
      <div class="grid c4" style="margin:14px 0 16px">${cards.map(([k, v, c]) => `
        <div class="stat"><div class="k">${esc(k)}</div><div class="v ${c === 'ok' ? 'ok' : c === 'err' ? 'bad' : ''}">${v}</div></div>`).join('')}</div>

      <div class="card" style="margin-bottom:16px">
        <h3>一句话下指令 <span class="hint">统一入口 /api/v1/task：读 → 直接返回内容；写/删/移/整理 → 自动进五节点</span></h3>
        <div class="toolbar" style="margin:0">
          <input type="text" id="nlIn" style="flex:1;min-width:280px"
                 placeholder="例如：把 /技术知识/示例笔记.md 的验收要点补充一条" />
          <button class="btn primary" id="nlGo">执行</button>
        </div>
        <div id="nlOut" class="nl-out"></div>
      </div>

      <div class="card">
        <h3>Agent 协作拓扑 <span class="hint">主管派活 → 检索 → 分析 → 执行 → 审核 →（高风险转人工）</span></h3>
        <div class="flow">${flow}</div>
        ${latest ? `<div class="hint" style="margin-top:12px">最近一次：#${latest.id} ${esc(latest.title)} · ${esc((PIPE_STATUS[latest.status] || [latest.status])[0])}</div>`
                 : '<div class="hint" style="margin-top:12px">暂无编排记录；用「发起重新编排」或由第三方 Key 写入即可触发</div>'}
      </div>

      <div class="pipe-grid">
        <div class="card">
          <h3>实时事件流 <span class="hint">${stats.events} 条</span></h3>
          <div class="events">${evs.length ? evs.map(evRow).join('') : '<div class="empty">暂无事件</div>'}</div>
        </div>
        <div class="card">
          <h3>编排请求 <span class="hint">点击行查看五节点明细</span></h3>
          ${reqs.length ? `<div class="table-wrap"><table>
            <thead><tr><th>#</th><th>类型</th><th>标题</th><th>风险</th><th>评分</th><th>状态</th><th>发起人</th><th>时间</th></tr></thead>
            <tbody>${rows}</tbody></table></div>` : '<div class="empty">暂无请求</div>'}
        </div>
      </div>`;

    $$('[data-open]').forEach((tr) => tr.addEventListener('click', () => pipeDetail(Number(tr.dataset.open), isAdmin, draw)));

    const runNl = async () => {
      const instruction = $('#nlIn').value.trim();
      if (!instruction) return toast('先写一句要做什么', 'err');
      const btn = $('#nlGo'); btn.disabled = true;
      $('#nlOut').innerHTML = '<span class="hint">解析中…</span>';
      try {
        const t = await api('/api/v1/task', { method: 'POST', body: { instruction } });
        const nodes = (t.nodes || []).map((n) => `<span class="tag ${STEP_TAG[n.status] ?? ''}">${n.icon} ${esc(n.label)} ${esc(n.status)}</span>`).join(' ');
        const body = t.type === 'read' && t.result?.note
          ? `<pre class="code" style="max-height:220px">${esc((t.result.note.content || '').slice(0, 1500))}</pre>`
          : t.type === 'search'
            ? `<div class="hint">${esc(t.result?.query || '')}：${t.result?.count || 0} 条</div>` +
              (t.result?.results || []).slice(0, 6).map((r) => `<div class="mono hint">${esc(r.path)}</div>`).join('')
            : '';
        $('#nlOut').innerHTML = `
          <div class="nl-head"><span class="tag blue">${esc(t.type)}</span>
            <span class="tag ${PIPE_STATUS[t.status]?.[1] ?? ''}">${esc(PIPE_STATUS[t.status]?.[0] || t.status)}</span>
            <span>${esc(t.message || '')}</span>
            ${t.task_id ? `<a href="#" data-task="${t.task_id}">查看任务 #${t.task_id}</a>` : ''}
          </div>
          <div class="hint" style="margin:6px 0">理解成：${esc(t.intent?.action)} · 路径 ${esc(t.intent?.path || '—')} · 置信度 ${esc(String(t.intent?.confidence ?? '—'))}</div>
          ${nodes ? `<div style="margin-bottom:8px">${nodes}</div>` : ''}
          ${body}`;
        $('[data-task]', $('#nlOut'))?.addEventListener('click', (ev) => { ev.preventDefault(); pipeDetail(Number(ev.target.dataset.task), isAdmin, draw); });
        if (t.type !== 'read' && t.type !== 'search') draw();
      } catch (e) {
        $('#nlOut').innerHTML = `<span class="tag err">${esc(e.message)}</span>`;
      } finally {
        btn.disabled = false;
      }
    };
    $('#nlGo').addEventListener('click', runNl);
    $('#nlIn').addEventListener('keydown', (e) => { if (e.key === 'Enter') runNl(); });
  }

  $('#pReload').addEventListener('click', draw);
  $('#pAuto').addEventListener('click', (e) => {
    if (state.timer) { clearInterval(state.timer); state.timer = null; e.target.classList.remove('primary'); toast('已停止自动刷新'); }
    else { state.timer = setInterval(draw, 5000); e.target.classList.add('primary'); toast('每 5 秒自动刷新', 'ok'); }
  });
  if (isAdmin) $('#pNew').addEventListener('click', () => pipeNew(draw));
  await draw();
}

async function pipeNew(after) {
  let vaults = state.vaults;
  if (!vaults?.length) {
    const ov = await api('/api/v1/overview');
    state.vaults = vaults = ov.vaults;
  }
  const m = modal('发起重新编排', `
    <div class="warnbox" style="margin-bottom:14px">重新编排会先出「移动 / 去重 / 补标签」计划，一律转人工确认后才动文件。</div>
    <label class="field"><span>知识库</span><select id="pv">${vaults.map((v) => `<option value="${esc(v.id)}">${esc(v.name)}（${esc(v.id)}）</option>`).join('')}</select></label>
    <label class="field"><span>起始目录</span><input type="text" id="pp" value="/" /></label>
    <label class="field"><span>备注（可选）</span><input type="text" id="pn" placeholder="例如：按 tag 归位，缺标签的进 /归档" /></label>`,
    '<button class="btn" id="pc">取消</button><button class="btn primary" id="pgo">提交给编排流程</button>');
  $('#pc', m).addEventListener('click', () => m.remove());
  $('#pgo', m).addEventListener('click', async () => {
    const btn = $('#pgo', m); btn.disabled = true;
    try {
      const vaultId = $('#pv', m).value;
      const dir = $('#pp', m).value.trim() || '/';
      const note = $('#pn', m).value.trim();
      const r = await api('/api/v1/task', {
        method: 'POST',
        body: {
          instruction: `重新编排 ${vaultId} 的 ${dir} 目录${note ? '：' + note : ''}`,
          vault_id: vaultId,
          path: dir,
        },
      });
      m.remove();
      toast(`${r.message}${r.task_id ? ` · 任务 #${r.task_id}` : ''}`, 'ok');
      after && after();
    } catch (e) { toast(e.message, 'err'); btn.disabled = false; }
  });
}

async function pipeDetail(id, isAdmin, after) {
  const { request: q } = await api(`/api/v1/console/pipeline/requests/${id}`);
  const [sl, sc] = PIPE_STATUS[q.status] || [q.status, ''];
  const [rl, rc] = RISK_TAG[q.risk] || [q.risk || '—', ''];
  const steps = (q.steps || []).map((s) => `
    <div class="step">
      <div class="step-head">
        <span class="step-icon">${s.icon}</span>
        <span class="step-name">${esc(s.label)}</span>
        <span class="tag ${STEP_TAG[s.status] ?? ''}">${esc(s.status)}</span>
        <span class="hint">${s.duration_ms != null ? s.duration_ms + ' ms' : ''}</span>
      </div>
      <div class="step-body">${esc(s.output?.summary || '—')}</div>
      ${s.output ? `<details><summary>查看结构化产出</summary><pre class="code">${esc(JSON.stringify(s.output, null, 2))}</pre></details>` : ''}
    </div>`).join('');
  const diff = q.plan?.diff?.preview;
  const canDecide = isAdmin && ['waiting_human', 'failed'].includes(q.status);
  const body = `
    <div class="chips" style="margin-bottom:14px">
      <span class="chip">#${q.id} · ${esc(KIND_LABEL[q.kind] || q.kind)}</span>
      <span class="chip">状态 <span class="tag ${sc}">${esc(sl)}</span></span>
      <span class="chip">风险 <span class="tag ${rc}">${esc(rl)}</span></span>
      <span class="chip">审核 ${q.score ?? '—'} 分</span>
      <span class="chip">${esc(q.actor)}（${esc(q.actor_kind)}）</span>
      <span class="chip">${fmtTime(q.created_at)}</span>
    </div>
    <div class="kv" style="margin-bottom:14px">
      <div class="k">标题</div><div>${esc(q.title)}</div>
      <div class="k">目标路径</div><div class="mono">${esc(q.target_path || '—')}</div>
      <div class="k">知识库</div><div class="mono">${esc(q.vault_id)}</div>
      ${q.decision ? `<div class="k">人工结论</div><div>${esc(q.decision)} · ${esc(q.decided_by || '')} · <span class="hint">${esc(q.decision_note || '')}</span></div>` : ''}
    </div>
    <h3 style="margin:16px 0 8px">五节点执行明细</h3>
    ${steps || '<div class="empty">尚无节点记录</div>'}
    ${diff ? `<h3 style="margin:16px 0 8px">变更预览</h3><pre class="code">${esc(diff)}</pre>` : ''}
    ${canDecide ? `<div class="hr"></div>
      <label class="field"><span>人工处理意见</span><input type="text" id="pdNote" placeholder="例如：确认覆盖，保留原结构" /></label>` : ''}`;
  const foot = canDecide
    ? '<button class="btn danger" id="pRej">驳回并回滚</button><button class="btn primary" id="pApp">批准执行</button>'
    : '<button class="btn" id="pClose">关闭</button>';
  const m = modal(`编排请求 #${q.id}`, body, foot, true);
  $('#pClose', m)?.addEventListener('click', () => m.remove());
  const decide = async (decision) => {
    try {
      const r = await api(`/api/v1/task/${q.id}/decide`, {
        method: 'POST', body: { decision, note: $('#pdNote', m)?.value.trim() || '' },
      });
      toast(`已${decision === 'approve' ? '批准' : '驳回'}：#${q.id} → ${(PIPE_STATUS[r.status] || [r.status])[0]}`, 'ok');
      m.remove();
      after && after();
    } catch (e) { toast(e.message, 'err'); }
  };
  $('#pApp', m)?.addEventListener('click', () => decide('approve'));
  $('#pRej', m)?.addEventListener('click', () => decide('reject'));
}
