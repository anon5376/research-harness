// The Chat page (/talk): conversations, messages, a composer with pictures, "Make this a job" and API keys, all
// over /talk/api. It rides in /app.js and does nothing on a page without [data-talk]. app.js swaps panes when it
// moves between pages and fires rh:page after each update, so this starts when a Chat pane appears and stops when
// it goes. Every request carries the page's token as ?t=, and POST bodies carry it as "t" too.
(() => {
  'use strict';
  const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'];
  const MAX_IMAGES = 4, MAX_IMAGE_BYTES = 5 * 1024 * 1024, MAX_SYSTEM_BYTES = 64 * 1024;
  // A provider with more models than this (Pi lists hundreds) groups them by their sub-provider and offers a filter.
  const MANY_MODELS = 40;
  const store = {
    get(k) { try { return localStorage.getItem('rh-talk-' + k); } catch (e) { return null; } },
    set(k, v) { try { if (v == null) localStorage.removeItem('rh-talk-' + k); else localStorage.setItem('rh-talk-' + k, v); } catch (e) {} },
  };
  const token = () => new URLSearchParams(location.search).get('t') || '';
  const withToken = url => url + (url.includes('?') ? '&' : '?') + 't=' + encodeURIComponent(token());
  // A same-origin path the page links to; anything else is left out rather than trusted.
  const local = url => typeof url === 'string' && url.startsWith('/') && !url.startsWith('//');

  class ApiError extends Error {
    constructor(message, status) { super(message); this.status = status; }
  }
  async function api(path, body) {
    const url = withToken('/talk/api/' + path);
    const init = body === undefined ? { cache: 'no-store' }
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...body, t: token() }) };
    let r;
    try { r = await fetch(url, init); } catch (e) { throw new ApiError('The app did not answer. Is rh serve still running?', 0); }
    const raw = await r.text();
    let data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch (e) { data = null; }
    if (!r.ok) {
      const said = data && typeof data.error === 'string' ? data.error : '';
      throw new ApiError(said || (r.status === 404 ? 'Not found' : 'HTTP ' + r.status), r.status);
    }
    return data;
  }

  let S = null;  // the running page's state, or null when no Chat pane is shown

  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === 'text') node.textContent = v;
      else if (k === 'style') node.style.cssText = v;
      else if (k in node && typeof v !== 'string') node[k] = v;
      else node.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids) if (kid != null) node.append(kid);
    return node;
  }
  const q = sel => S.root.querySelector(sel);

  function fail(message) {
    const box = q('[data-talk-error]');
    box.textContent = message;
    box.hidden = !message;
  }
  function status(message) { q('[data-talk-status]').textContent = message || ''; }
  const missing = (err, what) => err.status === 404 && !(S && S.backend)
    ? 'The chat backend is not on this server yet: ' + what + ' answered 404. Conversations, sending and keys need it; '
      + 'this page will work once it is merged.'
    : what + ': ' + err.message;

  function when(ts) {
    if (ts == null || ts === '') return '';
    const d = typeof ts === 'number' ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
    return isNaN(d) ? '' : d.toLocaleString();
  }

  // ---- providers and the model select ----
  function routeValue(provider, model) { return JSON.stringify([provider, model]); }
  function renderProviders() {
    const pick = q('[data-talk-route]');
    const want = S.conv && S.conv.provider ? routeValue(S.conv.provider, S.conv.model || '') : store.get('route');
    pick.replaceChildren();
    let many = false;
    for (const p of S.providers) {
      const off = !p.available;
      const note = off ? ' (unavailable)' : p.kind === 'api' && p.has_key === false ? ' (needs a key)' : '';
      const name = p.label || p.id, models = p.models || [];
      const option = (m, text) => el('option', { value: routeValue(p.id, m.id), text, disabled: off, title: m.id });
      if (models.length > MANY_MODELS) {
        // ids like openai-codex/gpt-6.2-sol or openrouter/anthropic/claude-haiku-5.5: one group per sub-provider
        many = true;
        const subs = new Map();
        for (const m of models) {
          const id = String(m.id || ''), cut = id.indexOf('/');
          const sub = cut > 0 ? id.slice(0, cut) : '';
          if (!subs.has(sub)) subs.set(sub, []);
          subs.get(sub).push(option(m, m.label && m.label !== id ? m.label : cut > 0 ? id.slice(cut + 1) : id));
        }
        for (const [sub, options] of [...subs].sort((a, b) => a[0].localeCompare(b[0]))) {
          pick.append(el('optgroup', { label: name + (sub ? ' · ' + sub : '') + note, disabled: off }, ...options));
        }
        continue;
      }
      const group = el('optgroup', { label: name + note, disabled: off });
      for (const m of models) group.append(option(m, m.label || m.id));
      if (!models.length) group.append(el('option', { value: routeValue(p.id, ''), text: name + ' default', disabled: off }));
      pick.append(group);
    }
    q('[data-talk-model-q]').hidden = !many;
    if (!S.providers.length) pick.append(el('option', { value: '', text: S.backend ? 'No providers' : 'Unavailable' }));
    const options = [...pick.options];
    const chosen = options.find(o => o.value === want && !o.disabled) || options.find(o => !o.disabled && o.value);
    if (chosen) chosen.selected = true;
    filterModels();
    const keyPick = q('[data-talk-key-provider]');
    const keyed = S.providers.filter(p => p.kind === 'api');
    keyPick.replaceChildren(...(keyed.length ? keyed : S.providers).map(p => el('option', { value: p.id, text: p.label || p.id })));
    q('[data-talk-keylist]').replaceChildren(...keyed.map(p => el('li', { text: (p.label || p.id) + ': '
      + (p.has_key ? 'key saved' : 'no key') })));
    controls();
  }
  // Hide the models that do not match the filter box; the chosen one always stays, so the select never goes blank.
  function filterModels() {
    const pick = q('[data-talk-route]'), words = q('[data-talk-model-q]').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    for (const g of pick.querySelectorAll('optgroup')) {
      let shown = 0;
      for (const o of g.children) {
        const hay = (g.label + ' ' + o.textContent + ' ' + o.title).toLowerCase();
        o.hidden = !o.selected && !words.every(w => hay.includes(w));
        if (!o.hidden) shown++;
      }
      g.hidden = !shown;
    }
  }
  function providerOf(id) { return S.providers.find(p => p.id === id) || null; }
  function chosenRoute() {
    const v = q('[data-talk-route]').value;
    try { const [provider, model] = JSON.parse(v); return { provider, model }; } catch (e) { return null; }
  }

  // ---- conversations ----
  function renderConversations() {
    const list = q('[data-talk-convs]');
    list.replaceChildren(...S.convs.map(c => {
      const b = el('button', { type: 'button', text: c.title || 'Untitled', 'aria-current': c.id === S.current ? 'true' : null });
      b.addEventListener('click', () => open(c.id));
      const at = when(c.updated);
      if (at) b.title = (c.title || 'Untitled') + ' · ' + at;
      return el('li', {}, b);
    }));
    if (!S.convs.length) list.append(el('li', { text: S.backend ? 'No conversations yet.' : 'None to show.' }));
    q('[data-talk-rename]').disabled = q('[data-talk-delete]').disabled = !S.current || !S.backend;
  }
  async function loadConversations() {
    S.convs = (await api('conversations')) || [];
    renderConversations();
  }
  async function open(id) {
    saveDraft();
    S.current = id;
    S.conv = null;
    S.sig = '';
    S.systemFor = undefined;
    S.stick = true;
    store.set('conv', id);
    renderConversations();
    restoreDraft();
    q('[data-talk-messages]').replaceChildren();
    await refresh();
    renderProviders();
    q('#talk-text').focus();
  }
  async function refresh() {
    clearTimeout(S.timer);
    const id = S.current, mine = S;
    if (!id) { renderConversation(null); return; }
    try {
      const conv = await api('conversations/' + encodeURIComponent(id));
      if (S !== mine || S.current !== id) return;
      fail('');
      renderConversation(conv);
    } catch (err) {
      if (S !== mine || S.current !== id) return;
      if (err.status === 404 && S.backend) {
        S.current = null; S.conv = null; store.set('conv', null);
        status('That conversation is gone.');
        renderConversation(null);
        renderConversations();
        return;
      }
      fail(missing(err, 'GET /talk/api/conversations/' + id));
      if (S.conv && S.conv.busy) S.timer = setTimeout(refresh, 3000);
      return;
    }
    if (S.conv && S.conv.busy) S.timer = setTimeout(refresh, 1000);
  }

  // ---- messages ----
  const WHO = { user: 'You', assistant: 'Assistant', tool: 'Tool', job: 'Job' };
  function source(s) {
    const url = typeof s === 'string' ? s : s && (s.url || s.href);
    const label = typeof s === 'string' ? s : s && (s.title || s.label || s.url || s.href) || '';
    if (typeof url === 'string' && /^https?:\/\//i.test(url)) return el('a', { href: url, rel: 'noopener noreferrer', target: '_blank', text: label });
    if (local(url)) return el('a', { href: withToken(url), text: label });
    return el('code', { text: label || JSON.stringify(s) });
  }
  function message(m) {
    const li = el('li', { 'data-role': m.role });
    const delivery = m.delivery === 'steered' || m.delivery === 'queued' ? m.delivery : '';
    if (delivery) li.dataset.delivery = delivery;
    li.append(el('p', { class: 'talk-who' }, el('strong', { text: WHO[m.role] || m.role || 'Message' }),
      m.ts != null ? ' ' : null, m.ts != null ? el('small', {}, el('time', { text: when(m.ts) })) : null,
      delivery ? ' ' : null, delivery ? el('small', { class: 'talk-tag', text: delivery,
        title: delivery === 'steered' ? 'Sent into the reply that was running' : 'Runs after the current reply' }) : null));
    if (m.role === 'job' && m.job && m.job.id) {
      const href = withToken('/job/' + encodeURIComponent(m.job.id));
      li.append(el('p', {}, el('a', { href, 'data-nav': true, text: 'Job ' + m.job.id }), m.job.state ? ' · ' + m.job.state : ''));
    }
    if (m.tool) {
      const d = el('details', {}, el('summary', { text: 'Tool call: ' + (m.tool.name || 'tool') }));
      const sources = Array.isArray(m.tool.sources) ? m.tool.sources : [];
      d.append(sources.length ? el('ul', {}, ...sources.map(s => el('li', {}, source(s)))) : el('p', { text: 'No sources.' }));
      li.append(d);
    }
    if (typeof m.html === 'string' && m.html) {
      const body = el('div');
      body.innerHTML = m.html;  // sanitized Markdown and LaTeX from the server, inserted as is
      li.append(body);
    } else if (m.text) li.append(el('div', { style: 'white-space:pre-wrap', text: m.text }));
    const pics = (m.images || []).filter(local);
    if (pics.length) li.append(el('p', {}, ...pics.map((src, i) => el('img', { src: withToken(src), alt: 'Attached picture ' + (i + 1), style: 'max-width:240px;max-height:240px' }))));
    return li;
  }
  function renderConversation(conv) {
    S.conv = conv;
    const title = q('[data-talk-title]');
    title.textContent = conv ? conv.title || 'Untitled' : 'Messages';
    const list = q('[data-talk-messages]');
    const msgs = conv && Array.isArray(conv.messages) ? conv.messages : [];
    const sig = JSON.stringify(msgs);
    if (sig !== S.sig) {
      const opened = new Set([...list.querySelectorAll('li[data-id] details[open]')].map(d => d.closest('li').dataset.id));
      list.replaceChildren(...msgs.map(m => {
        const li = message(m);
        if (m.id != null) {
          li.dataset.id = String(m.id);
          if (opened.has(String(m.id))) { const d = li.querySelector('details'); if (d) d.open = true; }
        }
        return li;
      }));
      if (!msgs.length) list.append(el('li', { text: conv ? 'No messages yet. Say something.' : 'Pick a conversation or start one by sending.' }));
      S.sig = sig;
      if (S.stick) list.scrollTop = list.scrollHeight;
    }
    // The saved system prompt fills its box once per opened conversation, so a live refresh never eats an edit.
    const sysFor = conv ? S.current : null;
    if (S.systemFor !== sysFor) {
      S.systemFor = sysFor;
      const box = q('#talk-system');
      box.value = conv && typeof conv.system === 'string' ? conv.system : '';
      q('[data-talk-system-box]').open = Boolean(box.value);
      q('[data-talk-system-note]').textContent = '';
    }
    if (conv && conv.error) fail(conv.error);
    status(conv && conv.busy ? 'Working… Send now steers the reply or queues after it.' : S.sending ? 'Sending…' : '');
    controls();
  }

  // ---- composer ----
  function draft() {
    const k = S.current || '';
    if (!S.drafts.has(k)) S.drafts.set(k, { text: '', images: [] });
    return S.drafts.get(k);
  }
  function saveDraft() { draft().text = q('#talk-text').value; }
  function restoreDraft() { q('#talk-text').value = draft().text; renderPreviews(); }
  function renderPreviews() {
    const pics = draft().images;
    q('[data-talk-previews]').replaceChildren(...pics.map(p => {
      const remove = el('button', { type: 'button', text: 'Remove', 'aria-label': 'Remove ' + p.name });
      remove.addEventListener('click', () => {
        draft().images = draft().images.filter(x => x !== p);
        renderPreviews();
        controls();
      });
      return el('li', {}, el('img', { src: p.url, alt: p.name, style: 'max-width:120px;max-height:120px' }), ' ', remove);
    }));
  }
  function readImage(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
  }
  async function addImages(files) {
    const d = draft();
    let rejected = false;
    for (const file of files) {
      if (d.images.length >= MAX_IMAGES || file.size > MAX_IMAGE_BYTES || !IMAGE_TYPES.includes(file.type)) { rejected = true; continue; }
      const url = await readImage(file);  // a data: URL, which the page's policy allows for images
      d.images.push({ name: file.name || 'pasted image', mime: file.type, url, data: url.slice(url.indexOf(',') + 1) });
    }
    q('[data-talk-images-note]').textContent = rejected ? 'Add up to four PNG, JPEG, WebP or GIF pictures, 5 MiB each.' : '';
    if (S.drafts.get(S.current || '') === d) renderPreviews();
    controls();
  }
  function controls() {
    const busy = Boolean(S.conv && S.conv.busy);
    const text = q('#talk-text').value.trim(), pics = draft().images.length;
    // While a reply runs, Send stays: the message is steered into it when its provider steers, else queued after it.
    const sendBtn = q('[data-talk-send]');
    const running = busy && S.conv ? providerOf(S.conv.provider) : null;
    sendBtn.textContent = !busy ? 'Send' : running && running.steer === true ? 'Steer' : 'Queue';
    sendBtn.disabled = !S.backend || S.sending || !chosenRoute() || (!text && !pics);
    q('[data-talk-cancel]').disabled = !S.backend || !busy;
    const jobBtn = q('[data-talk-job] button[type="submit"]');
    jobBtn.disabled = !S.backend || !S.current;
    for (const o of q('[data-talk-job] select[name="model"]').querySelectorAll('optgroup')) {
      const off = o.dataset.route !== q('[data-talk-job] select[name="kind"]').value;
      o.hidden = o.disabled = off;
    }
    const model = q('[data-talk-job] select[name="model"]');
    if (model.selectedOptions[0] && model.selectedOptions[0].disabled) model.value = '';
  }
  async function send(e) {
    e.preventDefault();
    if (q('[data-talk-send]').disabled) return;
    const route = chosenRoute();
    const box = q('#talk-text');
    const text = box.value.trim();
    const d = draft();
    const images = d.images.map(({ name, mime, data }) => ({ name, mime, data }));
    const system = q('#talk-system').value;
    if (new TextEncoder().encode(system).length > MAX_SYSTEM_BYTES) { fail('The system prompt is over 64 KiB.'); return; }
    // a new conversation takes the prompt with its first message; an open one only when it was edited
    const saved = S.current && S.conv && typeof S.conv.system === 'string' ? S.conv.system : '';
    const withSystem = S.current ? system !== saved : Boolean(system.trim());
    S.sending = true; controls(); status('Sending…');
    const mine = S;
    try {
      let id = S.current;
      if (!id) {
        const made = await api('conversations', { title: text.split('\n')[0].slice(0, 80) || 'Pictures' });
        id = made && made.id;
        if (!id) throw new ApiError('The server did not name the new conversation.', 0);
        S.drafts.delete('');
        S.current = id; store.set('conv', id);
      }
      const body = { text, provider: route.provider, model: route.model, images };
      if (withSystem) body.system = system;
      const sent = await api('conversations/' + encodeURIComponent(id) + '/send', body);
      if (withSystem && S.conv && S.current === id) S.conv.system = system;
      const how = sent && (sent.delivery === 'steered' || sent.delivery === 'queued') ? sent.delivery : '';
      if (S !== mine) return;
      store.set('route', routeValue(route.provider, route.model));
      S.drafts.delete(id);
      box.value = '';
      renderPreviews();
      fail('');
      if (how) status(how === 'steered' ? 'Steered into the running reply.' : 'Queued after the running reply.');
      if (S.conv) S.conv.busy = true;
      await loadConversations().catch(() => {});
      S.sending = false;
      await refresh();
    } catch (err) {
      if (S !== mine) return;
      fail(missing(err, 'Sending'));
      status('');
    } finally {
      if (S === mine) { S.sending = false; controls(); box.focus(); }
    }
  }

  async function act(fn, what) {
    try { fail(''); return await fn(); } catch (err) { fail(missing(err, what)); return undefined; }
  }

  function start(root) {
    S = { root, providers: [], convs: [], current: store.get('conv'), conv: null, sig: '', timer: 0, drafts: new Map(),
          sending: false, backend: false };
    root.dataset.ready = '1';
    // The log keeps its latest message in view while you are at its foot, also when the composer grows or shrinks
    // under it (an opened system prompt, a picture, the model filter); scroll up and it stays where you put it.
    const log = q('[data-talk-messages]');
    S.stick = true;
    log.addEventListener('scroll', () => { if (S && S.root === root) S.stick = log.scrollHeight - log.clientHeight - log.scrollTop < 24; });
    S.resize = new ResizeObserver(() => { if (S && S.root === root && S.stick) log.scrollTop = log.scrollHeight; });
    S.resize.observe(log);
    const text = q('#talk-text'), form = q('[data-talk-composer]');
    form.addEventListener('submit', send);
    text.addEventListener('input', controls);
    text.addEventListener('keydown', e => {
      if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      if (!e.repeat) form.requestSubmit();
    });
    text.addEventListener('paste', e => {
      const files = [...((e.clipboardData && e.clipboardData.files) || [])].filter(f => f.type.startsWith('image/'));
      if (!files.length) return;
      e.preventDefault();
      addImages(files);
    });
    const file = q('[data-talk-file]');
    file.addEventListener('change', () => { addImages([...file.files]); file.value = ''; });
    q('[data-talk-route]').addEventListener('change', controls);
    q('[data-talk-model-q]').addEventListener('input', filterModels);
    q('[data-talk-system-save]').addEventListener('click', () => {
      const system = q('#talk-system').value, note = q('[data-talk-system-note]');
      if (new TextEncoder().encode(system).length > MAX_SYSTEM_BYTES) { fail('The system prompt is over 64 KiB.'); return; }
      if (!S.current) { note.textContent = 'It is sent with your first message.'; return; }
      note.textContent = '';
      const id = S.current;
      act(async () => {
        await api('conversations/' + encodeURIComponent(id) + '/system', { system });
        if (S.conv && S.current === id) S.conv.system = system;
        note.textContent = 'Saved.';
      }, 'Saving the system prompt');
    });
    q('[data-talk-cancel]').addEventListener('click', () => act(async () => {
      await api('conversations/' + encodeURIComponent(S.current) + '/cancel', {});
      await refresh();
    }, 'Cancel'));
    q('[data-talk-new]').addEventListener('click', () => act(async () => {
      const made = await api('conversations', {});
      await loadConversations();
      if (made && made.id) await open(made.id);
    }, 'New chat'));
    const dialog = q('[data-talk-rename-dialog]');
    q('[data-talk-rename]').addEventListener('click', () => {
      dialog.querySelector('input[name="title"]').value = (S.conv && S.conv.title) || '';
      dialog.returnValue = '';  // Escape keeps the last value, so a cancelled rename must not read as a save
      dialog.showModal();
    });
    dialog.addEventListener('close', () => {
      const title = dialog.querySelector('input[name="title"]').value.trim();
      if (dialog.returnValue !== 'save' || !title || !S || !S.current) return;
      act(async () => {
        await api('conversations/' + encodeURIComponent(S.current) + '/rename', { title });
        await loadConversations();
        await refresh();
      }, 'Rename');
    });
    q('[data-talk-delete]').addEventListener('click', () => {
      const name = (S.conv && S.conv.title) || 'this conversation';
      if (!S.current || !confirm('Delete ' + name + '? This cannot be undone.')) return;
      act(async () => {
        await api('conversations/' + encodeURIComponent(S.current) + '/delete', {});
        S.drafts.delete(S.current);
        S.current = null; store.set('conv', null);
        restoreDraft();
        await loadConversations();
        await refresh();
      }, 'Delete');
    });
    const jobForm = q('[data-talk-job]');
    jobForm.querySelector('select[name="kind"]').addEventListener('change', controls);
    jobForm.addEventListener('submit', e => {
      e.preventDefault();
      if (!S.current) return;
      const f = new FormData(jobForm), note = q('[data-talk-job-note]');
      const body = { kind: f.get('kind'), model: f.get('model') || '' };
      for (const k of ['effort', 'repo', 'check']) { const v = String(f.get(k) || '').trim(); if (v) body[k] = v; }
      if (f.get('swarm')) body.swarm = true;
      note.textContent = 'Starting…';
      act(async () => {
        const r = await api('conversations/' + encodeURIComponent(S.current) + '/job', body);
        const id = r && (typeof r.job === 'string' ? r.job : r.job && r.job.id);
        note.replaceChildren(...(id ? ['Started ', el('a', { href: withToken('/job/' + encodeURIComponent(id)), 'data-nav': true, text: id })]
          : ['Started.']));
        await refresh();
      }, 'Make this a job').then(v => { if (v === undefined && note.textContent === 'Starting…') note.textContent = ''; });
    });
    const keyForm = q('[data-talk-keys]');
    keyForm.addEventListener('submit', e => {
      e.preventDefault();
      const input = keyForm.querySelector('input[name="key"]'), note = q('[data-talk-key-note]');
      const provider = q('[data-talk-key-provider]').value, key = input.value;
      input.value = '';  // the key leaves the page in this one request and is never shown again
      if (!provider || !key) return;
      note.textContent = '';
      act(async () => {
        await api('keys', { provider, key });
        note.textContent = 'Key saved.';
        S.providers = (await api('providers')) || [];
        renderProviders();
      }, 'Saving the key');
    });
    q('[data-talk-key-remove]').addEventListener('click', () => {
      const provider = q('[data-talk-key-provider]').value, note = q('[data-talk-key-note]');
      if (!provider) return;
      note.textContent = '';
      act(async () => {
        await api('keys', { provider, key: '' });  // an empty key deletes the stored one
        note.textContent = 'Key removed.';
        S.providers = (await api('providers')) || [];
        renderProviders();
      }, 'Removing the key');
    });
    boot();
  }

  async function boot() {
    const mine = S;
    let asked = 'providers';
    restoreDraft();
    controls();
    try {
      S.providers = (await api('providers')) || [];
      asked = 'conversations';
      if (S !== mine) return;
      await loadConversations();
      S.backend = true;
    } catch (err) {
      if (S !== mine) return;
      S.backend = false;
      fail(missing(err, 'GET /talk/api/' + asked));
      status('');
      renderProviders();
      renderConversations();
      renderConversation(null);
      return;
    }
    if (S !== mine) return;
    if (S.current && !S.convs.some(c => c.id === S.current)) { S.current = null; store.set('conv', null); }
    renderProviders();
    renderConversations();
    status('');
    await refresh();
    renderProviders();
  }

  function stop() {
    if (!S) return;
    clearTimeout(S.timer);
    if (S.resize) S.resize.disconnect();
    S = null;
  }

  function check() {
    const root = document.querySelector('.pane [data-talk]');
    if (S && S.root === root) return;
    stop();
    if (root && !root.dataset.ready) start(root);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', check); else check();
  document.addEventListener('rh:page', check);
})();
