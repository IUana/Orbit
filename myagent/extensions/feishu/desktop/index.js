// 飞书在桌面端的两处：设置页里绑定手机的配对码，首启向导最后一步的接入说明。
import { h, icon, request } from '/js/ui.js';

export function register(ui) {
  ui.css('feishu.css');
  ui.part('settings', { render: pairRow });
  ui.part('wizard', { render: guide });
}

const row = (label, ...control) => h('div', { class: 'field' }, h('label', { text: label }), ...control);

function pairRow() {
  const out = h('div', { class: 'help' });
  let timer = null;
  const pair = async () => {
    try {
      const res = await request({ type: 'feishu_pair' });
      if (!res.running) { out.textContent = res.hint; return; }
      out.replaceChildren('在飞书里给机器人发这 6 位数字（10 分钟内有效）：', h('div', { class: 'pair-code', text: res.code }));
      clearInterval(timer);
      timer = setInterval(async () => {
        const st = await request({ type: 'feishu_status' }).catch(() => null);
        if (!st || st.pairing) return;
        clearInterval(timer);
        out.textContent = st.bound ? '飞书已绑定。' : '配对码已失效，再生成一个。';
      }, 3000);
    } catch (e) { out.textContent = e.message; }
  };
  return row('绑定手机', h('div', {}, h('button', { class: 'btn', onclick: pair }, icon('phone', 15), '生成飞书配对码')), out);
}

function guide() {
  const appId = h('input', { placeholder: 'cli_…' });
  const secret = h('input', { type: 'password', autocomplete: 'off' });
  const out = h('div', { class: 'help' });
  const next = h('div');
  const say = (ok, text) => { out.className = ok ? 'help ok' : 'help err'; out.textContent = text; };
  const typed = () => ({ app_id: appId.value.trim(), app_secret: secret.value.trim() });
  const test = async () => {
    out.className = 'help';
    out.textContent = '测试中…';
    const r = await request({ type: 'feishu_test', ...typed() }, 30000).catch((e) => ({ ok: false, error: e.message }));
    say(r.ok, r.ok ? '凭证可用' : r.error);
  };
  const save = async () => {
    const { app_id, app_secret } = typed();
    if (!app_id || !app_secret) { say(false, '要填 App ID 和 App Secret'); return; }
    try {
      await request({ type: 'settings_set', changes: { FEISHU_APP_ID: app_id, FEISHU_APP_SECRET: app_secret } });
      say(true, '已保存。再绑定手机就能用了，也可以以后在设置页里绑定。');
      next.replaceChildren(pairRow());
    } catch (e) { say(false, e.message); }
  };
  return h('details', { class: 'group' },
    h('summary', {}, icon('phone', 15), '接上飞书，在手机上用'),
    h('ol', { class: 'muted small' },
      h('li', { text: '打开飞书开放平台，创建“企业自建应用”，添加“机器人”能力。' }),
      h('li', { text: '在“事件与回调”里选“使用长连接接收事件”，订阅“接收消息”。' }),
      h('li', { text: '在“权限管理”里开通收发单聊消息的权限，发布版本。' }),
      h('li', { text: '把“凭证与基础信息”里的 App ID 和 App Secret 填到下面。' })),
    row('App ID', appId), row('App Secret', secret),
    row('', h('div', { class: 'btn-row' }, h('button', { class: 'btn', text: '测试', onclick: test }), h('button', { class: 'btn', text: '保存', onclick: save })), out),
    next);
}
