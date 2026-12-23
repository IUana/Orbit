// 首启向导（D70，D71 换皮）：模型 → 功能 → 关于你 → 完成（可选接飞书）→ 重启网关。
import { $, h, icon } from './dom.js';
import { request } from './gw.js';
import { sys } from './chat.js';
import { restartGateway } from './settings.js';

const wizard = $('#wizard');
const body = $('#wizard-body');
let wiz = null;

export async function refreshWizard() {
  wiz = await request({ type: 'wizard_state' });
  return wiz;
}

export async function checkWizard() {
  try {
    await refreshWizard();
    if (wiz.step !== 'done') renderWizard(wiz.step);
    else wizard.hidden = true;
  } catch (e) {
    sys(e.message, true);
  }
}

const STEPS = [['models', '模型'], ['modules', '功能'], ['profile', '关于你'], ['finish', '完成']];

function frame(step, ...content) {
  const at = STEPS.findIndex(([id]) => id === step);
  body.replaceChildren(
    h('div', { class: 'wiz-head' },
      h('span', { class: 'wiz-logo mark', 'aria-hidden': 'true' }),
      h('div', { class: 'steps' }, STEPS.map(([id, label], k) =>
        h('span', { class: k < at ? 'done' : k === at ? 'on' : '' }, k < at ? icon('check', 12) : h('b', { text: `${k + 1}` }), label)))),
    ...content);
  wizard.hidden = false;
}

function field(label, control, help) {
  return h('div', { class: 'field' }, h('label', { text: label }), control, help || null);
}

function providerSelect(list, value) {
  return h('select', {}, list.map((p) => h('option', { value: p.id, text: p.name, selected: p.id === value })));
}

function renderWizard(step) {
  if (step === 'models') return models();
  if (step === 'modules') return modulesStep();
  if (step === 'profile') return profile();
  return finish();
}

function models() {
  const providers = wiz.providers || [];
  const byId = Object.fromEntries(providers.map((p) => [p.id, p]));
  const chatSel = providerSelect(providers, 'deepseek');
  const chatKey = h('input', { type: 'password', autocomplete: 'off', placeholder: '粘贴 API Key' });
  const chatModel = h('input', { list: 'model-list', placeholder: '先点“测试”拿模型列表，或直接填模型名' });
  const chatUrl = h('input', { placeholder: 'https://…/v1' });
  const modelList = h('datalist', { id: 'model-list' });
  const chatOut = h('div', { class: 'help' });
  const chatUrlRow = field('接口地址', chatUrl);

  const embProviders = providers.filter((p) => p.has_embedding || p.id === 'custom');
  const embSel = providerSelect(embProviders, 'siliconflow');
  const embKey = h('input', { type: 'password', autocomplete: 'off', placeholder: '粘贴向量厂商的 API Key' });
  const embModel = h('input', { placeholder: '向量模型名' });
  const embUrl = h('input', { placeholder: 'https://…/v1' });
  const embOut = h('div', { class: 'help' });
  const embUrlRow = field('接口地址', embUrl);
  const embBox = h('div', { class: 'group' }, h('h4', { text: '向量模型（记忆检索用）' }),
    h('p', { class: 'muted small', text: '你选的对话厂商没有向量模型，再选一家有向量模型的厂商（硅基流动、通义、智谱都有）。' }),
    field('厂商', embSel), field('API Key', embKey), field('模型', embModel), embUrlRow,
    field('', h('div', {}, h('button', { class: 'btn', text: '测试向量模型', onclick: testEmb })), embOut));

  const sync = () => {
    const p = byId[chatSel.value];
    chatUrlRow.hidden = p.id !== 'custom';
    chatOut.textContent = p.note || '';
    embBox.hidden = p.has_embedding;
    const e = byId[embSel.value];
    embUrlRow.hidden = e.id !== 'custom';
    if (!embModel.value || embModel.dataset.auto) { embModel.value = e.embedding_model || ''; embModel.dataset.auto = '1'; }
  };
  chatSel.addEventListener('change', sync);
  embSel.addEventListener('change', () => { embModel.dataset.auto = '1'; embModel.value = ''; sync(); });
  embModel.addEventListener('input', () => { delete embModel.dataset.auto; });

  const chatSpec = () => ({ provider: chatSel.value, api_key: chatKey.value.trim(), model: chatModel.value.trim(),
    base_url: chatSel.value === 'custom' ? chatUrl.value.trim() : undefined });
  const embSpec = () => (byId[chatSel.value].has_embedding ? null : {
    provider: embSel.value, api_key: embKey.value.trim(), model: embModel.value.trim(),
    base_url: embSel.value === 'custom' ? embUrl.value.trim() : undefined });

  async function testChat() {
    chatOut.className = 'help';
    chatOut.textContent = '测试中…';
    try {
      const r = await request({ type: 'wizard_test_chat', ...chatSpec() }, 40000);
      modelList.replaceChildren(...(r.models || []).map((m) => h('option', { value: m })));
      if (!chatModel.value && r.models?.length) chatModel.value = r.models[0];
      chatOut.className = r.ok ? 'help ok' : 'help err';
      chatOut.textContent = r.ok ? `可以用${r.models?.length ? `，有 ${r.models.length} 个模型可选` : ''}` : r.error;
    } catch (e) { chatOut.className = 'help err'; chatOut.textContent = e.message; }
  }
  async function testEmb() {
    const spec = embSpec() || { provider: chatSel.value, api_key: chatKey.value.trim() };
    embOut.className = 'help';
    embOut.textContent = '测试中…';
    try {
      const r = await request({ type: 'wizard_test_embedding', ...spec }, 40000);
      embOut.className = r.ok ? 'help ok' : 'help err';
      embOut.textContent = r.ok ? `可以用（${r.model}，${r.dim} 维）` : r.error;
    } catch (e) { embOut.className = 'help err'; embOut.textContent = e.message; }
  }
  const saveOut = h('span', { class: 'err' });
  async function save() {
    try {
      await request({ type: 'wizard_save_models', chat: chatSpec(), embedding: embSpec() });
      await refreshWizard();
      renderWizard(wiz.step === 'models' ? 'modules' : wiz.step);
    } catch (e) { saveOut.textContent = e.message; }
  }

  frame('models',
    h('h2', { class: 'serif', text: '欢迎使用 Orbit' }),
    h('p', { class: 'slogan', text: 'Keep your focus. I’ll keep the orbit.' }),
    h('p', { class: 'muted', text: '先接上一个大模型。API Key 只存在这台电脑的 .env 文件里，不会上传到别处。' }),
    h('div', { class: 'group' }, h('h4', { text: '对话模型' }),
      field('厂商', chatSel), field('API Key', chatKey), chatUrlRow, field('模型', chatModel), modelList,
      field('', h('div', {}, h('button', { class: 'btn', text: '测试', onclick: testChat })), chatOut)),
    embBox,
    h('div', { class: 'row-end' }, saveOut, h('button', { class: 'btn primary', text: '保存，下一步', onclick: save })));
  sync();
}

function modulesStep() {
  const enabled = new Set(wiz.modules.enabled || []);
  const boxes = Object.entries(wiz.modules.available || {}).map(([key, label]) => {
    const cb = h('input', { type: 'checkbox', checked: enabled.has(key) });
    cb.addEventListener('change', () => (cb.checked ? enabled.add(key) : enabled.delete(key)));
    return h('label', { class: 'module-card' }, cb, h('span', { text: label }));
  });
  const out = h('span', { class: 'err' });
  frame('modules',
    h('h2', { class: 'serif', text: '想用哪些功能？' }),
    h('p', { class: 'muted', text: '记忆、提醒、任务、笔记是基础功能，一直开着。下面这些随时可以在设置里改，也可以直接跟我说。' }),
    h('div', { class: 'module-grid' }, boxes),
    h('div', { class: 'row-end' }, out, h('button', { class: 'btn primary', text: '下一步', onclick: async () => {
      try {
        await request({ type: 'wizard_modules', modules: [...enabled] });
        await refreshWizard();
        renderWizard(wiz.step === 'modules' ? 'profile' : wiz.step);
      } catch (e) { out.textContent = e.message; }
    } })));
}

const BLOCK_NAMES = { user_profile: '关于你', study_profile: '学习画像', life_profile: '生活画像', current_focus: '近期重心', proactive_prefs: '推送偏好' };

function profile() {
  const areas = (wiz.questions || []).map((q) => ({ q, ta: h('textarea', { rows: 2, placeholder: q.example ? `例：${q.example}` : '' }) }));
  const papers = (wiz.modules.enabled || []).includes('papers');
  const kw = h('input', { placeholder: '比如：大模型安全, agent 记忆（逗号分隔，可不填）' });
  const out = h('div');
  const answers = () => Object.fromEntries(areas.map(({ q, ta }) => [q.key, ta.value]));
  const keywords = () => kw.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);

  async function preview() {
    try {
      const r = await request({ type: 'wizard_profile', answers: answers(), confirm: false });
      if (!Object.keys(r.draft || {}).length) { out.replaceChildren(h('p', { class: 'muted', text: r.message || '都空着，没有可写的。' })); return; }
      out.replaceChildren(
        h('p', { class: 'muted', text: '会这样记下来（之后可以在对话里改）：' }),
        h('pre', { class: 'summary', text: Object.entries(r.draft).map(([k, v]) => `【${BLOCK_NAMES[k] || k}】\n${v}`).join('\n\n') }),
        h('div', { class: 'row-end' }, h('button', { class: 'btn primary', text: '确认写入', onclick: commit })));
    } catch (e) { out.replaceChildren(h('p', { class: 'err', text: e.message })); }
  }
  async function commit() {
    try {
      await request({ type: 'wizard_profile', answers: answers(), confirm: true, keywords: papers ? keywords() : undefined });
      await refreshWizard();
      finish();
    } catch (e) { out.replaceChildren(h('p', { class: 'err', text: e.message })); }
  }

  frame('profile',
    h('h2', { class: 'serif', text: '简单说说你自己' }),
    h('p', { class: 'muted', text: '这些只用来让回答更贴近你。原话保存，不会被改写；都可以留空。' }),
    ...areas.map(({ q, ta }) => field(q.title, ta, h('div', { class: 'help', text: q.prompt }))),
    papers ? field('论文关键词', kw) : null,
    out,
    h('div', { class: 'row-end' },
      h('button', { class: 'btn ghost', text: '跳过', onclick: finish }),
      h('button', { class: 'btn', text: '预览', onclick: preview })));
}

function finish() {
  const out = h('span', { class: 'muted' });
  const appId = h('input', { placeholder: 'cli_…' });
  const secret = h('input', { type: 'password', autocomplete: 'off' });
  const fsOut = h('div', { class: 'help' });
  const feishu = h('details', { class: 'group' },
    h('summary', {}, icon('phone', 15), wiz.feishu_configured ? '飞书已配置（可在设置页生成配对码）' : '想在手机上用？接上飞书（可选）'),
    h('ol', { class: 'muted small' },
      h('li', { text: '打开飞书开放平台，创建“企业自建应用”，添加“机器人”能力。' }),
      h('li', { text: '在“事件与回调”里选“使用长连接接收事件”，订阅“接收消息”。' }),
      h('li', { text: '在“权限管理”里开通收发单聊消息的权限，发布版本。' }),
      h('li', { text: '把“凭证与基础信息”里的 App ID 和 App Secret 填到下面。' })),
    field('App ID', appId), field('App Secret', secret),
    field('', h('div', { class: 'btn-row' },
      h('button', { class: 'btn', text: '测试', onclick: async () => {
        fsOut.textContent = '测试中…';
        const r = await request({ type: 'wizard_test_feishu', app_id: appId.value.trim(), app_secret: secret.value.trim() }, 30000)
          .catch((e) => ({ ok: false, error: e.message }));
        fsOut.className = r.ok ? 'help ok' : 'help err';
        fsOut.textContent = r.ok ? '凭证可用' : r.error;
      } }),
      h('button', { class: 'btn', text: '保存', onclick: async () => {
        const r = await request({ type: 'wizard_save_feishu', app_id: appId.value.trim(), app_secret: secret.value.trim() })
          .catch((e) => ({ error: e.message }));
        fsOut.className = r.error ? 'help err' : 'help ok';
        fsOut.textContent = r.error || '已保存。完成向导重启后，到“设置 → 飞书”生成配对码绑定手机。';
      } })), fsOut));

  frame('finish',
    h('h2', { class: 'serif', text: '差不多了' }),
    h('p', { class: 'muted', text: '点“开始使用”后会重启一次网关，让模型和功能设置生效。' }),
    feishu,
    h('div', { class: 'row-end' }, out, h('button', { class: 'btn primary', text: '开始使用', onclick: async () => {
      try {
        out.textContent = '正在重启网关…';
        await request({ type: 'wizard_finish' });
        wizard.hidden = true;
        await restartGateway();
      } catch (e) { out.className = 'err'; out.textContent = e.message; }
    } })));
}
