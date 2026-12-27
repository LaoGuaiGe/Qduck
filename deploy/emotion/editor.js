// 小鸭人格与偏好编辑器：出厂默认 + 用户自定义 + 恢复默认。
// 只负责调用 /api/persona，不接触动作、控制权或安全配置。
(() => {
  'use strict';
  const showEmotion = document.currentScript?.dataset.emotion === '1';
  const enableEmotion = document.currentScript?.dataset.emotionToggle === '1';
  const FIELDS = {
    name: ['名字', 'Name', 24],
    identity: ['身份', 'Identity', 80],
    traits: ['性格', 'Personality', 240],
    preferences: ['喜好和表达习惯', 'Preferences', 300],
    speech: ['说话方式', 'Speaking style', 240],
    extra: ['补充（可空）', 'Extra notes (optional)', 300]
  };
  const EMO = {
    happy: ['开心', 'happy'], curious: ['好奇', 'curious'], confused: ['疑惑', 'confused'],
    proud: ['得意', 'proud'], sad: ['委屈', 'sad'], caring: ['关心', 'caring'],
    annoyed: ['小脾气', 'annoyed'], neutral: ['平静', 'neutral']
  };
  function t(zh, en) { return document.documentElement.lang === 'en' ? en : zh; }
  function init() {
    const live = document.getElementById('ai-conversation');
    if (!live) return false;
    if (document.getElementById('ai-persona-editor')) return true;
    const style = document.createElement('style');
    style.textContent = `
      #ai-persona-editor{margin-top:10px;border-top:1px dashed var(--line);padding-top:8px}
      #ai-persona-editor summary{cursor:pointer;padding:4px 0;color:var(--text)}
      #ai-persona-editor .pe-grid{display:grid;gap:8px;margin-top:8px}
      #ai-persona-editor label{display:grid;gap:3px;margin:0;font-size:12px;color:var(--muted)}
      #ai-persona-editor input,#ai-persona-editor textarea{width:100%;box-sizing:border-box;color:var(--text);background:var(--raised);border:1px solid var(--line);border-radius:8px;padding:7px 8px;font:inherit;font-size:13px}
      #ai-persona-editor textarea{resize:vertical;min-height:52px}
      #ai-persona-editor .pe-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
      #ai-persona-editor .pe-actions button{flex:1 1 120px}
      #ai-persona-editor .pe-status{margin:7px 0 0;min-height:1.2em;font-size:12px;color:var(--muted)}
      #ai-persona-editor .pe-source{font-size:12px;color:var(--accent-ink);margin-top:4px}
      #ai-emotion-state{margin-top:10px;padding:9px 10px;border:1px solid var(--line);border-radius:10px;background:var(--raised);font-size:12px;line-height:1.55}
      #ai-emotion-state[hidden]{display:none}
      #ai-emotion-state b{font-size:14px}
    `;
    document.head.append(style);
    const details = document.createElement('details');
    details.id = 'ai-persona-editor';
    const summary = document.createElement('summary');
    summary.textContent = t('小鸭人格与偏好（出厂默认 / 可自定义）', 'Duck persona (factory default / customizable)');
    const source = document.createElement('div');
    source.className = 'pe-source';
    const grid = document.createElement('div');
    grid.className = 'pe-grid';
    const inputs = {};
    for (const [key, [zh, en, limit]] of Object.entries(FIELDS)) {
      const label = document.createElement('label');
      const span = document.createElement('span');
      span.textContent = t(zh, en);
      let input;
      if (key === 'traits' || key === 'preferences' || key === 'extra') {
        input = document.createElement('textarea');
      } else {
        input = document.createElement('input');
        input.type = 'text';
      }
      input.id = 'ai-persona-' + key;
      input.maxLength = limit;
      input.spellcheck = false;
      label.append(span, input);
      grid.append(label);
      inputs[key] = input;
    }
    const actions = document.createElement('div');
    actions.className = 'pe-actions';
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'btn solid';
    save.textContent = t('保存并应用（下次通话生效）', 'Save and apply (next call)');
    const reset = document.createElement('button');
    reset.type = 'button';
    reset.className = 'btn';
    reset.textContent = t('恢复出厂默认', 'Restore factory default');
    actions.append(save, reset);
    const status = document.createElement('p');
    status.className = 'pe-status';
    status.setAttribute('role', 'status');
    details.append(summary, source, grid, actions, status);
    const stateBox = document.createElement('div');
    stateBox.id = 'ai-emotion-state';
    stateBox.hidden = true;
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'btn';
    toggle.hidden = true;
    const emotionNotice = document.createElement('p');
    emotionNotice.className = 'note';
    emotionNotice.setAttribute('role', 'status');
    if (enableEmotion) live.append(toggle, emotionNotice);
    if (showEmotion) live.append(stateBox);
    live.append(details);
    let emotionEnabled = false;
    let changingEmotion = false;
    function emotionToggle(data) {
      if (!enableEmotion || typeof data.enabled !== 'boolean') return;
      emotionEnabled = data.enabled;
      toggle.hidden = false;
      toggle.textContent = emotionEnabled ?
        t('关闭情感增强', 'Turn off emotion extension') :
        t('开启情感增强', 'Turn on emotion extension');
      toggle.setAttribute('aria-pressed', String(emotionEnabled));
    }
    toggle.onclick = async () => {
      if (changingEmotion) return;
      changingEmotion = true;
      toggle.disabled = true;
      try {
        const res = await fetch('/api/emotion', {method: 'POST', cache: 'no-store',
          headers: {'Content-Type': 'application/json', 'X-EasyDuck-AI': '1'},
          body: JSON.stringify({enabled: !emotionEnabled})});
        if (res.status === 409) {
          emotionNotice.textContent = t('请先结束当前对话再修改。', 'End this call before changing the setting.');
          return;
        }
        if (!res.ok) throw new Error();
        emotionToggle(await res.json());
        emotionNotice.textContent = t('设置已保存，下次通话生效。', 'Saved for the next call.');
        refreshState();
      } catch {
        emotionNotice.textContent = t('无法保存，请检查登录状态。', 'Could not save. Check your sign-in.');
      } finally {
        changingEmotion = false;
        toggle.disabled = false;
      }
    };

    let busy = false;
    function setBusy(value) {
      busy = value;
      save.disabled = reset.disabled = value;
      for (const input of Object.values(inputs)) input.disabled = value;
    }
    function showSource(data) {
      source.textContent = data.source === 'user' ?
        t('当前：用户自定义（可随时恢复出厂默认）', 'Current: user customization (restore factory any time)') :
        t('当前：出厂默认', 'Current: factory default');
    }
    function fill(data) {
      for (const [key, input] of Object.entries(inputs)) input.value = (data.profile || {})[key] || '';
      showSource(data);
    }
    async function request(url, opts) {
      const res = await fetch(url, Object.assign({cache: 'no-store', redirect: 'error'}, opts || {}));
      let body = {};
      try { body = await res.json(); } catch (_) {}
      if (res.status === 401) throw new Error(t('请先登录', 'Sign in first'));
      if (!res.ok) throw new Error(body.error === 'invalid' ? t('内容不符合要求（字段为空或太长）', 'Invalid content (empty or too long)') : t('保存失败，请重试', 'Save failed; try again'));
      return body;
    }
    async function load() {
      setBusy(true);
      try {
        status.textContent = t('正在读取…', 'Loading…');
        fill(await request('/api/persona'));
        status.textContent = '';
      } catch (err) {
        status.textContent = err.message;
      } finally { setBusy(false); }
    }
    save.onclick = async () => {
      if (busy) return;
      setBusy(true);
      const payload = {};
      for (const [key, input] of Object.entries(inputs)) payload[key] = input.value;
      try {
        fill(await request('/api/persona', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-EasyDuck-AI': '1'}, body: JSON.stringify(payload)}));
        status.textContent = t('已保存。下次开启对话时使用新的人格与偏好。', 'Saved. The next call uses the new persona.');
      } catch (err) {
        status.textContent = err.message;
      } finally { setBusy(false); }
    };
    reset.onclick = async () => {
      if (busy) return;
      setBusy(true);
      try {
        fill(await request('/api/persona/reset', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-EasyDuck-AI': '1'}, body: '{}'}));
        status.textContent = t('已恢复出厂默认。', 'Factory default restored.');
      } catch (err) {
        status.textContent = err.message;
      } finally { setBusy(false); }
    };
    details.addEventListener('toggle', () => { if (details.open && !busy) load(); });
    async function refreshState() {
      try {
        const res = await fetch('/api/emotion', {cache: 'no-store', redirect: 'error'});
        if (!res.ok) { stateBox.hidden = true; toggle.hidden = true; return; }
        const data = await res.json();
        if (!changingEmotion) emotionToggle(data);
        if (!data || !data.state) { stateBox.hidden = true; return; }
        const s = data.state;
        const recent = (s.causes || []).slice(-1)[0];
        const emos = Object.entries(s.emotions || {}).sort((a, b) => b[1] - a[1]).slice(0, 4)
          .map(([k, v]) => t((EMO[k] || [k])[0], k) + ' ' + Math.round(v * 100)).join(' · ');
        stateBox.replaceChildren();
        const title = document.createElement('div');
        title.textContent = t('小鸭此刻心情：', 'Duck mood: ') + Math.round(s.mood) + ' / 100 · ' +
          t('主导：', 'dominant: ') + t((EMO[s.dominant_emotion] || [s.dominant_emotion])[0],
            s.dominant_emotion || 'neutral');
        stateBox.append(title);
        if (emos) {
          const line = document.createElement('div');
          line.textContent = emos;
          stateBox.append(line);
        }
        if (recent) {
          const line = document.createElement('div');
          line.style.color = 'var(--muted)';
          line.textContent = t('刚才：', 'Just now: ') + recent.cause;
          stateBox.append(line);
        }
        stateBox.hidden = false;
      } catch (_) { stateBox.hidden = true; }
    }
    if (showEmotion) {
      refreshState();
      const timer = setInterval(() => {
        if (!document.hidden && !live.hidden) refreshState();
      }, 1500);
      window.addEventListener('pagehide', () => clearInterval(timer), {once:true});
    }
    return true;
  }
  if (!init()) {
    const observer = new MutationObserver(() => { if (init()) observer.disconnect(); });
    observer.observe(document.body, {childList:true, subtree:true});
  }
})();
