(() => {
  'use strict';
  const toggle = document.getElementById('camera-toggle');
  const status = document.getElementById('camera-status');
  const image = document.getElementById('camera-preview');
  if (!toggle || !status || !image) return;
  const panel = image.closest('.camera-panel');
  const title = panel.querySelector('strong');
  const canvas = document.createElement('canvas');
  canvas.id = image.id;
  canvas.width = 640;
  canvas.height = 360;
  canvas.hidden = true;
  image.replaceWith(canvas);
  const ctx = canvas.getContext('2d', {alpha: false});
  const fps = document.createElement('small');
  fps.setAttribute('aria-hidden', 'true');
  const label = document.createElement('span');
  status.replaceChildren(label, fps);
  status.setAttribute('aria-relevant', 'text');
  const css = document.createElement('style');
  css.textContent = [
    '.camera-panel #camera-preview{display:block;width:min(100%,640px,68vh);aspect-ratio:16/9;object-fit:contain;transform:none;pointer-events:none;background:#080c0d;margin:10px auto 0;border-radius:10px}',
    '#camera-status{font-size:13px;line-height:1.4;font-variant-numeric:tabular-nums}',
    '#camera-status small:not(:empty){margin-left:.8em;opacity:.85}',
    '#camera-status span:before{content:"";display:inline-block;vertical-align:.1em;width:.55em;height:.55em;margin-right:.5em;border-radius:50%;background:currentColor}',
    '#camera-status[data-tone=local] span:before{background:#29c998}',
    '#camera-status[data-tone=share] span:before{background:#ffb648}',
    '#camera-status[data-tone=warn] span:before{background:#ff735d}',
    '#camera-toggle[aria-pressed=true]{border-color:var(--accent)}',
    // Keep the sticks and stop button stationary even if the stream drops mid-drive.
    '@media(min-width:1100px){html:not(.app-layout) main{display:grid;grid-template-columns:40% minmax(0,1fr);column-gap:16px}',
    'html:not(.app-layout) main>*{grid-column:1/-1;min-width:0}',
    'html:not(.app-layout) main>.camera-panel{grid-column:1;margin:0;padding:16px;align-self:start}',
    'html:not(.app-layout) main>.controller{grid-column:2;border-radius:13px}',
    'html:not(.app-layout) .gamepad{grid-template-columns:minmax(0,1fr) 176px minmax(0,1fr);gap:10px;padding:8px 14px 16px}',
    'html:not(.app-layout) .controller-top{padding:16px 18px 10px}',
    'html:not(.app-layout) .joy{width:min(100%,192px);height:auto;aspect-ratio:1}',
    'html:not(.app-layout) .knob{width:60px;height:60px}',
    'html:not(.app-layout) .head-area .head-controls{max-width:192px;grid-template-columns:repeat(2,minmax(0,1fr))}',
    'html:not(.app-layout) .drive-button{padding:12px 8px;font-size:14px}',
    'html:not(.app-layout) .camera-panel #camera-preview{width:100%;margin:0}',
    'html:not(.app-layout) .camera-panel #camera-status{margin:10px 0 14px}',
    'html:not(.app-layout) .camera-panel:has(#camera-preview[hidden])::after{content:"";display:block;aspect-ratio:16/9;background:var(--bg);border:1px dashed var(--line);box-sizing:border-box;border-radius:10px}}',
    '@media(max-width:700px) and (orientation:portrait){.app-layout .camera-panel #camera-preview{width:min(100%,calc(var(--app-preview,25vh) * 16 / 9));margin-top:3px}}',
    '@media(orientation:landscape){.app-layout .camera-panel{overflow:hidden;min-width:0}',
    '.app-layout .camera-panel #camera-preview{position:absolute;inset:0;width:100%;height:100%;margin:0;border-radius:0}',
    '.app-layout .camera-panel #camera-status{position:absolute;bottom:4px;justify-self:center;max-width:96%;margin:0;padding:3px 7px;background:#081115db;color:#fff;border-radius:8px;pointer-events:none;font-size:11px}}'
  ].join('\n');
  document.head.append(css);

  const messages = {
    idle: ['本地预览已关 · AI 通话独立控制', 'Preview off · AI call controlled separately'],
    starting: ['正在打开相机…', 'Opening camera…'],
    waiting: ['画面中断，正在同步…', 'Video interrupted. Resyncing…'],
    login: ['登录过期，请重新登录', 'Session expired. Sign in again.'],
    busy: ['预览正被使用，请稍后重试', 'Preview busy. Try again later.'],
    camera: ['相机不可用，请稍后重试', 'Camera unavailable. Try again later.'],
    lost: ['预览已断开，请重新开启', 'Disconnected. Reopen preview.'],
    invalid: ['画面数据异常，请重新开启', 'Invalid video. Reopen preview.'],
    unsupported: ['当前浏览器不支持预览，请用新版浏览器通过 HTTPS 打开', 'Use HTTPS and a current browser for preview.'],
    shared: ['浏览器不支持 AI 视频的 H.264 预览。AI 通话不受影响，结束视频后自动恢复本地预览。', 'This browser cannot preview shared H.264 video. The AI call continues. Local preview resumes when AI video ends.'],
    0: ['仅本地预览', 'Local only'],
    1: ['仅本地预览 · AI 仅语音', 'Local video · AI voice only'],
    2: ['AI 视频连接中', 'Connecting AI video'],
    3: ['正在向 AI 发送视频', 'Sending video to AI'],
    4: ['仅本地预览 · AI 已转语音', 'Local video · AI switched to voice'],
    5: ['AI 视频状态未知', 'AI video status unknown']
  };
  let active = null;
  let mode = 'idle';
  function render(next) {
    mode = next;
    const en = document.documentElement.lang === 'en';
    title.textContent = en ? 'Onboard camera' : '板载摄像头';
    panel.setAttribute('aria-label', title.textContent);
    canvas.setAttribute('aria-label', title.textContent);
    toggle.textContent = active ? (en ? 'Close preview' : '关闭预览') : (en ? 'Local preview' : '本地预览');
    toggle.setAttribute('aria-pressed', String(Boolean(active)));
    label.textContent = messages[mode][+en];
    status.dataset.tone = mode === 2 || mode === 3 ? 'share' :
      [0,1,4].includes(mode) ? 'local' : ['idle','starting'].includes(mode) ? 'off' : 'warn';
  }
  new MutationObserver(() => render(mode)).observe(document.documentElement, {attributes:true,attributeFilter:['lang']});
  render(mode);

  function clearVideo(s) {
    s.generation++;
    s.latest = null;
    if (s.cancelImage) s.cancelImage();
    const decoder = s.decoder;
    s.decoder = null;
    if (decoder && decoder.state !== 'closed') decoder.close();
    canvas.hidden = true;
    if (ctx) ctx.clearRect(0,0,canvas.width,canvas.height);
    fps.textContent = '';
    s.frames = 0;
    s.rateStart = 0;
  }
  function stop(s, reason) {
    if (active !== s || !s) return;
    active = null;
    clearInterval(s.watch);
    s.abort.abort();
    if (s.reader) s.reader.cancel().catch(() => {});
    clearVideo(s);
    render(reason);
  }
  function resync(s) {
    if (!s.waiting) {
      s.waiting = performance.now();
      render('waiting');
    }
    clearVideo(s);
  }
  // The camera clock is monotonic but has a different epoch. Track excess
  // delivery time relative to the quickest frame, never the wall clock.
  function paint(s, frame, stamp) {
    const now = performance.now();
    if (now - stamp / 1000 - s.offset > 800) return resync(s);
    ctx.drawImage(frame,0,0,canvas.width,canvas.height);
    canvas.hidden = false;
    s.last = now;
    s.waiting = 0;
    if (mode !== s.ai) render(s.ai);
    if (!s.rateStart) s.rateStart = now;
    else if (++s.frames && now - s.rateStart >= 1000) {
      fps.textContent = Math.round(s.frames * 1000 / (now - s.rateStart)) + ' fps';
      s.rateStart = now;
      s.frames = 0;
    }
  }
  function show(s, decoder, frame) {
    try {
      if (active !== s || decoder !== s.decoder) return;
      paint(s,frame,frame.timestamp);
    } catch (_) {
      stop(s,'invalid');
    } finally {
      frame.close();
    }
  }
  function loadImage(s, blob) {
    return new Promise((resolve,reject) => {
      const image = new Image();
      const url = URL.createObjectURL(blob);
      function finish(ok) {
        image.onload = image.onerror = s.cancelImage = null;
        URL.revokeObjectURL(url);
        if (ok) resolve(image);
        else reject(new Error('JPEG'));
      }
      image.onload = () => finish(true);
      image.onerror = s.cancelImage = () => finish(false);
      try { image.src = url; } catch (_) { finish(false); }
    });
  }
  // At most one decode and the newest pending JPEG. The reader never
  // waits for the canvas, even on phones without WebCodecs.
  async function decodeJpeg(s) {
    if (s.busy) return;
    s.busy = true;
    try {
      while (active === s && s.latest) {
        const {data,stamp} = s.latest;
        const generation = s.generation;
        s.latest = null;
        let image;
        try {
          const blob = new Blob([data], {type:'image/jpeg'});
          if (!s.useImage && window.createImageBitmap) {
            try { image = await createImageBitmap(blob); }
            catch (_) { s.useImage = true; }
          }
          if (active !== s || s.generation !== generation) continue;
          if (!image) image = await loadImage(s,blob);
          if (active === s && s.generation === generation) paint(s,image,stamp);
        } catch (_) {
          if (active === s && s.generation === generation) stop(s,'invalid');
        } finally {
          if (image && image.close) image.close();
        }
      }
    } finally { s.busy = false; }
  }
  function sharedUnsupported(s) {
    clearVideo(s);
    s.unsupported = true;
    s.waiting = 0;
    render('shared');
  }
  function avcCodec(data) {
    // Annex B. Read profile_idc, constraint flags and level_idc from the SPS.
    for (let i=2; i+4<data.length; i++) {
      if (data[i-2]===0 && data[i-1]===0 && data[i]===1 && (data[i+1]&31)===7)
        return 'avc1.' + Array.from(data.subarray(i+2,i+5), b => b.toString(16).padStart(2,'0')).join('');
    }
    throw new Error('SPS');
  }
  function openDecoder(s, codec) {
    // Some desktop hardware decoders hold 16 frames of this 10 fps stream.
    // Never replay an old frame: async preference failure waits for a new IDR.
    const software = !s.defaultDecoder;
    const decoder = new VideoDecoder({
      output: frame => show(s, decoder, frame),
      error: error => {
        if (active !== s || s.decoder !== decoder) return;
        if (error.name !== 'NotSupportedError') return stop(s,'invalid');
        if (!software) return sharedUnsupported(s);
        s.defaultDecoder = true;
        clearVideo(s);
      }
    });
    s.decoder = decoder;
    const config = {codec, optimizeForLatency:true};
    if (software) config.hardwareAcceleration = 'prefer-software';
    try {
      decoder.configure(config);
      return s.decoder === decoder;
    } catch (error) {
      if (active !== s || s.decoder !== decoder) return false;
      if (software) {
        s.defaultDecoder = true;
        clearVideo(s);
        return openDecoder(s,codec);
      }
      if (error.name !== 'NotSupportedError') throw error;
      sharedUnsupported(s);
      return false;
    }
  }
  function receive(s, header, data) {
    const key = header.getUint8(4);
    s.ai = header.getUint8(5);
    if (!canvas.hidden && mode !== s.ai) render(s.ai);
    if (!data.length) return; // Heartbeats do not extend the displayed frame's lifetime.
    const format = key === 2 ? 'jpeg' : 'h264';
    if (s.format !== format) {
      if (s.format) {
        clearVideo(s);
        render('waiting');
        s.last = s.waiting = 0;
        s.start = performance.now();
      }
      s.format = format;
      s.unsupported = false;
      s.defaultDecoder = false;
    }
    s.lastPacket = performance.now();
    if (s.unsupported) return;
    if (format === 'h264' && (!window.VideoDecoder || !window.EncodedVideoChunk))
      return sharedUnsupported(s);
    const us = header.getUint32(8)*4294967296 + header.getUint32(12);
    if (!Number.isSafeInteger(us)) throw new Error('timestamp');
    if (us < s.stamp) return resync(s);
    s.stamp = us;
    // During a VPU timestamp fallback two access units can share one capture time.
    s.pts = Math.max(us,s.pts + 1);
    const offset = performance.now() - us / 1000;
    s.offset = Math.min(s.offset,offset);
    if (offset - s.offset > 800) return resync(s);
    if (format === 'jpeg') {
      if (data.length < 4 || data[0] !== 255 || data[1] !== 216 ||
          data[data.length-2] !== 255 || data[data.length-1] !== 217) throw new Error('JPEG');
      s.latest = {data,stamp:us};
      decodeJpeg(s);
      return;
    }
    if (s.decoder && s.decoder.decodeQueueSize >= 3) resync(s);
    if (!s.decoder) {
      if (!key || !openDecoder(s,avcCodec(data))) return;
    }
    s.decoder.decode(new EncodedVideoChunk({type:key?'key':'delta',timestamp:s.pts,data}));
  }

  async function stream(s) {
    const response = await fetch('/api/camera/preview', {
      method:'POST', headers:{'Content-Type':'application/json','X-EasyDuck-AI':'1'}, body:'{}',
      mode:'same-origin', credentials:'same-origin', cache:'no-store', redirect:'error', signal:s.abort.signal
    });
    if (active !== s) return;
    if (response.status !== 200 || !response.body ||
        response.headers.get('Content-Type')?.split(';')[0] !== 'application/octet-stream') {
      return stop(s,({401:'login',409:'busy',503:'camera'})[response.status] || 'lost');
    }
    s.reader = response.body.getReader();
    // HTTP chunks can split any field, or contain several records.
    const head = new Uint8Array(16);
    const view = new DataView(head.buffer);
    let block = head, used = 0;
    while (active === s) {
      const {value,done} = await s.reader.read();
      if (active !== s) return;
      if (done) return stop(s,'lost');
      let index = 0;
      try {
        while (index < value.length && active === s) {
          const n = Math.min(value.length-index,block.length-used);
          block.set(value.subarray(index,index+n),used);
          index += n;
          used += n;
          if (used < block.length) continue;
          used = 0;
          if (block === head) {
            const size = view.getUint32(0);
            if (size > 192*1024 || head[4]>2 || (head[4]===2 && (!size || size>128*1024)) ||
                head[5]>5 || view.getUint16(6)!==0)
              throw new Error('header');
            block = new Uint8Array(size);
            if (size) continue;
          }
          receive(s,view,block);
          block = head;
        }
      } catch (_) {
        return stop(s,'invalid');
      }
    }
  }
  toggle.addEventListener('click', () => {
    if (active) return stop(active,'idle');
    if (document.hidden) return;
    if (!ctx || !window.ReadableStream || !window.AbortController)
      return render('unsupported');
    const s = active = {abort:new AbortController(), start:performance.now(), last:0, waiting:0,
      offset:Infinity, stamp:-1, pts:-1, frames:0, rateStart:0, generation:0};
    render('starting');
    s.watch = setInterval(() => {
      const now = performance.now();
      if (active !== s) return;
      if (s.unsupported) {
        if (now-s.lastPacket>12000) stop(s,'lost');
        return;
      }
      // Clear stale video after 2 s, but allow the server's 6 s handover.
      if ((!s.last && now-s.start>12000) || (s.waiting && now-s.waiting>5200)) stop(s,'lost');
      else if (!s.waiting && s.last && now-s.last>2000) resync(s);
    },150);
    stream(s).catch(() => stop(s,'lost'));
  });
  document.addEventListener('visibilitychange', () => { if (document.hidden) stop(active,'idle'); });
  window.addEventListener('pagehide', () => stop(active,'idle'));
})();
