// 首启向导（D70，D71 换皮）：模型 → 功能 → 关于你 → 完成（开着的扩展可以在这页放自己的设置步骤）→ 重启网关。
import { $, h, icon } from './dom.js';
import { parts } from './extensions.js';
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
  const enabled = new Set(wiz.extensions.filter((x) => x.on).map((x) => x.name));
  const cards = (official) => h('div', { class: 'module-grid' }, wiz.extensions.filter((x) => x.official === official).map((x) => {
    const cb = h('input', { type: 'checkbox', checked: x.on });
    cb.addEventListener('change', () => (cb.checked ? enabled.add(x.name) : enabled.delete(x.name)));
    return h('label', { class: 'module-card' }, cb, h('span', {}, x.title, h('span', { class: 'help', text: x.description })));
  }));
  const out = h('span', { class: 'err' });
  frame('modules',
    h('h2', { class: 'serif', text: '想用哪些功能？' }),
    h('p', { class: 'muted', text: '记忆、提醒、任务、笔记是基础功能，一直开着。下面这些随时可以在设置里改，也可以直接跟我说。' }),
    cards(true),
    h('div', { class: 'ext-kind', text: '可选，用得上再勾' }),
    cards(false),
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
  const extra = (wiz.extra_questions || []).map((q) => ({ q, input: h('input', { placeholder: `例：${q.example}` }) }));     // 开着的扩展多问的
  const out = h('div');
  const answers = () => Object.fromEntries(areas.map(({ q, ta }) => [q.key, ta.value]));
  const extras = () => Object.fromEntries(extra.map(({ q, input }) => [q.key, input.value]));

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
      await request({ type: 'wizard_profile', answers: answers(), confirm: true, extra: extras() });
      await refreshWizard();
      finish();
    } catch (e) { out.replaceChildren(h('p', { class: 'err', text: e.message })); }
  }

  frame('profile',
    h('h2', { class: 'serif', text: '简单说说你自己' }),
    h('p', { class: 'muted', text: '这些只用来让回答更贴近你。原话保存，不会被改写；都可以留空。' }),
    ...areas.map(({ q, ta }) => field(q.title, ta, h('div', { class: 'help', text: q.prompt }))),
    ...extra.map(({ q, input }) => field(q.label, input)),
    out,
    h('div', { class: 'row-end' },
      h('button', { class: 'btn ghost', text: '跳过', onclick: finish }),
      h('button', { class: 'btn', text: '预览', onclick: preview })));
}

function finish() {
  const out = h('span', { class: 'muted' });
  frame('finish',
    h('h2', { class: 'serif', text: '差不多了' }),
    h('p', { class: 'muted', text: '点“开始使用”后会重启一次网关，让模型设置生效。' }),
    ...parts('wizard').map((p) => p.render()),
    h('div', { class: 'row-end' }, out, h('button', { class: 'btn primary', text: '开始使用', onclick: async () => {
      try {
        out.textContent = '正在重启网关…';
        await request({ type: 'wizard_finish' });
        wizard.hidden = true;
        await restartGateway();
      } catch (e) { out.className = 'err'; out.textContent = e.message; }
    } })));
}
