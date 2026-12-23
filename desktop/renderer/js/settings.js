// 设置页：外观（本机偏好）、权限模式、PA_HOME/.env 的各组字段、五个 TOML 配置文件、飞书配对码。
import { $, h, icon } from './dom.js';
import { request, state } from './gw.js';
import { renderPermission, sys } from './chat.js';
import { closeModal, openModal } from './modal.js';
import { WELCOME_KEY, welcomeMode } from './welcome.js';

let modules = null;               // 模块名 → 说明（来自 wizard_state）
const edits = new Map();          // key -> 新值（只发改过的）

// ---------- 外观：跟随系统 / 浅 / 深（D71 ①）。是这台电脑的偏好，存 localStorage，不进网关 ----------
const THEMES = [['system', '跟随系统'], ['light', '浅色'], ['dark', '深色']];

export function savedTheme() {
  try { return localStorage.getItem('theme') || 'system'; } catch { return 'system'; }
}

export function applyTheme(mode) {
  try { localStorage.setItem('theme', mode); } catch { /* 隐私模式下存不了也无妨 */ }
  return window.gw.setTheme(mode).catch(() => {});
}

function segmented(options, current, onPick) {
  const box = h('div', { class: 'segmented' });
  for (const [id, label] of options) {
    box.append(h('button', { class: id === current ? 'on' : '', text: label, onclick: () => {
      box.querySelectorAll('button').forEach((b) => b.classList.remove('on'));
      box.querySelector(`[data-id="${id}"]`).classList.add('on');
      onPick(id);
    }, dataset: { id } }));
  }
  return box;
}

function localGroup() {
  return h('div', { class: 'group' },
    h('h4', {}, icon('sun', 16), '外观与权限'),
    h('div', { class: 'field' }, h('label', { text: '颜色' }),
      segmented(THEMES, savedTheme(), applyTheme),
      h('div', { class: 'help', text: '只影响这台电脑上的桌面应用' })),
    h('div', { class: 'field' }, h('label', { text: '欢迎页' }),
      segmented([['particles', '散成粒子'], ['fade', '只淡出']], welcomeMode(), (id) => {
        try { localStorage.setItem(WELCOME_KEY, id); } catch { /* 存不了就还是默认 */ }
      }),
      h('div', { class: 'help', text: '每次打开停约一秒半，下次打开生效' })),
    h('div', { class: 'field' }, h('label', { text: '权限模式' }),
      segmented([['standard', '标准'], ['ask', '每步都问'], ['readonly', '只读']], state.status.permission || 'standard', async (id) => {
        try {
          const res = await request({ type: 'permission_set', mode: id });
          state.status.permission = res.mode;
          state.status.permission_label = { standard: '标准', ask: '每步都问', readonly: '只读' }[res.mode];
          renderPermission();
          flash(res.text);
        } catch (e) { flash(e.message, true); }
      }),
      h('div', { class: 'help', text: '只能比默认更严：没有“全部自动”。输入框左边的“+”菜单里也能切换' })));
}

// ---------- 字段 ----------
function fieldInput(f, onChange) {
  if (f.kind === 'modules') {
    const enabled = new Set(String(f.value || '').split(',').map((s) => s.trim()).filter(Boolean));
    const box = h('div', { class: 'checks' });
    for (const [key, label] of Object.entries(modules || {})) {
      const cb = h('input', { type: 'checkbox', checked: enabled.has(key) });
      cb.addEventListener('change', () => {
        if (cb.checked) enabled.add(key); else enabled.delete(key);
        onChange([...enabled].join(',') || ',');
      });
      box.append(h('label', { class: 'check-label' }, cb, label));
    }
    if (!box.childElementCount) box.append(h('input', { value: f.value || '', oninput: (e) => onChange(e.target.value) }));
    return box;
  }
  if (f.kind === 'choice' && String(f.choices) === 'on,off') {
    const cur = (f.value || f.default) !== 'off';
    const sw = h('input', { type: 'checkbox', class: 'switch', checked: cur });
    sw.addEventListener('change', () => onChange(sw.checked ? 'on' : 'off'));
    return h('label', { class: 'switch-wrap' }, sw, h('span', { class: 'track' }));
  }
  if (f.kind === 'choice') {
    return h('select', { onchange: (e) => onChange(e.target.value) },
      (f.choices || []).map((c) => h('option', { value: c, text: c, selected: c === (f.value || f.default) })));
  }
  if (f.kind === 'secret') {
    return h('input', { type: 'password', autocomplete: 'off', placeholder: f.set ? `${f.value}（留空不改）` : '未填写',
      oninput: (e) => onChange(e.target.value || null) });
  }
  return h('input', { type: f.kind === 'time' ? 'time' : 'text', value: f.value || '', placeholder: f.default || '',
    oninput: (e) => onChange(e.target.value) });
}

function flash(text, error = false) {
  const el = $('#settings-msg');
  el.replaceChildren(h('span', { class: error ? 'err' : 'ok', text }));
}

export async function loadSettings() {
  if (!modules) {
    const wiz = await request({ type: 'wizard_state' }).catch(() => null);
    modules = wiz?.modules?.available || {};
  }
  const view = await request({ type: 'settings_get' });
  edits.clear();
  $('#settings-file').textContent = view.env_file;
  $('#settings-msg').replaceChildren();
  const form = $('#settings-form');
  form.replaceChildren(localGroup());
  for (const [gid, g] of Object.entries(view.groups)) {
    if (!g.fields.length) continue;
    const box = h('div', { class: `group${gid === 'developer' ? ' dev' : ''}` }, h('h4', { text: g.label }));
    if (gid === 'feishu') box.append(feishuPairRow());
    for (const f of g.fields) {
      box.append(h('div', { class: 'field' },
        h('label', { text: `${f.label}${f.required ? ' *' : ''}`, title: f.key }),
        fieldInput(f, (v) => edits.set(f.key, v)),
        f.help || f.source === 'env' || f.restart
          ? h('div', { class: 'help' }, f.help || '', f.restart ? '（改了要重启网关）' : '',
            f.source === 'env' ? h('span', { class: 'src', text: ' 当前被环境变量覆盖，这里改了不生效' }) : null)
          : null));
    }
    form.append(box);
  }
  $('#files').replaceChildren(...(view.files || []).map((f) => h('div', { class: 'file-row' },
    h('div', {}, h('div', { class: 'title', text: f.label }), h('div', { class: 'muted small', text: `${f.name}${f.exists ? '' : ' · 还没有'}` })),
    h('button', { class: 'btn', text: '编辑', onclick: () => editFile(f.name) }))));
}

$('#settings-save').addEventListener('click', async () => {
  if (!edits.size) { flash('没有改动。'); return; }
  try {
    const res = await request({ type: 'settings_set', changes: Object.fromEntries(edits) });
    const parts = [res.changed.length ? `已保存 ${res.changed.length} 项` : '值和原来一样，没有写入'];
    if (res.applied?.length) parts.push('早晚报等已立即生效');
    if (res.overridden?.length) parts.push(`${res.overridden.join('、')} 被环境变量覆盖，暂不生效`);
    if (res.restart) parts.push('有改动要重启网关才生效');
    await loadSettings();
    flash(parts.join('；'));
    if (res.restart) $('#settings-msg').append(' ', h('button', { class: 'btn', text: '现在重启', onclick: restartGateway }));
  } catch (e) {
    flash(e.message, true);
  }
});
$('#settings-restart').addEventListener('click', restartGateway);

export async function restartGateway() {
  sys('正在重启网关…');
  const ok = await window.gw.restart();
  if (ok) sys('网关已重启。');
  return ok;
}

async function editFile(name) {
  const f = await request({ type: 'config_file_get', name }).catch((e) => { flash(e.message, true); return null; });
  if (!f) return;
  const ta = h('textarea', { class: 'code-edit', spellcheck: 'false' });
  ta.value = f.text || '';
  const status = h('span', { class: 'muted' });
  openModal([
    h('h3', { text: `${f.label || name}` }),
    h('p', { class: 'muted small', text: `${name} · 保存前会检查格式，旧版本留在 .bak` }),
    ta,
    h('div', { class: 'row-end' }, status,
      h('button', { class: 'btn ghost', text: '取消', onclick: closeModal }),
      h('button', { class: 'btn primary', text: '保存', onclick: async () => {
        try {
          const res = await request({ type: 'config_file_set', name, text: ta.value });
          closeModal();
          flash(`${name} 已保存${res.restart ? '，重启网关后生效' : ''}`);
          loadSettings().catch(() => {});
        } catch (e) {
          status.className = 'err';
          status.textContent = e.message;      // 比如 TOML 语法错误：不写入
        }
      } })),
  ], { wide: true });
}

function feishuPairRow() {
  const out = h('div', { class: 'help' });
  let timer = null;
  const pair = async () => {
    try {
      const res = await request({ type: 'wizard_feishu_pair' });
      if (!res.running) { out.textContent = res.hint || '飞书还没连上'; return; }
      out.replaceChildren('在飞书里给机器人发这 6 位数字（10 分钟内有效）：', h('div', { class: 'pair-code', text: res.code }));
      clearInterval(timer);
      timer = setInterval(async () => {
        const st = await request({ type: 'wizard_feishu_status' }).catch(() => null);
        if (st?.bound && !st.pairing) { clearInterval(timer); out.textContent = '飞书已绑定。'; }
        else if (st && !st.pairing) { clearInterval(timer); out.textContent = '配对码已失效，再生成一个。'; }
      }, 3000);
    } catch (e) { out.textContent = e.message; }
  };
  return h('div', { class: 'field' }, h('label', { text: '手机入口' }),
    h('div', {}, h('button', { class: 'btn', onclick: pair }, icon('phone', 15), '生成飞书配对码')), out);
}
