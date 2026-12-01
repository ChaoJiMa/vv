/* 小贝单对话页面：同源SSE显示生成草稿，校验并保存后确认最终答案；浏览器不持久化报告或凭据。 */
'use strict';

const $ = (id) => document.getElementById(id);
// 入场凭据只在此轮内存交换中使用，先清理地址再发请求；刷新仅保留不透明报告会话句柄。
const entryParams = new URL(window.location.href).searchParams;
const hasTicket = entryParams.has('ticket');
const hasLegacy = entryParams.has('reportId') || entryParams.has('token');
const entry = {present: hasTicket || hasLegacy, ticket: entryParams.get('ticket') || '',
  reportId: entryParams.get('reportId') || '', token: entryParams.get('token') || '',
  valid: hasTicket ? entryParams.getAll('ticket').length === 1 && !hasLegacy
    : entryParams.getAll('reportId').length === 1 && entryParams.getAll('token').length === 1};
const initialConversation = entry.present ? '' : entryParams.get('conversation') || '';
if (entry.present) history.replaceState(null, '', window.location.pathname);
entryParams.delete('token'); entryParams.delete('reportId'); entryParams.delete('ticket');
const view = {state: null, csrf: '', busy: false, job: null, pendingTimer: null, source: null, recovering: false, accessVersion: 0, conversation: initialConversation};
const copyIcon = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 9h11v12H9zM15 9V3H3v12h6"/></svg>';

function showBanner(text = '') { $('banner').textContent = text; $('banner').hidden = !text; }
function toast(text) { $('toast').textContent = text; $('toast').hidden = false; window.setTimeout(() => { $('toast').hidden = true; }, 2100); }
function scrollBottom() { requestAnimationFrame(() => { $('thread').scrollTop = $('thread').scrollHeight; }); }

/** 只构造文本节点和有限格式节点，报告/模型正文中的HTML从不作为标记执行。 */
function addInline(parent, text) {
  for (const [index, part] of text.split(/\*\*([^*]+)\*\*/g).entries()) {
    const node = index % 2 ? document.createElement('strong') : document.createTextNode(part);
    if (index % 2) node.textContent = part;
    parent.append(node);
  }
}
function renderAnswer(parent, text) {
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    const heading = /^\*\*([^*]+)\*\*$/.exec(line.trim());
    const element = document.createElement('p');
    if (heading) { element.className = 'answer-heading'; element.textContent = heading[1]; }
    else addInline(element, line);
    parent.append(element);
  }
}

function messageNode(message) {
  const row = document.createElement('article'); row.className = `message ${message.role}`;
  if (message.role === 'assistant') { const avatar = document.createElement('span'); avatar.className = 'message-avatar'; avatar.textContent = '✦'; avatar.setAttribute('aria-hidden', 'true'); row.append(avatar); }
  const column = document.createElement('div'); column.className = 'message-column';
  if (message.role === 'assistant') { const label = document.createElement('div'); label.className = 'message-label'; label.textContent = '小贝'; column.append(label); }
  const bubble = document.createElement('div'); bubble.className = 'bubble';
  if (message.role === 'user') { bubble.textContent = message.text; bubble.style.whiteSpace = 'pre-wrap'; }
  else renderAnswer(bubble, message.text);
  column.append(bubble);
  if (message.role === 'assistant') {
    const meta = document.createElement('div'); meta.className = 'message-meta';
    if (message.time) { const time = document.createElement('time'); const date = new Date(message.time); if (!Number.isNaN(date.valueOf())) { time.dateTime = message.time; time.textContent = new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Shanghai'}).format(date); meta.append(time); } }
    const copy = document.createElement('button'); copy.className = 'copy-button'; copy.type = 'button'; copy.setAttribute('aria-label', '复制小贝的回答'); copy.innerHTML = `${copyIcon}<span>复制</span>`;
    copy.addEventListener('click', async () => { try { await navigator.clipboard.writeText(message.text); toast('已复制回答'); } catch { toast('暂时无法复制，请手动选择文字'); } });
    meta.append(copy); column.append(meta);
  }
  row.append(column); return row;
}

function renderMessages(messages) {
  $('messages').replaceChildren(...messages.map(messageNode));
  $('welcome').hidden = messages.length > 0;
  $('conversation-hint').hidden = messages.length === 0;
  scrollBottom();
}

function inputState() {
  const text = $('question').value;
  $('send-button').disabled = !text.trim() || view.busy || !view.state || !view.state.ready || view.state.loading || view.state.fatal;
  $('question').style.height = 'auto'; $('question').style.height = `${Math.min($('question').scrollHeight, 160)}px`;
  $('character-count').hidden = text.length < 1800; $('character-count').textContent = `${text.length}/2000`;
  $('human-button').disabled = !view.state?.contact;
  document.querySelectorAll('[data-question]').forEach((button) => { button.disabled = view.busy || !view.state || !view.state.ready || view.state.loading || view.state.fatal; });
}

/** 任意请求发现失效均清屏；代次阻止先前在途响应随后重新填回旧消息。 */
function stopForAccess(error) {
  view.accessVersion += 1;
  view.source?.close(); view.source = null;
  clearInterval(view.pendingTimer); view.job = null; view.busy = false; view.recovering = false;
  const expired = [401, 403, 404].includes(error.status);
  if (expired) { view.conversation = ''; history.replaceState(null, '', window.location.pathname); }
  $('question').value = '';
  applyState({...view.state, ready: false, loading: false, messages: [], pending: null, requires_entry: expired,
    can_reconnect: false, error: expired ? '连接已过期，请从报告页面重新进入客服。' : '报告验证暂时不可用，请刷新页面重试。'});
}

async function request(path, options = {}) {
  const accessVersion = view.accessVersion;
  const response = await fetch(path, {...options, credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': view.csrf, 'X-Conversation-ID': view.conversation, ...options.headers}});
  let data;
  try { data = await response.json(); }
  catch { data = null; }
  if (accessVersion !== view.accessVersion) throw Object.assign(new Error('连接状态已更新。'), {accessStopped: true});
  if (!response.ok) {
    const error = new Error(data?.error || '连接暂时中断，请稍后重试。'); error.status = response.status;
    // 提交频率429不撤销有效页面；读取期间限流代表当前权限无法确认，须收起内容。
    if ([401, 403, 503].includes(error.status) || (error.status === 429 && /^\/api\/(session|turn)(\?|$)/.test(path))) {
      stopForAccess(error); error.accessStopped = true;
    }
    throw error;
  }
  if (!data) throw new Error('连接响应无效，请刷新页面重试。');
  return data;
}

function pendingNode(job) {
  const row = messageNode({role: 'assistant', text: '小贝正在核对报告'}); row.classList.add('pending'); row.id = 'pending-message';
  row.setAttribute('aria-busy', 'true');
  const bubble = row.querySelector('.bubble'); bubble.replaceChildren();
  const status = document.createElement('span'); status.id = 'pending-label'; status.textContent = '小贝正在核对报告';
  const dots = document.createElement('span'); dots.className = 'typing-dots'; dots.setAttribute('aria-hidden', 'true'); dots.innerHTML = '<i></i><i></i><i></i>';
  bubble.append(status, dots); row.querySelector('.message-meta')?.remove();
  clearInterval(view.pendingTimer);
  view.pendingTimer = setInterval(() => { const elapsed = Math.max(0, Math.floor(Date.now()/1000 - job.started_at)); if ($('pending-label')) $('pending-label').textContent = elapsed < 10 ? '小贝正在核对报告' : `小贝正在认真解读 · 已等待 ${elapsed} 秒`; }, 1000);
  return row;
}

function applyState(state, {render = true} = {}) {
  view.state = state; view.csrf = state.csrf || view.csrf;
  $('connection-label').textContent = state.requires_entry ? '请从报告页面进入客服' : state.loading ? '正在连接您的对话' : state.ready ? '您的专属对话已连接' : '人工咨询仍可使用';
  $('connection-dot').classList.toggle('ready', state.ready);
  $('demo-tag').hidden = !state.is_demo;
  $('connection-actions').hidden = state.can_reconnect === false || state.ready || state.loading || state.fatal;
  $('privacy-note').textContent = state.notice || '小贝会结合您的报告，为您解释已确认的内容。';
  if (render) renderMessages(state.messages);
  showBanner(state.error || ''); inputState();
}

async function syncSession() {
  const state = await request('/api/session'); applyState(state);
  if (state.pending && !view.job) resumeJob(state.pending);
  if (state.loading) setTimeout(() => syncSession().catch(() => showBanner('连接暂时中断，请刷新页面重试。')), 800);
  return state;
}

function resumeJob(job) {
  view.source?.close();
  view.busy = true; view.job = job.id;
  $('welcome').hidden = true; $('conversation-hint').hidden = false;
  $('messages').append(messageNode({role: 'user', text: job.question}), pendingNode(job)); inputState(); scrollBottom();
  renderPreview(job);
  openJobStream(job.id);
}

/** 使用服务端真实增量更新同一气泡；JSON、引用及思维链不作为客户正文。 */
function renderPreview(job) {
  const row = $('pending-message');
  if (!row) return;
  if (!job.preview) {
    if (row.classList.contains('streaming')) row.replaceWith(pendingNode(job));
    return;
  }
  clearInterval(view.pendingTimer);
  if (!row.classList.contains('streaming')) {
    row.classList.add('streaming');
    const label = document.createElement('div'); label.className = 'stream-status';
    label.textContent = '正在生成，内容待确认';
    row.querySelector('.message-column').insertBefore(label, row.querySelector('.bubble'));
  }
  const bubble = row.querySelector('.bubble'); bubble.replaceChildren();
  renderAnswer(bubble, job.preview); scrollBottom();
}

/** 结束时用校验且加密保存成功的答案整体替换草稿；失败草稿不留在消息列表。 */
async function finishJob(job) {
  if (view.job !== job.id) return;
  view.source?.close(); view.source = null;
  clearInterval(view.pendingTimer); view.job = null;
  try {
    await syncSession();
    if (job.status === 'error') {
      $('welcome').hidden = true;
      $('messages').append(messageNode({role: 'user', text: job.question}));
      const failed = messageNode({role: 'assistant', text: job.error});
      if (!job.fatal) { const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'retry-button'; retry.textContent = '重新发送'; retry.addEventListener('click', () => send(job.question)); failed.querySelector('.message-column').append(retry); }
      $('messages').append(failed); scrollBottom();
    }
  } catch (error) {
    $('pending-message')?.remove();
    if (!error.accessStopped) showBanner('回答状态已更新，请刷新页面查看已保存的对话。');
  } finally { view.busy = false; inputState(); }
}

/** EventSource只重连只读订阅；确认丢失或网络恢复均不重发模型问题。 */
function openJobStream(id) {
  const query = new URLSearchParams({id, conversation: view.conversation});
  const source = new EventSource(`/api/stream?${query}`); view.source = source;
  source.addEventListener('denied', (event) => {
    if (view.source !== source) return;
    try { stopForAccess(JSON.parse(event.data)); } catch { stopForAccess({status: 401}); }
  });
  source.addEventListener('turn', (event) => {
    if (view.job !== id || view.source !== source) return;
    let job;
    try { job = JSON.parse(event.data); } catch { source.close(); recover(); return; }
    showBanner();
    if (job.status === 'pending') renderPreview(job);
    else finishJob(job);
  });
  const recover = async () => {
    if (view.job !== id || view.source !== source || view.recovering) return;
    view.recovering = true;
    // 重新验权期间撤回生成草稿，不能继续保留已失去验证状态的新增内容。
    renderPreview({preview: '', started_at: Date.now()/1000});
    showBanner('连接暂时中断，正在恢复这条回答……');
    try {
      const job = await request(`/api/turn?id=${encodeURIComponent(id)}`);
      if (job.status === 'pending') {
        renderPreview(job);
        if (source.readyState === EventSource.CLOSED) setTimeout(() => { if (view.job === id) openJobStream(id); }, 1500);
      } else await finishJob(job);
    } catch (error) {
      if (!error.accessStopped && [401, 403, 404, 429, 503].includes(error.status)) stopForAccess(error);
    } finally { view.recovering = false; }
  };
  source.onerror = recover;
  source.onopen = () => {
    if (view.job === id) showBanner();
  };
}

async function send(question = $('question').value) {
  if (view.busy || !view.state?.ready || view.state.fatal || !question.trim() || question.length > 2000) return;
  const previousCount = view.state?.messages.length || 0;
  question = question.trim(); view.busy = true; inputState(); showBanner();
  try {
    const job = await request('/api/messages', {method: 'POST', body: JSON.stringify({question})});
    $('question').value = '';
    resumeJob({id: job.id, question, started_at: Date.now()/1000});
  } catch (error) {
    if (error.accessStopped) return;
    // 接收确认丢失时先查询服务端，已有任务继续等待，不把同一问题再次入队。
    try {
      const state = await request('/api/session'); applyState(state);
      if (state.pending) { view.job = null; resumeJob(state.pending); return; }
      if (state.messages.length >= previousCount + 2 && state.messages.at(-2)?.role === 'user' && state.messages.at(-2).text === question) {
        // 本地短答可能在确认到达前就完成；已有最终回答时不再提示用户重复发送。
        $('question').value = ''; view.busy = false; inputState(); return;
      }
    } catch (syncError) { if (syncError.accessStopped) return; }
    view.busy = false; showBanner(error.message); inputState();
  }
}

$('message-form').addEventListener('submit', (event) => { event.preventDefault(); send(); });
$('question').addEventListener('input', inputState);
$('question').addEventListener('keydown', (event) => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) { event.preventDefault(); send(); } });
$('human-button').addEventListener('click', () => { $('human-contact').textContent = view.state.contact; $('human-dialog').showModal(); });
$('reconnect-button').addEventListener('click', async () => {
  // 仅重试已验权报告的初始化，不调用验证码登录，不切换用户或报告。
  $('reconnect-button').disabled = true;
  try { await request('/api/reconnect', {method: 'POST', body: '{}'}); await syncSession(); }
  catch (error) { showBanner(error.message); }
  finally { $('reconnect-button').disabled = false; }
});
$('close-human').addEventListener('click', () => $('human-dialog').close());
document.querySelectorAll('[data-question]').forEach((button) => button.addEventListener('click', () => send(button.dataset.question)));
document.addEventListener('visibilitychange', () => { if (!document.hidden && !view.busy) syncSession().catch(() => {}); });
/** 使用链接凭据换取当前浏览器的报告会话；缺少参数时只显示入场提示。 */
async function startConversation() {
  if (!entry.present) return syncSession();
  view.busy = true;
  try {
    await syncSession();
    if (!entry.valid || (!entry.ticket && (!entry.reportId || !entry.token))) throw new Error('入口链接不完整，请从报告页面重新进入客服。');
    $('connection-label').textContent = '正在核对您的报告';
    showBanner('正在连接这份报告的专属对话……');
    const payload = entry.ticket ? {ticket: entry.ticket} : {reportId: entry.reportId, token: entry.token};
    const result = await request('/api/bootstrap', {method: 'POST', body: JSON.stringify(payload)});
    view.conversation = result.conversation;
    history.replaceState(null, '', `${window.location.pathname}?${new URLSearchParams({conversation: view.conversation})}`);
    await syncSession();
  } finally {
    entry.token = ''; entry.reportId = ''; entry.ticket = '';
    view.busy = false; inputState();
  }
}
inputState();
startConversation().catch(async (error) => {
  if (error.status === 401 && view.conversation) {
    view.conversation = '';
    history.replaceState(null, '', window.location.pathname);
    try { await syncSession(); } catch { /* 服务不可用时保持输入关闭。 */ }
  }
  if (view.state?.requires_entry) applyState(view.state, {render: false});
  showBanner(error.status === 401 ? '登录已过期，请从报告页面重新进入客服。' : error.message || '暂时无法连接小贝，请稍后从报告页面重新进入。');
});
