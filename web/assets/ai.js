// EasyDuck conversation common UI, adapted for the M2 control page.
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const setupUrl = () => {
    const target = new URL('/login?target=control&source=setup', location.origin);
    target.port = '';
    return target;
  };
  const aiPort = document.querySelector('meta[name="ai-https-port"]')?.content;
  if (location.protocol !== 'https:') {
    if (aiPort && aiPort !== '0') {
      const link = document.createElement('a');
      const url = new URL(location.href);
      url.protocol = 'https:';
      url.port = aiPort;
      link.href = url.href;
      link.className = 'btn';
      link.textContent = document.documentElement.lang === 'en' ? 'AI conversation (HTTPS)' : 'AI 对话（安全连接）';
      byId('use-pad').after(link);
    }
    return;
  }
  if (!aiPort || aiPort === '0') return;
  function conversation(control) {
    const live = document.createElement('section');
    live.className = 'card';
    live.id = 'ai-conversation';
    const liveLink = document.createElement(control ? 'button' : 'a');
    if (control) {
      liveLink.type = 'button';
      liveLink.id = 'open-ai-conversation';
      liveLink.setAttribute('aria-controls', live.id);
      liveLink.setAttribute('aria-expanded', 'false');
      const pad = byId('use-pad');
      pad.after(liveLink);
      document.querySelector('.controller').after(live);
      live.hidden = true;
      liveLink.onclick = () => {
        live.hidden = !live.hidden;
        liveLink.setAttribute('aria-expanded', String(!live.hidden));
        if (!live.hidden) liveRequest();
      };
      const css = document.createElement('style');
      css.textContent = `
        #open-ai-conversation[aria-expanded=true]{border-color:var(--accent-ink);color:var(--accent-ink)}
        #ai-conversation[hidden],#ai-conversation [hidden]{display:none!important}
        #ai-conversation{padding:14px 18px;border:1px solid var(--line);border-radius:13px;background:var(--panel);font-size:13px;margin-top:10px}
        #ai-conversation h2{display:inline;font-size:15px;margin-right:10px}
        #ai-conversation .tag{color:var(--accent-ink)}
        #ai-conversation .bad,#ai-conversation .danger{color:var(--danger)}
        #ai-conversation .note{margin:7px 0 10px;color:var(--muted);line-height:1.5}
        #ai-conversation input[type=password]{width:min(100%,360px);padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--raised);color:var(--text)}
        #ai-conversation label{margin-right:8px}
        #ai-conversation .meters{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:10px}
        #ai-conversation .meters label{margin:0}
        #ai-conversation progress,#ai-conversation input[type=range]{accent-color:var(--accent-ink)!important;margin:0}
        #ai-conversation progress{margin-top:8px}
        #ai-conversation button{padding:8px 12px}
        #ai-conversation .danger{width:100%}
        #ai-conversation .solid{background:var(--accent);color:var(--ink)}
        @media (orientation: landscape) {
          .app-layout #ai-conversation {
            grid-area: 2 / 2;
            align-self: center;
            min-width: 0;
            max-height: 100%;
            margin: 0;
            padding: 8px 12px;
            overflow: auto;
            touch-action: pan-y;
            z-index: 3;
          }
        }
      `;
      document.head.append(css);
    }
    const settingsCss = document.createElement('style');
    settingsCss.textContent = `
      #ai-conversation .ai-settings{margin-top:10px}
      #ai-conversation .ai-settings summary{cursor:pointer;padding:9px 0}
      #ai-conversation .ai-setting-grid{display:grid;gap:8px}
      #ai-conversation .ai-setting-grid label{display:grid;gap:3px;margin:0}
      #ai-conversation .ai-setting-grid select{width:100%;min-height:36px;color:var(--text);background:var(--raised);border:1px solid var(--line);border-radius:8px}
      #ai-conversation .ai-settings-status:empty{display:none}
    `;
    document.head.append(settingsCss);
    live.style.scrollMarginTop = '88px';
    live.innerHTML = '<h2></h2><b class="tag off" role="status"></b><p class="note"></p>' +
      '<div><label class="fld" for="ai-conversation-key"></label>' +
      '<input id="ai-conversation-key" type="password" maxlength="512" autocomplete="off" spellcheck="false">' +
      '<label style="display:inline-flex;align-items:center;gap:6px;margin:6px"><input type="checkbox" id="ai-remember" style="width:16px;height:16px"><span></span></label></div>' +
      '<div id="ai-saved" hidden><span></span> <button type="button" class="btn" style="padding:5px 10px"></button></div>' +
      '<div class="meters">' +
      '<div id="ai-conversation-volume-box" hidden><label for="ai-conversation-volume" class="fld" style="display:flex;justify-content:space-between">' +
      '<span></span><output for="ai-conversation-volume"></output></label>' +
      '<input id="ai-conversation-volume" type="range" min="0" max="15" step="1" style="width:100%;height:32px;accent-color:var(--pulse)"></div>' +
      '<div><label for="ai-mouth" class="fld" style="display:flex;justify-content:space-between"><span></span><span></span></label>' +
      '<progress id="ai-mouth" value="0" max="100" style="width:100%;height:16px;accent-color:var(--pulse)"></progress></div>' +
      '</div>' +
      '<div class="ai-actions" style="display:flex;flex-wrap:wrap;gap:10px;margin-top:8px">' +
      '<button type="button" style="flex:1 1 135px" class="btn solid"></button>' +
      '<button type="button" style="flex:1 1 135px" class="btn"></button>' +
      '<button type="button" class="btn"></button><button type="button" class="btn wide danger"></button></div>' +
      '<details class="ai-settings"><summary></summary>' +
      '<div class="ai-setting-grid">' +
      '<label><span></span><select id="ai-style"></select></label>' +
      '<label><span></span><select id="ai-turn"></select></label></div>' +
      '<p class="note ai-settings-status" role="status"></p></details>';
    const liveKey = byId('ai-conversation-key');
    const remember = byId('ai-remember');
    const saved = byId('ai-saved');
    const forget = saved.querySelector('button');
    const [voice, video, interrupt, hangup] = live.querySelectorAll('.ai-actions button');
    const volume = byId('ai-conversation-volume');
    const mouth = byId('ai-mouth');
    const [mouthLabel, mouthValue] = mouth.labels[0].querySelectorAll('span');
    const speakingMode = state => state === 'audio' || state === 'video';
    function showMouth() {
      mouth.value = speakingMode(liveState.state) ? liveState.mouth_percent || 0 : 0;
      mouthValue.textContent = mouth.value + '%';
    }
    let dragging = false;
    const showVolume = () => {
      live.querySelector('output').textContent = Math.round(Number(volume.value) * 100 / 15) + '%';
    };
    volume.oninput = () => { dragging = true; showVolume(); };
    volume.onchange = () => { dragging = false; liveRequest(Number(volume.value)); };
    volume.onblur = () => { dragging = false; };
    let pending = false, liveState = {}, timer, revision = 0;
    const inCall = state => ['connecting','reconnecting','audio','video','stopping'].includes(state);
    const settingsPanel = live.querySelector('.ai-settings');
    const settingsStatus = live.querySelector('.ai-settings-status');
    const settingFields = {
      style: byId('ai-style'),
      turn: byId('ai-turn')
    };
    const settingOptions = {
      style: [
        ['playful', '俏皮短句', 'Playful and short'],
        ['natural', '自然聊天', 'Natural conversation'],
        ['direct', '简洁直接', 'Brief and direct']
      ],
      turn: [
        ['eager', '积极接话', 'Eager to reply'],
        ['normal', '自然接话', 'Natural replies'],
        ['cautious', '少插话', 'Fewer interjections']
      ]
    };
    let settingsLanguage, settingsRequestError = '';
    for (const [key, field] of Object.entries(settingFields)) {
      field.onchange = () => liveRequest({settings:{[key]:field.value}});
    }
    function renderSettings(en, t, state) {
      settingsPanel.querySelector('summary').textContent = t('对话设置', 'Call settings');
      const desired = liveState.settings;
      if (settingsLanguage !== en) {
        settingsLanguage = en;
        for (const [key, field] of Object.entries(settingFields)) {
          field.replaceChildren(...settingOptions[key].map(([id, zh, eng]) => new Option(t(zh, eng), id)));
          field.previousElementSibling.textContent = key === 'style' ? t('说话风格', 'Speaking style') : t('接话方式', 'Turn-taking');
        }
      }
      for (const [key, field] of Object.entries(settingFields)) {
        if (desired) field.value = desired[key];
        field.disabled = pending || !desired;
      }
      const applied = liveState.settings_applied;
      const confirmed = desired && applied && Object.keys(desired).every(key => applied[key] === desired[key]);
      let status = '';
      if (settingsRequestError) status = t('保存失败，请重试。', 'Could not save the settings. Try again.');
      else if (liveState.settings_error || liveState.error === 'settings') {
        status = t('服务未确认新设置，下次对话会重新尝试。', 'Settings were not confirmed. The next call will retry.');
      } else if (speakingMode(state)) {
        status = confirmed ?
          t('说话风格和接话方式已生效。', 'Speaking style and turn-taking are active.') :
          t('正在等待设置确认…', 'Waiting for settings confirmation…');
      } else if (desired) status = t('对话设置已保存。', 'Call settings saved.');
      settingsStatus.textContent = status;
    }
    const login = document.createElement('a');
    login.className = 'btn';
    login.href = setupUrl().href;
    live.querySelector('.ai-actions').after(login);
    const diagnostics = document.createElement('details');
    diagnostics.className = 'ai-settings';
    const diagnosticsLabel = document.createElement('summary');
    const diagnosticsText = document.createElement('p');
    diagnosticsText.className = 'note';
    diagnosticsText.setAttribute('role', 'status');
    diagnostics.append(diagnosticsLabel, diagnosticsText);
    live.append(diagnostics);
    async function refreshDiagnostics() {
      const en = document.documentElement.lang === 'en';
      const tr = (zh, english) => en ? english : zh;
      try {
        const result = await fetch('/api/ai/diagnostics', {cache:'no-store', redirect:'error'});
        if (!result.ok) throw new Error('unavailable');
        const data = await result.json();
        const turn = data.turns?.at(-1);
        const motion = data.motion_available ? tr('动作可用', 'Motion ready') : tr('动作等待接管或安全条件', 'Motion waiting for control or safety checks');
        const timing = Number.isFinite(turn?.total_ms)
          ? tr('最近回复延时 ', 'Last reply latency ') + turn.total_ms + ' ms'
          : tr('还没有可用的回复计时', 'No reply timing yet');
        const diagnostics = [motion, timing];
        if (Number.isFinite(data.stand_pose_ms)) {
          diagnostics.push(tr('站姿动作 ', 'Standing pose ') + data.stand_pose_ms.toFixed(1) + ' ms');
        }
        const reasons = {
          feedback: tr('舵机回读异常', 'Servo feedback unavailable'),
          imu: tr('姿态反馈异常', 'IMU feedback unavailable'),
          command: tr('网页指令超时', 'Command timed out'),
          deadline: tr('控制周期超时', 'Control deadline missed'),
          arm: tr('未确认上力', 'Torque enable unconfirmed'),
          output: tr('舵机输出失败', 'Motor output failed'),
          inference: tr('控制推理失败', 'Control inference failed'),
          low_battery: tr('低电关节松力', 'Torque released for low battery'),
          manual: tr('手动断力', 'Manual release'),
          park: tr('断开后坐下断力', 'Parked after disconnect'),
          link_lost: tr('控制连接断开', 'Control connection lost')
        };
        const reason = reasons[data.torque_off?.code];
        if (reason) diagnostics.push(reason);
        diagnosticsText.textContent = diagnostics.join(' · ');
      } catch {
        diagnosticsText.textContent = tr('无法读取诊断，请检查登录状态。', 'Diagnostics unavailable. Check sign-in.');
      }
    }
    diagnostics.addEventListener('toggle', () => { if (diagnostics.open) refreshDiagnostics(); });
    function renderLive() {
      const en = document.documentElement.lang === 'en';
      const t = (zh, eng) => en ? eng : zh;
      const {state, available, warning, error} = liveState;
      mouthLabel.textContent = t('嘴型预览（播音目标）', 'Mouth preview (playback target)');
      showMouth();
      byId('ai-conversation-volume-box').hidden = !Number.isInteger(liveState.volume);
      byId('ai-conversation-volume-box').querySelector('span').textContent = t('对话音量', 'Conversation volume');
      volume.disabled = pending;
      if (!dragging && Number.isInteger(liveState.volume)) {
        volume.value = liveState.volume;
        showVolume();
      }
      const active = inCall(state) || state === 'unknown';
      liveLink.textContent = control ? t('AI 音视频对话', 'AI voice and video') :
        t('AI 音视频对话 ↓', 'AI voice and video ↓');
      live.querySelector('h2').textContent = t('AI 音视频对话', 'AI VOICE AND VIDEO');
      liveKey.labels[0].textContent = t('API 密钥', 'API key');
      remember.nextElementSibling.textContent = t('在鸭子上记住密钥', 'Save key on this duck');
      saved.querySelector('span').textContent = t('已保存密钥', 'Key saved');
      forget.textContent = t('清除密钥', 'Forget key');
      forget.disabled = pending;
      const message = {
        off: t('未开启', 'Off'), connecting: t('正在连接…', 'Connecting…'),
        reconnecting: t('网络中断，正在重连…', 'Reconnecting…'),
        stopping: t('正在结束…', 'Ending…'),
        settings: t('对话设置未获确认', 'Call settings were not confirmed'),
        audio: t('语音对话中', 'Voice call'), video: t('视频对话中', 'Video call'),
        camera: t('摄像头不可用，已保留语音', 'Camera unavailable · voice only'),
        codec: t('未协商到 H.264，已保留语音', 'H.264 unavailable · voice only'),
        install: t('缺少音频程序或证书包', 'Audio helper or CA bundle missing'),
        invalid: t('请输入有效的 API 密钥', 'Enter a valid API key'),
        key: t('密钥或权限无效', 'Check the key and permissions'),
        storage: t('无法读写密钥，请检查板端存储', 'Cannot read or save key'),
        tls: t('证书校验失败，请检查系统时间', 'Check the clock and certificate bundle'),
        busy: t('已有对话或对讲正在使用声卡', 'Audio device in use'),
        volume: t('音量调整失败', 'Volume change failed'),
        capacity: t('暂时没有可用的会话名额', 'Session limit reached'),
        network: t('请检查鸭子的互联网连接', 'Check the duck’s Internet connection'),
        media: t('音视频格式协商失败', 'Media setup failed'),
        ended: t('云端已结束对话', 'Session ended'),
        backlog: t('播放队列已满，已停止', 'Playback queue full · stopped'),
        protocol: t('实时协议异常', 'Unexpected server response'),
        handshake: t('云端连接未就绪', 'Could not open session'),
        service: t('云端未接受请求', 'Request declined'),
        login: t('登录已过期，请重新登录', 'Sign in again to continue'),
        offline: t('无法确认状态，请刷新后检查', 'Status unknown · refresh to check')
      };
      const code = error || (available === false ? 'install' : warning || state);
      const badge = live.querySelector('b');
      badge.style.whiteSpace = 'normal';
      badge.className = 'tag ' + (error || !available ? 'bad' : warning ? 'warn' : active ? 'ok' : 'off');
      badge.textContent = error === 'audio' ? t('声卡不可用', 'Audio unavailable') :
        (message[code] || t('正在检查…', 'Checking…'));
      live.querySelector('p').textContent = t(
        '云端对话需要开发板联网。声音和已开启的视频会发送至云端，可能产生费用。对话不会自动上力。收起面板或离开页面不会挂断。',
        'The board needs internet access. Audio and enabled video go to the cloud. Charges may apply. Calls never enable torque. Hiding this panel or leaving does not end the call.');
      liveKey.parentElement.hidden = active || !!liveState.key_saved;
      saved.hidden = active || !liveState.key_saved;
      voice.textContent = t('开启语音', 'Start voice');
      video.textContent = t('开启视频对话', 'Start video');
      hangup.textContent = t('结束对话', 'End call');
      interrupt.textContent = t('打断当前回复', 'Interrupt reply');
      interrupt.hidden = !speakingMode(state);
      interrupt.disabled = pending;
      login.hidden = error !== 'login';
      login.textContent = t('登录连接设置', 'Sign in to connection settings');
      diagnostics.hidden = error === 'login';
      diagnosticsLabel.textContent = t('对话诊断', 'Conversation diagnostics');
      voice.style.display = video.style.display = active ? 'none' : '';
      hangup.style.display = active ? '' : 'none';
      voice.disabled = pending || !(liveState.audio_available ?? available) || active;
      video.disabled = pending || !(liveState.video_available ?? available) || active;
      video.title = !video.disabled || active ? '' : t('摄像头未就绪', 'Camera unavailable');
      hangup.disabled = pending || state === 'stopping';
      renderSettings(en, t, state);
    }
    async function liveRequest(mode) {
      if (pending || (mode === undefined && document.hidden)) return;
      const adjusting = Number.isInteger(mode);
      const saving = !!mode?.settings;
      const needsKey = speakingMode(mode);
      if (needsKey && !liveState.key_saved && !liveKey.value.trim()) { liveKey.focus(); return; }
      clearTimeout(timer);
      const seq = ++revision;
      const opts = {cache:'no-store', redirect:'error'};
      if (mode || adjusting) {
        const data = saving ? {...mode} : adjusting ? {volume:mode} : {mode};
        if (adjusting) liveState.volume = mode;
        if (needsKey && !liveState.key_saved) {
          data.key = liveKey.value.trim();
          if (remember.checked) data.remember = true;
          liveKey.value = '';
        }
        pending = true;
        renderLive();
        Object.assign(opts, {method:'POST',headers:{'Content-Type':'application/json','X-EasyDuck-AI':'1','X-Control-Id':controlId},body:JSON.stringify(data)});
      }
      const abort = new AbortController();
      const timeout = setTimeout(() => abort.abort(), 5000);
      let previewOnly = false;
      try {
        const res = await fetch('/api/live', {...opts, signal:abort.signal});
        const data = await res.json();
        if (seq !== revision) return;
        if (res.ok) {
          previewOnly = mode === undefined && speakingMode(data.state) &&
            ['state','available','error','warning','volume','key_saved','settings_error'].every(k => liveState[k] === data[k]) &&
            ['settings','settings_applied'].every(k => JSON.stringify(liveState[k]) === JSON.stringify(data[k]));
          if (saving) settingsRequestError = '';
          liveState = data;
        }
        else if (res.status === 401) liveState = {state:'error', error:'login', available:false};
        else if (res.status === 409 && saving) settingsRequestError = data.error || 'invalid';
        else if (res.status === 409) liveState = {...liveState, error:data.error};
        else throw new Error();
      } catch {
        if (seq === revision) {
          if (saving) settingsRequestError = 'offline';
          liveState = {...liveState, state:'unknown', error:'offline'};
        }
      } finally {
        clearTimeout(timeout);
        if (seq === revision) {
          pending = false;
          if (previewOnly) showMouth();
          else renderLive();
          if (!document.hidden && (inCall(liveState.state) || liveState.state === 'unknown' ||
              (liveState.error && liveState.error !== 'login' && liveState.state !== 'error'))) {
            timer = setTimeout(() => liveRequest(), speakingMode(liveState.state) && !live.hidden ? 250 : 1500);
          }
        }
      }
    }
    voice.onclick = () => liveRequest('audio');
    video.onclick = () => liveRequest('video');
    hangup.onclick = () => liveRequest('off');
    interrupt.onclick = () => liveRequest('interrupt');
    forget.onclick = () => liveRequest('forget');
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearTimeout(timer);
      else liveRequest();
    });
    renderLive();
    liveRequest();
  }

  conversation(true);
})();
