(() => {
  const button = document.getElementById('camera-toggle');
  const image = document.getElementById('camera-preview');
  const status = document.getElementById('camera-status');
  const {t} = controlLocale;
  const m2Http = location.protocol !== 'https:' &&
    document.querySelector('meta[name="m2-control-timing"]')?.content === '1';
  const httpsPort = document.querySelector('meta[name="ai-https-port"]')?.content;
  let active = false;
  let state = '';

  function render() {
    if (m2Http) {
      const en = document.documentElement.lang === 'en';
      button.textContent = en ? 'Open HTTPS camera page' : '打开 HTTPS 摄像头页面';
      status.textContent = en ? 'Sign in on the secure control page to use the camera.' : '请在 HTTPS 控制页登录后开启摄像头。';
      button.disabled = !httpsPort || httpsPort === '0';
      return;
    }
    button.textContent = t(active ? '关闭摄像头' : '开启摄像头');
    button.setAttribute('aria-pressed', String(active));
    status.textContent = state ? t(state) : '';
    image.alt = t('USB 摄像头画面');
  }
  function stop(message = '') {
    active = false;
    image.hidden = true;
    image.removeAttribute('src');
    state = message;
    render();
  }

  button.addEventListener('click', () => {
    if (m2Http) {
      if (httpsPort && httpsPort !== '0') {
        const target = new URL(location.href);
        target.protocol = 'https:';
        target.port = httpsPort;
        location.assign(target.href);
      }
      return;
    }
    if (active) return stop();
    active = true;
    state = '正在连接摄像头…';
    image.src = '/api/camera/stream';
    render();
  });
  image.addEventListener('load', () => {
    if (!active) return;
    image.hidden = false;
    state = '';
    render();
  });
  image.addEventListener('error', () => {
    if (active) stop('摄像头不可用，请检查 USB 连接或关闭其他预览页。');
  });
  window.addEventListener('pagehide', () => stop());
  new MutationObserver(render).observe(document.documentElement, {attributes: true, attributeFilter: ['lang']});
  render();
})();
