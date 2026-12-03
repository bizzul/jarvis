// Tieni-vivo per i display Google Cast (Nest Hub): senza, la pagina castata con DashCast torna alla
// schermata ambiente dopo una decina di minuti, perché per il dispositivo non sta suonando nulla.
// Si carica il ricevitore Cast dentro la pagina e ogni 9 minuti si «riproduce» un'immagine invisibile.
// Stessa tecnica di ha-catt-fix (github.com/swiergot/ha-catt-fix) e del ricevitore di Home Assistant.
// Fuori dai dispositivi Cast (user agent senza «CrKey») non fa nulla.
(() => {
  if (!navigator.userAgent.includes('CrKey')) return;
  const SDK = 'https://www.gstatic.com/cast/sdk/libs/caf_receiver/v3/cast_receiver_framework.js';
  const EVERY = 9 * 60 * 1000;
  const IMAGE = new URL('/icon-192.png', location.href).href;
  let context = null, player = null;

  function beat() {  // il titolo «Dummy …» è quello che gli strumenti di ricast riconoscono come schermata viva
    try {
      const m = cast.framework.messages, req = new m.LoadRequestData();
      req.autoplay = true;
      req.media = new m.MediaInformation();
      req.media.contentId = IMAGE;
      req.media.contentType = 'image/png';
      req.media.streamType = m.StreamType.NONE;
      req.media.metadata = new m.GenericMediaMetadata();
      req.media.metadata.title = 'Dummy ' + new Date().toTimeString();
      req.requestId = 0;
      player.load(req);
    } catch (err) { console.warn('cast keepalive', err); }
    setTimeout(beat, EVERY);
  }

  function clean() {  // il ricevitore aggiunge i suoi comandi e un foglio di stile sopra la pagina: via entrambi
    document.querySelector('touch-controls')?.remove();
    for (const el of document.querySelectorAll('body > div')) if (el.innerHTML.includes('--cast-controls')) el.remove();
  }

  function start() {
    if (context || !window.cast?.framework) return;
    context = cast.framework.CastReceiverContext.getInstance();
    if (context.getDeviceCapabilities() === null) return;  // non è stata lanciata da un cast
    new MutationObserver(clean).observe(document.body, { childList: true, subtree: true });
    const media = document.createElement('cast-media-player');
    media.style.display = 'none';
    document.body.append(media);
    context.addEventListener(cast.framework.system.EventType.READY, () => { context.setApplicationState('Jarvis'); beat(); });
    player = context.getPlayerManager();
    const options = new cast.framework.CastReceiverOptions();
    options.statusText = 'Jarvis';
    options.disableIdleTimeout = true;
    context.start(options);
  }

  const s = document.createElement('script');
  s.src = SDK; s.onload = start;
  document.head.append(s);
})();
