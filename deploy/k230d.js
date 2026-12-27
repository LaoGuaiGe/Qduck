// Included by the K230D monitor over USB and authenticated HTTPS.
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  function restrict(ids) {
    for (const id of ids) {
      const node = byId(id);
      if (!node) continue;
      node.inert = true;
      node.disabled = true;
      node.style.opacity = '.42';
      node.title = 'K230D · 暂不支持此项';
    }
  }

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
      pad.style.display = 'none';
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
    } else {
      liveLink.href = '#ai-conversation';
      liveLink.className = 'btn wide';
      byId('open-calibration').after(liveLink);
      byId('bluetooth-card').before(live);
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
      '<button type="button" class="btn wide danger"></button></div>' +
      '<details class="ai-settings"><summary></summary>' +
      '<div class="ai-setting-grid">' +
      '<label><span></span><select id="ai-style"></select></label>' +
      '<label><span></span><select id="ai-turn"></select></label></div>' +
      '<p class="note ai-settings-status" role="status"></p></details>';
    const liveKey = byId('ai-conversation-key');
    const remember = byId('ai-remember');
    const saved = byId('ai-saved');
    const forget = saved.querySelector('button');
    const [voice, video, hangup] = live.querySelectorAll('.ai-actions button');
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
      voice.style.display = video.style.display = active ? 'none' : '';
      hangup.style.display = active ? '' : 'none';
      voice.disabled = video.disabled = pending || !available || active;
      hangup.disabled = pending || state === 'stopping';
      renderSettings(en, t, state);
    }
    let sessionActive = true;
    async function liveRequest(mode) {
      if (!sessionActive) return;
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
        Object.assign(opts, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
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
            timer = setTimeout(() => liveRequest(), speakingMode(liveState.state) && !live.hidden ? 80 : 1500);
          }
        }
      }
    }
    voice.onclick = () => liveRequest('audio');
    video.onclick = () => liveRequest('video');
    hangup.onclick = () => liveRequest('off');
    forget.onclick = () => liveRequest('forget');
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearTimeout(timer);
      else liveRequest();
    });
    renderLive();
    liveRequest();
    return data => {
      if (!control && document.querySelector('meta[name="k230d-usb-onboarding"]')) {
        sessionActive = data.usb_authenticated === true;
        live.hidden = liveLink.hidden = !sessionActive;
        if (!sessionActive) {
          liveKey.value = '';
          clearTimeout(timer);
          return;
        }
      }
      // Idle calls share the existing board status refresh. The faster poll
      // owns state transitions during a call, including a manual hangup.
      if (data.live && !pending && !inCall(liveState.state) &&
          data.live.state !== liveState.state) liveRequest();
      else if (data.live && !pending && liveState.state === 'off') liveState = data.live;
      renderLive();
    };
  }

  if (byId('wifi-card')) {
    const onboarding = !!document.querySelector('meta[name="k230d-usb-onboarding"]');
    const usb = onboarding || location.protocol !== 'https:';
    const wifiCard = byId('wifi-card');
    const access = byId('access-list');
    const account = document.createElement('section');
    account.className = 'card';
    const accountTitle = document.createElement('h2');
    const hint = document.createElement('p');
    hint.className = 'note';
    const form = document.createElement('form');
    form.action = '/api/account';
    form.method = 'post';
    const fields = ['current','password','repeat'].map(name => {
      const label = document.createElement('label');
      label.className = 'fld';
      const input = document.createElement('input');
      input.name = name;
      input.type = 'password';
      input.id = 'root-'+name;
      input.autocomplete = name==='current' ? 'current-password' : 'new-password';
      input.required = true;
      label.htmlFor = input.id;
      form.append(label,input);
      return {label,input};
    });
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.className = 'btn solid wide';
    form.append(submit);
    account.append(accountTitle,hint,form);
    account.hidden = true;
    const cert = document.createElement('details');
    const summary = document.createElement('summary');
    const fingerprint = document.createElement('div');
    cert.className = 'note';
    fingerprint.style.overflowWrap = 'anywhere';
    cert.append(summary,fingerprint);
    if (usb) {
      const logout = document.querySelector('form[action="/api/logout"]');
      if (onboarding && logout) logout.hidden = true;
      else logout?.remove();
      wifiCard.before(account);
      access.after(cert);
    } else {
      for (const node of wifiCard.querySelectorAll('.section-head,#wifi-networks,#wifi-form')) {
        node.style.display = 'none';
      }
    }
    const labels = [
      ['主控温度','SoC temperature','board-temp'],
      ['舵机串口','Servo bus','board-bus'], ['惯性传感器','IMU','board-imu'],
      ['本机标定','Calibration','board-profile']
    ];
    let updateLive = onboarding ? null : conversation(false);
    const overview = document.createElement('section');
    overview.className = 'card';
    byId('bluetooth-card').before(overview);
    const title = document.createElement('h2');
    const rows = document.createElement('div');
    rows.className = 'rows';
    overview.append(title,rows);
    for (const [, ,id] of labels) {
      const row = document.createElement('div');
      row.className = 'row';
      const key = document.createElement('span');
      key.className = 'k';
      const value = document.createElement('span');
      value.id = id;
      value.className = 'v';
      row.append(key,value);
      rows.append(row);
    }
    const config = document.createElement('a');
    config.href = '/api/board.toml';
    config.download = 'k230d.toml';
    config.className = 'btn wide';
    if (!onboarding) overview.append(config);
    const extra = byId('bluetooth-card');
    extra.replaceChildren();
    const features = document.createElement('h2');
    const description = document.createElement('p');
    description.className = 'note';
    extra.append(features,description);
    document.querySelector('.guide')?.remove();
    window.k230dSetup = data => {
      const signedIn = data.usb_authenticated === true;
      if (onboarding) {
        const logout = document.querySelector('form[action="/api/logout"]');
        if (logout) logout.hidden = !signedIn;
        if (signedIn && !updateLive) updateLive = conversation(false);
        if (updateLive) updateLive(data);
      } else updateLive(data);
      const en = setupLocale.language === 'en';
      const tr = (zh,eng) => en ? eng : zh;
      const {wifi,password_set:ready} = data;
      byId('hostname').querySelector('small').textContent = usb ? tr('USB 数据线已连接','USB data connection') : 'Wi-Fi · root';
      byId('page-state').lastChild.textContent = usb ? tr('USB 本机连接','Local USB') : 'HTTPS · Wi-Fi';
      access.parentElement.querySelector('h2').textContent = tr('网页与 SSH','WEB & SSH');
      if (usb) {
        account.hidden = false;
        accountTitle.textContent = tr('手机网页与 SSH · root','MOBILE & SSH · root');
        if (form.dataset.ready !== String(ready)) {
          form.reset();
          form.dataset.ready = String(ready);
          if (ready) wifiCard.after(account);
        }
        hint.textContent = ready
          ? tr('已启用同一套 root 密码。修改后手机需要重新登录。','Both services use root. Changing the password signs out all web sessions.')
          : tr('请设置 root 密码，最多 96 字节。建议使用独立的强密码。USB 配网免登录，控制、标定和语音需要登录。','Set a root password of up to 96 bytes. A unique, strong password is recommended. USB setup is open. Sign in for controls, calibration and voice.');
        fields[0].input.disabled = fields[0].input.hidden = fields[0].label.hidden = !ready;
        fields[0].label.textContent = tr('原密码','Current password');
        fields[1].label.textContent = tr('新密码','New password');
        fields[2].label.textContent = tr('再输入一次','Repeat password');
        submit.textContent = ready ? tr('修改 root 密码','Change password') : tr('设置 root 密码并启用远程访问','Set password and enable remote access');
        summary.textContent = tr('核对手机 HTTPS 证书指纹','Verify HTTPS certificate')+' · SHA-256';
        fingerprint.textContent = data.fingerprint;
      }
      access.replaceChildren();
      if (!ready) {
        access.append(textNode('p',tr('请先通过 USB 设置 root 密码。','Set a root password over USB first.'),'note'));
      } else {
        if (wifi.connected && wifi.ip) {
          if (wifi.hostname === 'easyduck.local') {
            const control = textNode('a','https://easyduck.local:9527/','access-link');
            control.href = control.textContent;
            access.append(control);
          }
          const link = textNode('a','https://'+wifi.ip+'/','access-link');
          link.href = link.textContent;
          access.append(link,textNode('div','ssh root@'+wifi.ip,'access-address'));
          if (wifi.ip.startsWith('169.254.')) {
            access.append(textNode('p',tr('热点未分配 IP，已自动使用本地地址。手机也需要在同一网段。','No DHCP lease. Using a local address. Your phone needs an address on the same subnet.'),'note'));
          }
        }
        if (usb && !onboarding) access.append(textNode('div','ssh -p 2222 root@127.0.0.1','access-address'));
      }
      document.querySelector('.access-note').textContent = usb
        ? tr('手机连接同一 Wi-Fi 后用 HTTPS 打开。首次访问请核对上方证书指纹。','Use HTTPS on the same Wi-Fi and verify the fingerprint above.')
        : tr('切换 Wi-Fi 和修改密码请通过 USB 操作。','Use USB to switch networks or change the password.');
      for (const [id,target,zh,eng] of [['current-control','control','打开控制页 ↗','Controls ↗'],
           ['open-calibration','calibration','打开标定页 ↗','Calibration ↗'],
           ['open-servo-id','servo_setup','分配舵机 ID ↗','Assign servo IDs ↗']]) {
        const a = byId(id);
        const port = target === 'control' ? 9527 : 8766;
        const path = !onboarding || (signedIn && target === 'servo_setup') ? '/navigate?target='+target :
          signedIn ? 'https://'+location.hostname+':'+port+'/' : '/login?target='+target;
        a.href = setupLocale.url(path);
        a.textContent = onboarding
          ? (signedIn ? 'USB · ' : tr('USB 登录 · ','USB sign-in · ')) + tr(zh,eng)
          : tr(zh,eng);
        a.hidden = false;
      }
      if (onboarding) {
        document.querySelector('.access-note').textContent = tr(
          'USB 可直接控制和标定。云端语音需要开发板联网。',
          'USB supports control and calibration. Cloud voice requires internet on the board.');
        if (ready && !signedIn) {
          const login = textNode('a',tr('登录后使用 AI 音视频对话','Sign in for AI voice and video'),'access-link');
          login.href = setupLocale.url('/login?target=setup');
          access.append(login);
        }
      }
      title.textContent = tr('主板与扩展板','BOARD SETTINGS');
      for (const [zh,eng,id] of labels) byId(id).previousSibling.textContent = tr(zh,eng);
      byId('board-temp').textContent = data.temperature == null ? '—' : data.temperature+' °C';
      byId('board-bus').textContent = 'UART1 · GPIO20 · 1 Mbps';
      byId('board-imu').textContent = data.imu.toUpperCase()+' · I²C0 · 0x6B';
      byId('board-profile').textContent = data.saved ? tr('已保存','Saved') : tr('未标定','Uncalibrated');
      config.textContent = tr('下载板级配置','Download board profile')+' · TOML';
      features.textContent = tr('网页控制','WEB CONTROL');
      description.textContent = tr('先核对关节方向、记录全部 HOME 并标定 IMU。全部松力后进入控制页，点击「用网页控制」接管。','Check directions, record HOME and calibrate the IMU. Release torque before taking control.');
      for (const id of ['overview-adapter','overview-pad']) byId(id).textContent = tr('未启用','Inactive');
    };
  } else if (byId('tab-calibration')) {
    restrict(['centerServo']);
    byId('applyHelp').textContent = '切换页面前请承托机身，全部松力矩并保存标定。';
    for (const button of document.querySelectorAll('[data-trigger]')) {
      if (byId(button.dataset.trigger)?.inert) button.inert = true;
    }
    document.querySelector('.workspace-tag').textContent='K230D · 实物标定';
  } else {
    restrict(['use-pad']);
    conversation(true);
    window.k230dFeedback = data => {
      const en = controlLocale.language === 'en';
      for (const button of document.querySelectorAll('button[inert]')) button.disabled = true;
      byId('stop').disabled = false;
      const ok = data.calibration?.state === 'applied';
      byId('calibration-status').textContent = data.blocker || (ok ? (en?'Calibration ready':'本机标定就绪') : (en?'Waiting for calibration':'等待标定'));
      if (!data.monitor) {
        if (data.state?.policy==='homing') byId('robot-phase').textContent = en?'Moving to HOME':'缓慢回中';
        if (data.this_page && !data.imu_ok) byId('control-guide').textContent = en?'Waiting for IMU':'等待 IMU 就绪';
        if (data.this_page) byId('use-web').disabled = true;
        const stop = data.state?.move?.limited_by?.find(v => v.startsWith('k230d:'));
        if (stop) {
          const [, reason, ...rest] = stop.split(':');
          const detail = rest.join(':');
          const cause = {
            feedback: en ? 'Invalid servo feedback' : '舵机反馈不完整或异常',
            imu: en ? 'IMU feedback expired' : 'IMU 反馈失效',
            command: en ? 'Command timeout' : '网页指令超时',
            deadline: en ? 'Control deadline missed' : '控制周期超时',
            arm: en ? 'Could not confirm torque on' : '上力未通过检查',
            output: en ? 'Motor output failed' : '舵机输出失败，请核对力矩状态'
          }[reason] || (en ? 'Controller stopped' : '控制已停止');
          const suffix = ['command','deadline'].includes(reason) ? ' ms' : '';
          byId('robot-phase').textContent = en ? 'Stopped' : '控制已停止';
          byId('control-guide').textContent = cause;
          const message = byId('message');
          message.textContent = cause + (detail ? ' · ' + detail + suffix : '');
          message.title = message.textContent;
          message.classList.add('error');
        }
        return;
      }
      const count = data.servo_ids.length;
      byId('control-owner').textContent = location.protocol==='https:' && location.hostname!=='192.168.7.1' ? 'Wi-Fi' : 'USB';
      byId('control-rule').textContent = en ? 'Standby' : '待机';
      byId('control-guide').textContent = data.blocker || (en?'Take control to begin':'点击「用网页控制」开始');
      byId('connection-label').textContent = count+'/15 '+(en ? 'online' : '在线');
      byId('use-web').disabled = !!data.blocker;
      byId('message').textContent = data.last_error || data.blocker || (en?'Ready':'可以接管，接管不会上力');
    };
  }
})();
