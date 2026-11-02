/* ResQLink app.
 *
 * Four views in one page:
 *   Home                 what the project is, with live numbers from the running system
 *   Get help             a person sends an SOS and watches it move through the system
 *   Responder dashboard  live list and map of requests, plus the health of the pipeline
 *   How it works         the problem, how a request travels (with live numbers), the limits
 * The first three have tabs in the top bar. All four are also in the menu (three-line button).
 *
 * Everything shown from the API is put on the page as text, never as HTML,
 * so nobody can inject markup through a request description.
 */
(function () {
  'use strict';

  const R = window.ResQ;
  const API = String(window.RESQ_API_BASE || '').replace(/\/+$/, '');
  const CENTER = window.RESQ_DEFAULT_CENTER || [11.0168, 76.9558];
  const ZOOM = window.RESQ_DEFAULT_ZOOM || 11;

  // Map pictures come from free public tile servers, tried in this order.
  // Tile servers must be told which site is asking, so tile requests (and only
  // tile requests) send this site's address as the referrer.
  const TILE_REFERRER = 'origin';
  const TILE_SOURCES = [
    {
      name: 'OpenStreetMap',
      url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      probe: (z, x, y) => 'https://tile.openstreetmap.org/' + z + '/' + x + '/' + y + '.png',
      options: { maxZoom: 19 },
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
    },
    {
      name: 'Esri',
      url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}',
      probe: (z, x, y) => 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/' + z + '/' + y + '/' + x,
      options: { maxZoom: 19 },
      attribution: 'Tiles &copy; <a href="https://www.esri.com" target="_blank" rel="noopener">Esri</a>',
    },
  ];

  const STATUS_EVERY_MS = 5000;
  const DASHBOARD_EVERY_MS = 4000;
  const TRACK_EVERY_MS = 3000;
  const TRACK_GIVE_UP_MS = 15 * 60 * 1000;
  const NEW_HIGHLIGHT_MS = 8000;
  const STORE_KEY = 'resqlink.lastRequest';
  const SESSION_KEY = 'resqlink.session';
  const AUTH = window.RESQ_AUTH || null; // which Cognito pool to sign in to (filled in by the server)

  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const narrow = window.matchMedia('(max-width: 899px)');

  // One orchestrated moment when the page first opens (see "Page load" in styles.css).
  if (!reducedMotion) {
    document.documentElement.classList.add('intro');
    setTimeout(() => document.documentElement.classList.remove('intro'), 1800);
  }

  // ------------------------------------------------------------------
  // Small helpers
  // ------------------------------------------------------------------

  const $ = (selector, root) => (root || document).querySelector(selector);

  function el(tag, options) {
    const node = document.createElement(tag);
    const o = options || {};
    if (o.class) node.className = o.class;
    if (o.text !== undefined) node.textContent = o.text;
    if (o.attrs) Object.keys(o.attrs).forEach((k) => node.setAttribute(k, o.attrs[k]));
    if (o.on) Object.keys(o.on).forEach((k) => node.addEventListener(k, o.on[k]));
    for (let i = 2; i < arguments.length; i += 1) {
      if (arguments[i]) node.append(arguments[i]);
    }
    return node;
  }

  async function api(path, init) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), (init && init.timeoutMs) || 10000);
    try {
      const options = Object.assign({ signal: controller.signal }, init || {});
      options.headers = Object.assign({}, (init && init.headers) || {}, options.body ? { 'Content-Type': 'application/json' } : {});
      const response = await fetch(API + path, options);
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      return { ok: response.ok, status: response.status, data: data, offline: false };
    } catch (_) {
      return { ok: false, status: 0, data: null, offline: true, timedOut: controller.signal.aborted };
    } finally {
      clearTimeout(timer);
    }
  }

  let toastTimer = null;
  function toast(message) {
    const box = $('#toast');
    box.textContent = message;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, 5000);
  }

  function loadLast() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORE_KEY) || 'null');
      if (saved && typeof saved.id === 'string' && Date.now() - saved.at < 24 * 3600 * 1000) return saved;
    } catch (_) { /* storage may be blocked; the app works without it */ }
    return null;
  }
  function saveLast(id) {
    try { localStorage.setItem(STORE_KEY, JSON.stringify({ id: id, at: Date.now() })); } catch (_) { /* ignore */ }
  }
  function clearLast() {
    try { localStorage.removeItem(STORE_KEY); } catch (_) { /* ignore */ }
  }

  function storeGet(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }
  function storeSet(key, value) {
    try {
      localStorage.setItem(key, value);
      return true;
    } catch (_) {
      return false; // storage blocked or full: the page still works while it stays open
    }
  }

  // A tile server that refuses us (for example OpenStreetMap blocking an app)
  // still answers with a picture saying so, so the browser cannot tell that it
  // failed. Instead, ask each server for one real tile and look at the answer.
  function tileCoords(lat, lon, z) {
    const n = Math.pow(2, z);
    const x = Math.floor(((lon + 180) / 360) * n);
    const latRad = (lat * Math.PI) / 180;
    const y = Math.floor(((1 - Math.log(Math.tan(latRad) + 1 / Math.cos(latRad)) / Math.PI) / 2) * n);
    return { z: z, x: x, y: y };
  }

  async function chooseTileSource() {
    const t = tileCoords(CENTER[0], CENTER[1], 8);
    for (const source of TILE_SOURCES) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 6000);
      try {
        const response = await fetch(source.probe(t.z, t.x, t.y), {
          mode: 'cors',
          referrerPolicy: TILE_REFERRER,
          signal: controller.signal,
        });
        if (response.ok) return source;
      } catch (_) { /* refused, offline or too slow: try the next server */ } finally {
        clearTimeout(timer);
      }
    }
    return TILE_SOURCES[0];
  }

  const tileSource = chooseTileSource();

  function addTiles(map) {
    tileSource.then((source) => {
      L.tileLayer(source.url, Object.assign({ attribution: source.attribution, referrerPolicy: TILE_REFERRER }, source.options)).addTo(map);
    });
  }

  // ------------------------------------------------------------------
  // Views and tabs
  // ------------------------------------------------------------------

  const tabs = { home: $('#tab-home'), help: $('#tab-help'), dash: $('#tab-dash') };
  const panels = { home: $('#view-home'), help: $('#view-help'), dash: $('#view-dash'), volunteer: $('#view-volunteer'), how: $('#view-how') };
  const TAB_ORDER = ['home', 'help', 'dash']; // the "How it works" page has no tab; it lives in the menu
  const HASHES = { home: '#home', help: '#help', dash: '#dashboard', volunteer: '#volunteer', how: '#how' };
  let currentView = null;

  function viewFromHash() {
    const hash = location.hash;
    if (hash === '#dashboard') return 'dash';
    if (hash === '#help') return 'help';
    if (hash === '#volunteer') return 'volunteer';
    if (hash === '#how' || hash.indexOf('#how-') === 0) return 'how';
    return 'home';
  }

  // "#how-limits" means: open How it works and scroll to the section called how-limits
  function anchorFromHash() {
    const id = location.hash.indexOf('#how-') === 0 ? location.hash.slice(1) : '';
    return id && document.getElementById(id) ? id : '';
  }

  function showView(name, updateHash, anchor) {
    if (!panels[name]) name = 'home';
    const sameView = currentView === name;
    currentView = name;
    Object.keys(panels).forEach((key) => { panels[key].hidden = key !== name; });
    TAB_ORDER.forEach((key) => {
      tabs[key].setAttribute('aria-selected', String(key === name));
      tabs[key].tabIndex = key === name ? 0 : -1;
    });
    if (name === 'how') tabs.home.tabIndex = 0; // keep the tab bar reachable from the keyboard
    document.querySelectorAll('.drawer-nav a').forEach((link) => {
      if (link.dataset.go === name) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
    if (updateHash !== false) {
      try { history.replaceState(null, '', anchor ? '#' + anchor : HASHES[name]); } catch (_) { /* ignore */ }
    }
    stopDashboard();
    if (name !== 'dash') cancelNewPassword(); // a half-finished first sign-in is not kept around
    if (name === 'dash') {
      initDashboardMap();
      startDashboard();
    } else if (name === 'volunteer') {
      if (!sameView) resetVolunteerView();
    } else if (name === 'help') {
      setTimeout(() => { if (pick.map) pick.map.invalidateSize(); }, 0);
    }
    const target = anchor ? document.getElementById(anchor) : null;
    if (target) {
      const behavior = sameView && !reducedMotion ? 'smooth' : 'auto';
      requestAnimationFrame(() => target.scrollIntoView({ block: 'start', behavior: behavior }));
    } else {
      window.scrollTo(0, 0);
      $('#main').scrollTop = 0;
    }
  }

  TAB_ORDER.forEach((key) => {
    tabs[key].addEventListener('click', () => showView(key));
    tabs[key].addEventListener('keydown', (event) => {
      if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
      const step = event.key === 'ArrowRight' ? 1 : -1;
      const next = TAB_ORDER[(TAB_ORDER.indexOf(key) + step + TAB_ORDER.length) % TAB_ORDER.length];
      showView(next);
      tabs[next].focus();
    });
  });

  // ------------------------------------------------------------------
  // Menu: the three-line button and its slide-out panel
  // ------------------------------------------------------------------

  const menu = { button: $('#menu-btn'), drawer: $('#drawer'), close: $('#menu-close') };
  const menuIsOpen = () => document.body.classList.contains('menu-open');

  function openMenu() {
    document.body.classList.add('menu-open');
    menu.button.setAttribute('aria-expanded', 'true');
    menu.close.focus();
  }

  function closeMenu(returnFocus) {
    document.body.classList.remove('menu-open');
    menu.button.setAttribute('aria-expanded', 'false');
    if (returnFocus !== false) menu.button.focus();
  }

  menu.button.addEventListener('click', () => (menuIsOpen() ? closeMenu() : openMenu()));
  menu.close.addEventListener('click', () => closeMenu());
  $('#scrim').addEventListener('click', () => closeMenu());

  document.addEventListener('keydown', (event) => {
    if (!menuIsOpen()) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeMenu();
      return;
    }
    if (event.key !== 'Tab') return;
    // keep keyboard focus inside the panel while it is open
    const items = Array.from(menu.drawer.querySelectorAll('a[href], button')).filter((node) => node.offsetParent !== null);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (!menu.drawer.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  // Links with data-go (in the menu and on the How it works page) switch views without a page load.
  document.querySelectorAll('[data-go]').forEach((link) => {
    link.addEventListener('click', (event) => {
      event.preventDefault();
      const key = link.dataset.go;
      const fromMenu = menuIsOpen();
      if (fromMenu) closeMenu(false);
      if (key.indexOf('how-') === 0) showView('how', true, key);
      else showView(key);
      if (fromMenu) $('#main').focus({ preventScroll: true });
    });
  });

  window.addEventListener('hashchange', () => {
    if (menuIsOpen()) closeMenu(false);
    showView(viewFromHash(), false, anchorFromHash());
  });

  // ------------------------------------------------------------------
  // System health (header, banner and pipeline strip)
  // ------------------------------------------------------------------

  let lastStatus = null;
  let savedCount = null; // how many requests are stored (from /status, or the list when signed in)
  let statusUnreachable = false;
  let queueStreak = 0;
  let statusTimer = null;

  function setNode(id, value, active) {
    $('#n-' + id).textContent = value === null || value === undefined ? '–' : String(value);
    $('#node-' + id).dataset.active = active ? 'true' : 'false';
  }

  function renderHealth() {
    const known = lastStatus || statusUnreachable;
    const state = !known
      ? { tone: 'unknown', label: 'Checking system', detail: '' }
      : R.healthState(statusUnreachable ? null : lastStatus, { queueStreak: queueStreak });

    const pill = $('#health');
    pill.dataset.tone = state.tone;
    $('#health-text').textContent = state.label;

    const banner = $('#banner');
    if (state.tone === 'ok' || state.tone === 'unknown') {
      banner.hidden = true;
    } else {
      banner.hidden = false;
      banner.dataset.tone = state.tone;
      $('#banner-title').textContent = state.label;
      $('#banner-text').textContent = state.detail;
    }

    const live = lastStatus && !statusUnreachable ? lastStatus : null;
    setNode('queue', live && live.queueWaiting, live && live.queueWaiting > 0);
    setNode('flight', live && live.queueInFlight, live && live.queueInFlight > 0);
    setNode('dlq', live && live.deadLetterCount, live && live.deadLetterCount > 0);
    setNode('saved', savedCount, false);

    // Home page: the same numbers on the "one request, start to finish" journey
    const count = (id, value) => { $('#' + id).textContent = value === null || value === undefined ? '–' : String(value); };
    count('j-queue', live ? (live.queueWaiting || 0) + (live.queueInFlight || 0) : null);
    count('j-dlq', live && live.deadLetterCount);
    count('j-saved', savedCount);
    $('#jn-queue').dataset.active = live && live.queueWaiting + live.queueInFlight > 0 ? 'true' : 'false';
    $('#jn-dlq').dataset.active = live && live.deadLetterCount > 0 ? 'true' : 'false';
    $('#journey').dataset.tone = state.tone;

    // How it works page: the same numbers on the architecture diagram
    count('h-queue', live ? (live.queueWaiting || 0) + (live.queueInFlight || 0) : null);
    count('h-dlq', live && live.deadLetterCount);
    count('h-saved', savedCount);

    // Menu panel: the same health message as the top bar
    $('#menu-health').dataset.tone = state.tone;
    $('#menu-health-text').textContent = state.label;

    const hero = $('.hero-live');
    hero.dataset.tone = state.tone;
    $('#hero-live-text').textContent =
      state.tone === 'ok'
        ? state.label + '. ' + (savedCount === null ? 'Ready for requests.' : R.plural(savedCount, 'request', 'requests') + ' handled so far.')
        : state.tone === 'unknown'
          ? 'Checking the system'
          : state.label + '. ' + state.detail;
  }

  async function pollStatus() {
    const result = await api('/status');
    if (result.ok && result.data) {
      lastStatus = result.data;
      statusUnreachable = false;
      if (typeof result.data.savedCount === 'number') savedCount = result.data.savedCount;
      const queued = (result.data.queueWaiting || 0) + (result.data.queueInFlight || 0);
      queueStreak = queued > 0 ? queueStreak + 1 : 0;
    } else {
      statusUnreachable = true;
      queueStreak = 0;
    }
    renderHealth();
  }

  async function statusLoop() {
    await pollStatus();
    clearTimeout(statusTimer);
    if (document.visibilityState === 'visible') statusTimer = setTimeout(statusLoop, STATUS_EVERY_MS);
  }

  // ------------------------------------------------------------------
  // Get help: the form
  // ------------------------------------------------------------------

  const pick = { map: null, marker: null };

  function initPickMap() {
    pick.map = L.map('pick-map', { scrollWheelZoom: false }).setView(CENTER, ZOOM);
    addTiles(pick.map);
    pick.map.on('click', (event) => {
      setLocation(event.latlng.lat, event.latlng.lng, 'Pin placed. Drag it, or tap the map again, to adjust.');
    });
  }

  function setLocation(lat, lon, note) {
    lat = Math.round(lat * 1e5) / 1e5;
    lon = Math.round(lon * 1e5) / 1e5;
    $('#lat').value = String(lat);
    $('#lon').value = String(lon);
    if (!pick.marker) {
      pick.marker = L.marker([lat, lon], {
        draggable: true,
        keyboard: false,
        icon: L.divIcon({ className: '', html: el('span', { class: 'pin-dot' }), iconSize: [32, 32], iconAnchor: [16, 16] }),
      }).addTo(pick.map);
      pick.marker.on('dragend', () => {
        const at = pick.marker.getLatLng();
        setLocation(at.lat, at.lng, 'Pin moved.');
      });
    } else {
      pick.marker.setLatLng([lat, lon]);
    }
    clearError('loc');
    if (note) $('#loc-note').textContent = note;
  }

  ['lat', 'lon'].forEach((id) => {
    $('#' + id).addEventListener('change', () => {
      const latText = $('#lat').value.trim();
      const lonText = $('#lon').value.trim();
      const lat = Number(latText);
      const lon = Number(lonText);
      if (latText && lonText && Number.isFinite(lat) && Number.isFinite(lon) && Math.abs(lat) <= 90 && Math.abs(lon) <= 180) {
        setLocation(lat, lon, 'Pin moved to the coordinates you entered.');
        pick.map.setView([lat, lon], Math.max(pick.map.getZoom(), 14));
      }
    });
  });

  $('#locate').addEventListener('click', () => {
    const button = $('#locate');
    if (!navigator.geolocation) {
      $('#loc-note').textContent = 'This browser cannot share your location. Tap the map to drop a pin instead.';
      return;
    }
    button.disabled = true;
    $('#locate-text').textContent = 'Finding you';
    navigator.geolocation.getCurrentPosition(
      (position) => {
        const { latitude, longitude, accuracy } = position.coords;
        const metres = Math.round(accuracy);
        setLocation(
          latitude,
          longitude,
          (metres >= 1 ? 'Location found, accurate to about ' + metres + ' m.' : 'Location found.') + ' Drag the pin if it is off.'
        );
        pick.map.setView([latitude, longitude], 16);
        button.disabled = false;
        $('#locate-text').textContent = 'Use my location';
      },
      (error) => {
        $('#loc-note').textContent =
          error.code === 1
            ? 'Location access was blocked. Tap the map to drop a pin instead.'
            : 'Could not get your location. Tap the map to drop a pin instead.';
        button.disabled = false;
        $('#locate-text').textContent = 'Use my location';
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 30000 }
    );
  });

  // The message box grows with what is typed (up to a few lines). The "x of 500" counter only
  // appears when the box is getting full.
  function syncDescription() {
    const box = $('#description');
    $('#desc-count').textContent = String(box.value.length);
    $('#desc-count-wrap').hidden = box.value.length < 400;
    box.style.height = '';
    if (box.scrollHeight > 0) box.style.height = Math.min(box.scrollHeight, 168) + 'px';
  }
  $('#description').addEventListener('input', syncDescription);

  // ----- speaking instead of typing -----
  // The microphone in the message box uses the browser's own speech service (Chrome and Edge have one).
  // The person talks as long as they like, up to 60 seconds or until the 500-character box is full. The
  // words appear in the box as they are heard and can still be edited. Tapping the microphone again adds more.
  // Nothing is recorded or sent by ResQLink: the audio goes only to the browser's speech service.

  const voice = { rec: null, timer: 0, base: '' };
  const Recognition = R.speechRecognition(window);
  const VOICE_HELP = 'Type, or tap the microphone and speak.';
  const DESC_MAX = 500;

  function voiceSay(text, bad) {
    const note = $('#voice-note');
    note.textContent = text;
    note.classList.toggle('is-bad', !!bad);
  }

  function voiceButton(listening) {
    const button = $('#voice-btn');
    button.classList.toggle('is-listening', listening);
    button.setAttribute('aria-label', listening ? 'Stop listening' : 'Speak your message');
    $('#voice-lang').disabled = listening;
    $('#description').readOnly = listening; // no typing while the words are being written in
  }

  function showDescription(value) {
    $('#description').value = value;
    syncDescription();
  }

  // Stop listening. With no argument, the recogniser finishes and the words are tidied into the box (that
  // happens when it reports it has ended). 'keep' switches it off at once and leaves the box as it is now
  // (used when the SOS is sent). 'discard' switches it off and puts the box back as it was before.
  function stopVoice(how) {
    clearTimeout(voice.timer);
    const rec = voice.rec;
    if (!rec) return;
    if (how) {
      voice.rec = null; // its "ended" report is now ignored
      if (how === 'discard') showDescription(voice.base);
      voiceButton(false);
    }
    try {
      if (how) rec.abort();
      else rec.stop();
    } catch (error) {
      /* it had already stopped */
    }
  }

  function voiceFinished(rec, spoken, problem) {
    if (voice.rec !== rec) return; // thrown away on purpose
    clearTimeout(voice.timer);
    voice.rec = null;
    voiceButton(false);
    const text = R.tidySpoken(spoken);
    const placed = R.placeSpoken(voice.base, text, DESC_MAX);
    showDescription(placed.value);
    if (!text) {
      voiceSay(problem || R.speechError('no-speech'), true);
    } else if (!placed.inserted) {
      voiceSay('The box is full (500 characters). Delete a few words, then try again.', true);
    } else {
      voiceSay(
        placed.shortened
          ? 'The box is full, so the last words were left out. Check the text.'
          : 'Added. Check the text. Tap the microphone to add more.'
      );
    }
  }

  function startVoice() {
    const box = $('#description');
    if (R.roomLeft(box.value, DESC_MAX) < 10) {
      voiceSay('The box is full (500 characters). Delete a few words, then try again.', true);
      return;
    }
    let rec;
    try {
      rec = new Recognition();
    } catch (error) {
      voiceSay(R.speechError('start'), true);
      return;
    }
    let spoken = '';
    let problem = '';
    voice.base = box.value;
    rec.lang = R.voiceLang($('#voice-lang').value);
    rec.continuous = true; // keep listening through short pauses; Stop, the time limit or a full box ends it
    rec.interimResults = true;
    rec.maxAlternatives = 1;
    rec.onresult = (event) => {
      const pieces = [];
      for (let i = 0; i < event.results.length; i += 1) pieces.push(event.results[i][0].transcript);
      spoken = R.joinHeard(pieces);
      showDescription(R.placeSpoken(voice.base, R.tidySpoken(spoken), DESC_MAX).value); // the words appear as they are heard
      if (spoken.length >= R.roomLeft(voice.base, DESC_MAX)) stopVoice(); // the box would be full
    };
    rec.onerror = (event) => {
      if (event.error !== 'aborted') problem = R.speechError(event.error);
    };
    rec.onend = () => voiceFinished(rec, spoken, problem);
    voice.rec = rec;
    try {
      rec.start();
    } catch (error) {
      voice.rec = null;
      voiceSay(R.speechError('start'), true);
      return;
    }
    voice.timer = setTimeout(() => stopVoice(), R.VOICE.MAX_LISTEN_MS);
    voiceButton(true);
    voiceSay('Listening. Speak, then tap the blue square to stop.');
  }

  $('#voice-btn').addEventListener('click', () => {
    if (voice.rec) stopVoice();
    else startVoice();
  });

  if (!Recognition) {
    $('#voice-btn').disabled = true;
    $('#voice-lang').disabled = true;
    voiceSay("Voice typing doesn't work in this browser. Use Chrome or Edge, or type above.");
  }

  function resetVoice() {
    stopVoice('discard');
    voiceButton(false);
    if (Recognition) voiceSay(VOICE_HELP);
  }

  function showError(key, message) {
    const box = $('#e-' + key);
    if (box) {
      box.textContent = message;
      box.hidden = false;
    } else {
      const general = $('#form-error');
      general.textContent = message;
      general.hidden = false;
    }
  }
  function clearError(key) {
    const box = $('#e-' + key);
    if (box) box.hidden = true;
  }
  function clearAllErrors() {
    ['need', 'people', 'loc', 'photo'].forEach(clearError);
    $('#form-error').hidden = true;
  }

  document.querySelectorAll('input[name="need"]').forEach((radio) => radio.addEventListener('change', () => clearError('need')));
  $('#people').addEventListener('input', () => clearError('people'));

  // ----- the optional photo -----
  // The picture is made smaller here, on the phone (a few tries from large to small), then kept as text
  // until the SOS is sent. Nothing about it is stored except inside the saved SOS itself.

  const photo = { data: '', pending: null, token: 0 };

  function photoError(message) {
    const box = $('#e-photo');
    box.textContent = message || '';
    box.hidden = !message;
  }

  function clearPhoto() {
    photo.token += 1; // a picture still being prepared is ignored when it finishes
    photo.data = '';
    photo.pending = null;
    $('#photo').value = '';
    $('#photo-preview').hidden = true;
    $('#photo-img').removeAttribute('src');
    $('#photo-busy').hidden = true;
    photoError('');
  }

  function blobAsBase64(blob) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(blob);
    });
  }

  // createImageBitmap reads the file without making a web address for it (the page's security policy
  // does not allow those); older browsers fall back to reading it as text first.
  async function loadPicture(file) {
    if (typeof createImageBitmap === 'function') {
      try {
        return await createImageBitmap(file);
      } catch (_) { /* try the other way */ }
    }
    const url = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
    return new Promise((resolve, reject) => {
      const image = new Image();
      image.onload = () => resolve(image);
      image.onerror = () => reject(new Error('cannot read'));
      image.src = url;
    });
  }

  async function shrinkPhoto(file) {
    let picture;
    try {
      picture = await loadPicture(file);
    } catch (_) {
      return { ok: false, message: "This browser can't read that photo. Try a JPEG or PNG, or send without a photo." };
    }
    const width = picture.naturalWidth || picture.width;
    const height = picture.naturalHeight || picture.height;
    try {
      for (const step of R.PHOTO.steps) {
        const size = R.photoSize(width, height, step.side);
        if (!size) break;
        const canvas = document.createElement('canvas');
        canvas.width = size.width;
        canvas.height = size.height;
        const context = canvas.getContext('2d');
        context.fillStyle = '#FFFFFF'; // a see-through PNG becomes white, not black
        context.fillRect(0, 0, size.width, size.height);
        context.drawImage(picture, 0, 0, size.width, size.height);
        const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', step.quality));
        if (blob && blob.size <= R.PHOTO.maxBytes) return { ok: true, blob: blob, width: size.width, height: size.height };
      }
    } finally {
      if (picture.close) picture.close();
    }
    return { ok: false, message: "Couldn't make that photo small enough. Choose another, or send without a photo." };
  }

  $('#photo').addEventListener('change', () => {
    const file = $('#photo').files && $('#photo').files[0];
    if (!file) return; // the dialog was cancelled: keep what was chosen before
    photoError('');
    const problem = R.photoCheck(file);
    if (problem) {
      clearPhoto();
      photoError(problem);
      return;
    }
    photo.token += 1;
    const mine = photo.token;
    photo.data = '';
    $('#photo-preview').hidden = true;
    $('#photo-busy').hidden = false;
    photo.pending = (async () => {
      try {
        const result = await shrinkPhoto(file);
        if (photo.token !== mine) return;
        $('#photo-busy').hidden = true;
        if (!result.ok) {
          $('#photo').value = '';
          photoError(result.message);
          return;
        }
        const text = await blobAsBase64(result.blob);
        if (photo.token !== mine) return;
        photo.data = text;
        $('#photo-img').src = 'data:image/jpeg;base64,' + text;
        $('#photo-size').textContent = R.sizeLabel(result.blob.size) + ', ' + result.width + ' by ' + result.height + ' pixels';
        $('#photo-preview').hidden = false;
      } catch (_) {
        if (photo.token === mine) {
          $('#photo-busy').hidden = true;
          $('#photo').value = '';
          photoError("Couldn't get that photo ready. Choose another, or send without a photo.");
        }
      } finally {
        if (photo.token === mine) photo.pending = null;
      }
    })();
  });

  $('#photo-remove').addEventListener('click', () => {
    clearPhoto();
    $('#photo').focus();
  });

  function showPhotoNote(text) {
    $('#tracker-photo').textContent = text || '';
    $('#tracker-photo').hidden = !text;
  }

  function readForm() {
    const chosen = document.querySelector('input[name="need"]:checked');
    return {
      needType: chosen ? chosen.value : '',
      people: $('#people').value,
      vulnerable: $('#vulnerable').checked,
      description: $('#description').value,
      contact: $('#contact').value,
      lat: $('#lat').value,
      lon: $('#lon').value,
      photo: photo.data,
    };
  }

  $('#sos-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    clearAllErrors();
    stopVoice('keep'); // a microphone still listening is switched off; the words heard so far are sent
    if (photo.pending) await photo.pending; // a photo still being made smaller is a second or two away

    const result = R.validateSos(readForm());
    if (!result.ok) {
      const map = { needType: 'need', people: 'people', location: 'loc' };
      Object.keys(result.errors).forEach((key) => showError(map[key] || key, result.errors[key]));
      const first = result.errors.needType ? $('input[name="need"]')
        : result.errors.people ? $('#people')
        : result.errors.location ? $('#locate')
        : null;
      if (first) first.focus();
      return;
    }

    // The id is made here, on the phone, so sending the same request again later
    // cannot create a second one: the system saves each id only once.
    const entry = { id: R.newRequestId(), payload: result.payload, queuedAt: Date.now() };

    const button = $('#send');
    button.disabled = true;
    button.textContent = 'Sending';
    const response = await postEntry(entry);
    button.disabled = false;
    button.textContent = 'Send SOS';

    if (response.ok && response.data && response.data.requestId) {
      saveLast(response.data.requestId);
      clearPhoto();
      showTracker(response.data.requestId, false);
      showPhotoNote(R.photoNote(response) || (entry.photoDropped ? 'Your SOS was sent without the photo, because the connection was too slow.' : ''));
      return;
    }

    // No signal, or the system is busy: keep the request on the phone and send it
    // again by itself. The person is told clearly what is happening.
    if (R.isRetryable(response)) {
      const added = R.outboxAdd(outbox.items, entry);
      if (!added.ok) {
        showError('form', 'This phone already has ' + R.OUTBOX_MAX + ' requests waiting to be sent. Wait until they go through.');
        return;
      }
      outbox.items = added.list;
      outbox.attempts = 0;
      clearPhoto(); // it is kept inside the saved request now
      persistOutbox();
      showPending(true);
      renderOutbox();
      scheduleFlush();
      return;
    }

    if (response.status === 400 && response.data && response.data.error) {
      showError('form', response.data.error);
    } else {
      showError('form', "Couldn't send your request. Try again in a moment. Your details are still here.");
    }
  });

  // ------------------------------------------------------------------
  // Sending when the signal is bad: the outbox
  //
  // A request that could not be sent stays on the phone (in localStorage, so it
  // survives closing the page) and is sent again when the connection returns, when
  // the page is opened again, every few seconds with growing gaps, or when the
  // person presses Send now.
  // ------------------------------------------------------------------

  const OUTBOX_KEY = 'resqlink.outbox';
  const outbox = {
    items: R.parseOutbox(storeGet(OUTBOX_KEY)),
    timer: null,
    busy: false,
    attempts: 0,
    lastTry: null,
    volatile: false, // true when this browser would not let us save it
  };

  function persistOutbox() {
    outbox.volatile = !storeSet(OUTBOX_KEY, JSON.stringify(outbox.items)) && outbox.items.length > 0;
  }

  async function postEntry(entry) {
    if (navigator.onLine === false) return { ok: false, status: 0, data: null, offline: true };
    const sending = R.entryToSend(entry); // without its photo once the photo has made sending time out twice
    if (entry.payload.photo && !sending.payload.photo) entry.photoDropped = true;
    const response = await api('/sos', {
      method: 'POST',
      body: JSON.stringify(R.requestBody(sending, Date.now())),
      timeoutMs: sending.payload.photo ? R.PHOTO_SEND_TIMEOUT_MS : undefined,
    });
    if (response.timedOut && sending.payload.photo) entry.photoTimeouts = (entry.photoTimeouts || 0) + 1;
    return response;
  }

  function renderOutbox() {
    const count = outbox.items.length;
    $('#outbox').hidden = count === 0;
    if (count) {
      $('#outbox-text').textContent = R.outboxMessage(count) + (outbox.volatile ? ' This browser cannot keep it, so leave this page open.' : '');
    }
    const label = outbox.busy ? 'Sending' : 'Send now';
    [$('#outbox-send'), $('#tracker-send')].forEach((button) => {
      button.disabled = outbox.busy;
      button.textContent = label;
    });
  }

  function scheduleFlush() {
    clearTimeout(outbox.timer);
    if (!outbox.items.length) return;
    outbox.timer = setTimeout(() => flushOutbox(false), R.retryDelayMs(outbox.attempts));
  }

  async function flushOutbox(manual) {
    clearTimeout(outbox.timer);
    if (outbox.busy || !outbox.items.length) return;
    outbox.busy = true;
    renderOutbox();

    let sentId = null;
    let refused = 0;
    let photoText = '';
    for (const entry of outbox.items.slice()) {
      const response = await postEntry(entry);
      if (response.ok && response.data && response.data.requestId) {
        outbox.items = R.outboxRemove(outbox.items, entry.id);
        sentId = response.data.requestId;
        photoText = R.photoNote(response) || (entry.photoDropped ? 'Your SOS was sent without the photo, because the connection was too slow.' : photoText);
      } else if (R.isRetryable(response)) {
        break; // still no signal: keep the order, try this one first next time
      } else {
        outbox.items = R.outboxRemove(outbox.items, entry.id); // the system will never accept this one
        refused += 1;
      }
    }

    outbox.busy = false;
    outbox.lastTry = new Date();
    persistOutbox();
    if (sentId) saveLast(sentId);
    renderOutbox();
    if (refused) toast('The system refused a saved request, so it was removed. Please send it again.');

    if (outbox.items.length) {
      outbox.attempts += 1;
      scheduleFlush();
      refreshPending();
      if (manual) toast('Still no connection. Your request is safe on this phone and will be sent automatically.');
      return;
    }

    outbox.attempts = 0;
    if (sentId) {
      toast('Back online. Your request was sent.' + (photoText ? ' ' + photoText : ''));
      // Switch the waiting screen to the normal tracker. If the person has started
      // a new form meanwhile, leave it alone: the request is remembered either way.
      if (trackerIsPending()) {
        showTracker(sentId, false);
        showPhotoNote(photoText);
      }
    } else if (trackerIsPending()) {
      $('#new-request').click(); // everything left was refused: back to the form
    }
  }

  window.addEventListener('online', () => {
    outbox.attempts = 0;
    flushOutbox(false);
  });
  $('#outbox-send').addEventListener('click', () => flushOutbox(true));
  $('#tracker-send').addEventListener('click', () => flushOutbox(true));

  // ------------------------------------------------------------------
  // Get help: following a request after it is sent
  // ------------------------------------------------------------------

  const tracker = { id: null, timer: null, startedAt: 0 };

  function setStep(name, state) {
    $('[data-step="' + name + '"]').dataset.state = state;
  }

  // The tracker has two looks. "sent": the system has the request. "pending": it is
  // still on the phone, waiting for a signal.
  const STEP_TEXT = {
    sent: ['Request sent', 'Saved on your phone'],
    queued: ['Safely queued', 'Sent to the system'],
    seen: ['Visible to responders', 'Visible to responders'],
    taken: ['A responder takes it', 'A responder takes it'],
  };

  function openTracker(mode) {
    $('#help-intro').hidden = true;
    $('#sos-form').hidden = true;
    $('#tracker').hidden = false;
    $('#tracker').dataset.mode = mode;
    Object.keys(STEP_TEXT).forEach((name) => {
      $('[data-step="' + name + '"]').textContent = STEP_TEXT[name][mode === 'pending' ? 1 : 0];
    });
    $('#tracker-send').hidden = mode !== 'pending';
    $('#tracker-call').hidden = mode !== 'pending';
    $('#tracker-why').hidden = true;
  }

  function trackerIsPending() {
    return !$('#tracker').hidden && $('#tracker').dataset.mode === 'pending';
  }

  function focusTracker() {
    // Only move the person's focus when they are looking at this page.
    if (currentView !== 'help') return;
    $('#tracker-title').focus();
    window.scrollTo(0, 0);
  }

  function pendingDetail() {
    let text = 'We could not reach the system just now, but your request is safe on this phone. It will be sent automatically as soon as you are back online.';
    if (outbox.items.length > 1) text += ' ' + outbox.items.length + ' requests are waiting.';
    if (outbox.volatile) text += ' This browser cannot keep it, so leave this page open.';
    if (outbox.lastTry) {
      text += ' Last tried at ' + outbox.lastTry.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }) + '.';
    }
    return text;
  }

  function showPending(focus) {
    stopTracking();
    openTracker('pending');
    const latest = outbox.items[outbox.items.length - 1];
    $('#tracker-id').textContent = latest ? latest.id : '';
    setStep('sent', 'done');
    setStep('queued', 'active');
    setStep('seen', 'todo');
    setStep('taken', 'todo');
    $('#tracker-title').textContent = 'Saved on your phone';
    $('#tracker-detail').textContent = pendingDetail();
    if (focus) focusTracker();
  }

  // Keep the waiting screen's text fresh, but never take over a form the person is filling in.
  function refreshPending() {
    if (trackerIsPending() && outbox.items.length) {
      $('#tracker-detail').textContent = pendingDetail();
      $('#tracker-id').textContent = outbox.items[outbox.items.length - 1].id;
    }
  }

  function showTracker(id, resumed) {
    tracker.id = id;
    tracker.startedAt = Date.now();
    openTracker('sent');
    $('#tracker-id').textContent = id;
    setStep('sent', 'done');
    setStep('queued', 'done');
    setStep('seen', 'active');
    setStep('taken', 'todo');
    showPhotoNote('');
    $('#tracker-title').textContent = resumed ? 'Your last request' : 'Your request was sent';
    $('#tracker-detail').textContent = 'It is safely queued and will appear on the responders’ map in a few seconds.';
    focusTracker();
    trackLoop();
  }

  function stopTracking() {
    clearTimeout(tracker.timer);
    tracker.id = null;
  }

  async function trackLoop() {
    clearTimeout(tracker.timer);
    const id = tracker.id;
    if (!id) return;

    const response = await api('/requests/' + encodeURIComponent(id));
    if (tracker.id !== id) return; // the person moved on while we waited

    const elapsed = Date.now() - tracker.startedAt;
    const item = response.ok && response.data ? response.data : null;

    if (item && item.status && item.status !== 'PENDING') {
      setStep('seen', 'done');
      setStep('taken', item.status === 'OPEN' ? 'active' : 'done');
      const copy = R.trackerCopy(item);
      $('#tracker-title').textContent = copy.title;
      $('#tracker-detail').textContent = copy.detail;
      const reasons = Array.isArray(item.priorityReasons) ? item.priorityReasons : [];
      $('#tracker-reasons').replaceChildren(...reasons.map((reason) => el('li', { text: String(reason) })));
      $('#tracker-why').hidden = reasons.length === 0;
      if (item.status === 'RESOLVED') return;
      tracker.timer = setTimeout(trackLoop, TRACK_EVERY_MS * 3); // keep watching for "resolved"
      return;
    }

    if (response.offline) {
      $('#tracker-detail').textContent = 'Your request was received. We cannot check its status right now and will keep trying.';
    } else if (elapsed > 20000) {
      $('#tracker-detail').textContent =
        'Processing is taking longer than usual. Your request is safe in the queue and will be handled automatically. You can keep this page open.';
    }
    if (elapsed < TRACK_GIVE_UP_MS) tracker.timer = setTimeout(trackLoop, TRACK_EVERY_MS);
  }

  $('#new-request').addEventListener('click', () => {
    stopTracking();
    clearLast();
    $('#tracker').hidden = true;
    $('#help-intro').hidden = false;
    $('#sos-form').hidden = false;
    $('#sos-form').reset();
    clearPhoto();
    resetVoice();
    syncDescription();
    $('#loc-note').textContent = 'Or tap the map to drop a pin where help is needed.';
    if (pick.marker) {
      pick.map.removeLayer(pick.marker);
      pick.marker = null;
    }
    clearAllErrors();
    setTimeout(() => pick.map.invalidateSize(), 0);
    window.scrollTo(0, 0);
  });

  // ------------------------------------------------------------------
  // Become a volunteer: open to everyone. The request goes to the control room, which decides.
  // ------------------------------------------------------------------

  const VOL_FIELDS = ['name', 'email', 'phone', 'area', 'note', 'consent'];

  function volError(key, message) {
    const box = $('#ev-' + key);
    box.textContent = message || '';
    box.hidden = !message;
  }

  function clearVolErrors() {
    VOL_FIELDS.forEach((key) => volError(key, ''));
    $('#volunteer-error').hidden = true;
  }

  // Back to an empty form (also wipes what was typed: these are personal details).
  function resetVolunteerView() {
    $('#volunteer-form').reset();
    $('#vol-note-count').textContent = '0';
    clearVolErrors();
    $('#volunteer-form').hidden = false;
    $('#volunteer-intro').hidden = false;
    $('#volunteer-done').hidden = true;
  }

  $('#vol-note').addEventListener('input', () => {
    $('#vol-note-count').textContent = String($('#vol-note').value.length);
  });
  VOL_FIELDS.forEach((key) => {
    $('#vol-' + key).addEventListener(key === 'consent' ? 'change' : 'input', () => volError(key, ''));
  });

  $('#volunteer-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    clearVolErrors();
    const result = R.validateVolunteer({
      name: $('#vol-name').value,
      email: $('#vol-email').value,
      phone: $('#vol-phone').value,
      area: $('#vol-area').value,
      note: $('#vol-note').value,
      consent: $('#vol-consent').checked,
      website: $('#vol-website').value,
    });
    if (!result.ok) {
      VOL_FIELDS.forEach((key) => { if (result.errors[key]) volError(key, result.errors[key]); });
      const first = VOL_FIELDS.find((key) => result.errors[key]);
      if (first) $('#vol-' + first).focus();
      return;
    }
    const button = $('#volunteer-send');
    button.disabled = true;
    button.textContent = 'Sending';
    const response = await api('/volunteers', { method: 'POST', body: JSON.stringify(result.payload) });
    button.disabled = false;
    button.textContent = 'Send my request';
    if (!response.ok) {
      const box = $('#volunteer-error');
      box.textContent = R.volunteerApplyError(response);
      box.hidden = false;
      return;
    }
    $('#volunteer-done-text').textContent = (response.data && response.data.message)
      || 'Thank you. The control room will review your request and may call you to check.';
    $('#volunteer-form').reset();
    $('#vol-note-count').textContent = '0';
    $('#volunteer-form').hidden = true;
    $('#volunteer-intro').hidden = true;
    $('#volunteer-done').hidden = false;
    $('#volunteer-done-title').focus();
    window.scrollTo(0, 0);
  });

  // ------------------------------------------------------------------
  // Responder dashboard
  // ------------------------------------------------------------------

  const dash = {
    map: null,
    layer: null,
    markers: new Map(), // requestId -> circle marker
    rings: new Map(),   // hotspot key -> { circle, label } on the map
    hotspots: [],       // groups of waiting requests close together, biggest first
    hotspotOf: new Map(), // requestId -> its hotspot
    cards: new Map(),   // requestId -> list item
    items: [],
    loaded: false,
    filter: 'open',
    selected: null,
    fitted: false,
    seen: null,         // ids already shown, so new arrivals can be highlighted
    newUntil: new Map(),
    failed: false,
    updatedAt: null,
    active: false,
    timer: null,
  };

  // ------------------------------------------------------------------
  // Responder sign in (Amazon Cognito). The page only keeps the token and sends it;
  // API Gateway checks it and the server decides what each role may do.
  // ------------------------------------------------------------------

  // challenge: a first sign-in with a temporary password, waiting for the person to choose their own.
  // It lives in memory only (never in storage) and is dropped when they leave the page.
  const auth = { session: null, user: null, refreshing: null, challenge: null };

  // The control room's list of people who asked to become volunteers.
  const vols = { items: [], loaded: false, polling: false, opened: false, busy: new Set(), inviteTimer: null };
  const INVITE_SHOWN_MS = 10 * 60 * 1000;

  function loadSession() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(SESSION_KEY) || 'null');
      if (saved && typeof saved.idToken === 'string') return saved;
    } catch (_) { /* storage may be blocked; signing in still works while the page stays open */ }
    return null;
  }

  function keepSession(session) {
    try {
      if (session) sessionStorage.setItem(SESSION_KEY, JSON.stringify(session));
      else sessionStorage.removeItem(SESSION_KEY);
    } catch (_) { /* ignore */ }
  }

  // Tabs forget the session when they close (sessionStorage), so a shared computer is safe by default.
  function setSession(session) {
    const user = R.sessionUser(session);
    auth.session = user ? session : null;
    auth.user = user;
    keepSession(auth.session);
  }

  async function cognito(target, payload) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch('https://cognito-idp.' + AUTH.region + '.amazonaws.com/', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-amz-json-1.1',
          'X-Amz-Target': 'AWSCognitoIdentityProviderService.' + target,
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      let data = null;
      try {
        data = await response.json();
      } catch (_) {
        data = null;
      }
      const type = data && data.__type ? String(data.__type).split('#').pop() : '';
      return { ok: response.ok, data: data, errorType: response.ok ? '' : (type || 'error'), offline: false };
    } catch (_) {
      return { ok: false, data: null, errorType: 'offline', offline: true };
    } finally {
      clearTimeout(timer);
    }
  }

  async function signIn(email, password) {
    const result = await cognito('InitiateAuth', {
      AuthFlow: 'USER_PASSWORD_AUTH',
      ClientId: AUTH.clientId,
      AuthParameters: { USERNAME: email, PASSWORD: password },
    });
    if (!result.ok) return { ok: false, message: R.signInError(result.errorType) };
    const challenge = R.newPasswordChallenge(result, email);
    if (challenge) return { ok: false, challenge: challenge };
    if (result.data && result.data.ChallengeName) return { ok: false, message: R.signInError(result.data.ChallengeName) };
    const session = R.sessionFromResult(result.data, null);
    if (!session) return { ok: false, message: R.signInError('') };
    if (!R.sessionUser(session)) return { ok: false, message: 'This account has no responder role. Ask the control room.' };
    setSession(session);
    return { ok: true };
  }

  // One refresh at a time. true = new token, false = refused (sign out), null = could not reach the service (keep the session).
  function refreshSession() {
    if (auth.refreshing) return auth.refreshing;
    const token = auth.session && auth.session.refreshToken;
    if (!token) return Promise.resolve(false);
    auth.refreshing = (async () => {
      const result = await cognito('InitiateAuth', {
        AuthFlow: 'REFRESH_TOKEN_AUTH',
        ClientId: AUTH.clientId,
        AuthParameters: { REFRESH_TOKEN: token },
      });
      const session = result.ok ? R.sessionFromResult(result.data, auth.session) : null;
      if (session && R.sessionUser(session)) {
        setSession(session);
        return true;
      }
      return result.offline ? null : false;
    })().finally(() => { auth.refreshing = null; });
    return auth.refreshing;
  }

  // A call that needs a signed-in responder: sends the token, renews it when it is about to
  // run out, and signs out cleanly when the server will not accept it any more.
  async function authedApi(path, init) {
    const refused = { ok: false, status: 401, data: null, offline: false };
    if (!auth.session) return refused;
    if (R.sessionExpiring(auth.session) && (await refreshSession()) === false) {
      signOut('Your session ended. Sign in again.');
      return refused;
    }
    if (!auth.session) return refused;
    const withToken = () => Object.assign({}, init, { headers: { Authorization: 'Bearer ' + auth.session.idToken } });
    let response = await api(path, withToken());
    if (response.status === 401) {
      if (auth.session && (await refreshSession())) response = await api(path, withToken());
      if (response.status === 401) signOut('Your session ended. Sign in again.');
    } else if (response.status === 403) {
      signOut('This account has no responder role. Ask the control room.');
    }
    return response;
  }

  function showAuthMessage(text) {
    $('#signin-error').textContent = text || '';
    $('#signin-error').hidden = !text;
  }

  // The dashboard is only shown to a signed-in responder; everyone else sees the sign-in card.
  function renderAuth() {
    const signedIn = !!auth.user;
    $('#signin').hidden = signedIn || !!auth.challenge;
    $('#newpass').hidden = signedIn || !auth.challenge;
    $('#newpass-email').textContent = auth.challenge && !signedIn ? auth.challenge.email : '';
    $('#dash-body').hidden = !signedIn;
    $('#account').hidden = !signedIn;
    $('#signin-form').hidden = !AUTH;
    $('#signin-unset').hidden = !!AUTH;
    if (signedIn) {
      $('#account-name').textContent = auth.user.name;
      $('#account-role').textContent = R.roleLabel(auth.user);
    }
    renderVolunteers();
  }

  function signOut(message) {
    setSession(null);
    auth.challenge = null;
    vols.items = [];
    vols.loaded = false;
    vols.opened = false;
    clearInvite();
    stopDashboard();
    dash.items = [];
    dash.loaded = false;
    dash.seen = null;
    dash.selected = null;
    dash.fitted = false;
    dash.newUntil.clear();
    clearPhotos();
    renderDashboard(); // empties the list and the map
    renderAuth();
    showAuthMessage(message || '');
  }

  $('#signin-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const email = $('#signin-email').value.trim();
    const password = $('#signin-password').value;
    if (!email || !password) {
      showAuthMessage('Type your email and password.');
      return;
    }
    const button = $('#signin-button');
    button.disabled = true;
    button.textContent = 'Signing in';
    const result = await signIn(email, password);
    button.disabled = false;
    button.textContent = 'Sign in';
    $('#signin-password').value = '';
    if (result.challenge) {
      auth.challenge = result.challenge;
      showAuthMessage('');
      showNewPasswordMessage('');
      renderAuth();
      $('#newpass-1').focus();
      return;
    }
    if (!result.ok) {
      showAuthMessage(result.message);
      $('#signin-password').focus();
      return;
    }
    showAuthMessage('');
    renderAuth();
    if (currentView === 'dash') {
      initDashboardMap();
      startDashboard();
    }
  });

  // ----- choosing your own password after a first sign-in with a temporary one -----

  function showNewPasswordMessage(text) {
    $('#newpass-error').textContent = text || '';
    $('#newpass-error').hidden = !text;
  }

  function cancelNewPassword() {
    if (!auth.challenge) return;
    auth.challenge = null;
    $('#newpass-1').value = '';
    $('#newpass-2').value = '';
    showNewPasswordMessage('');
    renderAuth();
  }

  $('#newpass-cancel').addEventListener('click', () => {
    cancelNewPassword();
    $('#signin-email').focus();
  });

  $('#newpass-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!auth.challenge) return;
    const first = $('#newpass-1').value;
    const problem = R.passwordProblem(first, $('#newpass-2').value);
    if (problem) {
      showNewPasswordMessage(problem);
      return;
    }
    const button = $('#newpass-button');
    button.disabled = true;
    button.textContent = 'Saving';
    const result = await cognito('RespondToAuthChallenge', R.newPasswordRequest(AUTH.clientId, auth.challenge, first));
    button.disabled = false;
    button.textContent = 'Save and sign in';
    $('#newpass-1').value = '';
    $('#newpass-2').value = '';
    if (!result.ok) {
      showNewPasswordMessage(R.newPasswordError(result.errorType));
      if (result.errorType === 'NotAuthorizedException' || result.errorType === 'ExpiredCodeException') {
        // the temporary sign-in ran out (it only lasts a few minutes): start again
        const message = R.newPasswordError(result.errorType);
        auth.challenge = null;
        renderAuth();
        showAuthMessage(message);
      }
      return;
    }
    const session = R.sessionFromResult(result.data, null);
    auth.challenge = null;
    showNewPasswordMessage('');
    if (!session || !R.sessionUser(session)) {
      renderAuth();
      showAuthMessage(session ? 'This account has no responder role. Ask the control room.' : "Couldn't sign in. Try again, or ask the control room.");
      return;
    }
    setSession(session);
    showAuthMessage('');
    renderAuth();
    toast('Password saved. You are signed in.');
    if (currentView === 'dash') {
      initDashboardMap();
      startDashboard();
    }
  });

  $('#signout').addEventListener('click', () => signOut(''));

  setSession(loadSession());
  renderAuth();

  function initDashboardMap() {
    if (dash.map) {
      setTimeout(() => dash.map.invalidateSize(), 0);
      return;
    }
    dash.map = L.map('dash-map').setView(CENTER, ZOOM);
    addTiles(dash.map);
    dash.map.createPane('hotspots').style.zIndex = '350'; // above the map pictures, below the request dots
    dash.ringLayer = L.layerGroup().addTo(dash.map);
    dash.layer = L.layerGroup().addTo(dash.map);
  }

  function startDashboard() {
    stopDashboard();
    renderAuth();
    if (!auth.user) return; // not signed in: the sign-in card is showing
    dash.active = true;
    dashboardLoop();
  }

  function stopDashboard() {
    dash.active = false;
    clearTimeout(dash.timer);
  }

  async function dashboardLoop() {
    if (!dash.active) return;
    await pollDashboard();
    clearTimeout(dash.timer);
    if (dash.active && document.visibilityState === 'visible') dash.timer = setTimeout(dashboardLoop, DASHBOARD_EVERY_MS);
  }

  async function pollDashboard() {
    const response = await authedApi('/requests');
    if (!auth.user) return; // signed out while we waited
    if (!response.ok || !response.data || !Array.isArray(response.data.items)) {
      dash.failed = true;
      renderSummary();
      return;
    }
    dash.failed = false;
    dash.updatedAt = new Date();

    const items = response.data.items;
    const ids = new Set(items.map((item) => item.requestId));
    if (dash.seen === null) {
      dash.seen = ids; // the first load is not "new"
    } else {
      ids.forEach((id) => {
        if (!dash.seen.has(id)) {
          dash.seen.add(id);
          dash.newUntil.set(id, Date.now() + NEW_HIGHLIGHT_MS);
        }
      });
    }
    dash.items = items;
    dash.loaded = true;
    savedCount = items.length;
    renderDashboard();
    renderHealth();
    pollVolunteers(); // only does anything for the control room
  }

  // ----- control room: people asking to become volunteers -----

  async function pollVolunteers() {
    if (!auth.user || !auth.user.controlRoom || vols.polling) return;
    vols.polling = true;
    const response = await authedApi('/volunteers');
    vols.polling = false;
    if (!auth.user || !auth.user.controlRoom) return;
    if (response.ok && response.data && Array.isArray(response.data.items)) {
      vols.items = response.data.items;
      vols.loaded = true;
      renderVolunteers();
    }
  }

  function renderVolunteers() {
    const panel = $('#volunteers');
    const show = !!(auth.user && auth.user.controlRoom);
    panel.hidden = !show;
    if (!show) return;
    const count = vols.items.length;
    $('#vol-count').textContent = String(count);
    panel.dataset.waiting = String(count > 0);
    $('#vol-empty').hidden = !vols.loaded || count > 0;
    if (count > 0 && !vols.opened) {
      vols.opened = true; // the first time people are waiting, open the list once
      panel.open = true;
    }
    const list = $('#vol-list');
    const sig = JSON.stringify(vols.items.map((v) => [v.volunteerId, v.name, v.phone, v.area, v.note]));
    if (list.dataset.sig === sig) {
      // same people: only the "applied 5 min ago" text can have changed
      list.querySelectorAll('.vol-when').forEach((node) => {
        const v = vols.items.find((item) => item.volunteerId === node.dataset.id);
        if (v) node.textContent = R.volunteerCard(v).applied;
      });
      return;
    }
    list.dataset.sig = sig;
    list.replaceChildren(...vols.items.map(buildVolunteerCard));
  }

  function buildVolunteerCard(item) {
    const v = R.volunteerCard(item);
    const approve = el('button', { class: 'mini strong', attrs: { type: 'button' }, text: 'Approve' });
    const decline = el('button', { class: 'mini', attrs: { type: 'button' }, text: 'Decline' });
    const buttons = [approve, decline];
    approve.addEventListener('click', () => decideVolunteer('approve', v, buttons));
    // Decline needs a second press, because a declined person cannot ask again for two weeks.
    let armed = null;
    decline.addEventListener('click', () => {
      if (armed === null) {
        decline.textContent = 'Sure? Decline';
        armed = setTimeout(() => { decline.textContent = 'Decline'; armed = null; }, 4000);
        return;
      }
      clearTimeout(armed);
      armed = null;
      decideVolunteer('decline', v, buttons);
    });

    return el('li', { class: 'vol-card', attrs: { 'data-id': v.id } },
      el('div', { class: 'vol-head' },
        el('span', { class: 'vol-name', text: v.name }),
        el('span', { class: 'vol-area', text: v.area }),
        el('span', { class: 'vol-when', attrs: { 'data-id': v.id }, text: v.applied })),
      el('p', { class: 'vol-contact' },
        v.phoneHref ? el('a', { attrs: { href: v.phoneHref }, text: 'Call ' + v.phone }) : el('span', { text: v.phone }),
        el('span', { text: v.email })),
      v.note ? el('p', { class: 'vol-note', text: v.note }) : null,
      el('div', { class: 'vol-actions' }, approve, decline));
  }

  async function decideVolunteer(kind, v, buttons) {
    if (vols.busy.has(v.id)) return;
    vols.busy.add(v.id);
    buttons.forEach((button) => { button.disabled = true; });
    const response = await authedApi('/volunteers/' + encodeURIComponent(v.id) + '/' + kind, { method: 'POST' });
    vols.busy.delete(v.id);
    if (!auth.user) return;
    toast(R.decisionMessage(kind, response, v.name));
    if (response.ok) {
      vols.items = vols.items.filter((item) => item.volunteerId !== v.id);
      renderVolunteers();
      if (kind === 'approve' && response.data && response.data.temporaryPassword) showInvite(response.data);
    } else if (response.status === 409 || response.status === 404) {
      pollVolunteers(); // someone else decided it first: show the truth
    } else {
      buttons.forEach((button) => { button.disabled = false; });
    }
  }

  // The temporary password is shown once, to the control room, and kept only in this box.
  function showInvite(data) {
    $('#invite-title').textContent = 'Approved: ' + (data.name || 'new volunteer');
    $('#invite-name').textContent = data.name || 'the volunteer';
    $('#invite-email').textContent = data.email || '';
    $('#invite-password').textContent = data.temporaryPassword;
    $('#invite').hidden = false;
    $('#volunteers').open = true;
    clearTimeout(vols.inviteTimer);
    vols.inviteTimer = setTimeout(clearInvite, INVITE_SHOWN_MS);
    $('#invite-copy').focus();
  }

  function clearInvite() {
    clearTimeout(vols.inviteTimer);
    $('#invite-password').textContent = '';
    $('#invite-name').textContent = '';
    $('#invite-email').textContent = '';
    $('#invite').hidden = true;
  }

  $('#invite-done').addEventListener('click', clearInvite);
  $('#invite-copy').addEventListener('click', async () => {
    const password = $('#invite-password').textContent;
    try {
      await navigator.clipboard.writeText(password);
      toast('Password copied.');
    } catch (_) {
      const range = document.createRange();
      range.selectNodeContents($('#invite-password'));
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      toast('Press Ctrl+C to copy the selected password.');
    }
  });

  function renderDashboard() {
    const visible = R.visibleRequests(R.sortRequests(dash.items), dash.filter);
    dash.hotspots = R.hotspots(dash.items); // from everything we know, whichever filter is showing
    dash.hotspotOf = new Map();
    dash.hotspots.forEach((h) => h.ids.forEach((id) => dash.hotspotOf.set(id, h)));
    renderList(visible);
    renderMarkers(visible);
    renderHotspots();
    renderSummary();
    if (!dash.fitted && visible.length) {
      dash.fitted = true;
      fitAll(visible);
    }
  }

  function renderSummary() {
    const s = R.summarize(dash.items);
    const stamp = dash.failed
      ? "Can't update. Retrying"
      : dash.updatedAt
        ? 'Updated ' + dash.updatedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
        : 'Loading';
    // replaceChildren turns a null argument into the text "null", so only real nodes go in
    const parts = [
      el('span', { text: s.waiting + ' waiting' }),
      el('span', { text: s.taken + ' taken' }),
      el('span', { class: 'sum-critical', text: s.critical + ' critical' }),
    ];
    if (dash.hotspots.length) {
      parts.push(el('button', {
        class: 'sum-hotspot',
        attrs: { type: 'button', title: 'Show the biggest hotspot on the map' },
        text: R.plural(dash.hotspots.length, 'hotspot', 'hotspots'),
        on: { click: () => zoomToHotspot(dash.hotspots[0]) },
      }));
    }
    parts.push(el('span', { class: 'stamp', text: stamp }));
    $('#summary').replaceChildren(...parts);
  }

  function signature(item) {
    return JSON.stringify([item.status, item.assignedTo, item.assignedSub, item.claimStale, auth.user && auth.user.sub, auth.user && auth.user.controlRoom, item.priorityScore, item.priorityLevel, item.description, item.peopleCount, item.contact, item.vulnerable, item.hasPhoto, item.escalatedAt, (dash.hotspotOf.get(item.requestId) || {}).count]);
  }

  function renderList(visible) {
    const list = $('#request-list');
    const wanted = new Set(visible.map((item) => item.requestId));
    dash.cards.forEach((card, id) => {
      if (!wanted.has(id)) {
        card.remove();
        dash.cards.delete(id);
      }
    });

    visible.forEach((item, index) => {
      const sig = signature(item);
      let card = dash.cards.get(item.requestId);
      if (!card || card.dataset.sig !== sig) {
        const fresh = buildCard(item);
        fresh.dataset.sig = sig;
        if (card) {
          const wasOpen = card.querySelector('details') && card.querySelector('details').open;
          if (wasOpen) fresh.querySelector('details').open = true;
          card.replaceWith(fresh);
        }
        card = fresh;
        dash.cards.set(item.requestId, card);
      }
      card.classList.toggle('is-selected', dash.selected === item.requestId);
      card.classList.toggle('is-new', (dash.newUntil.get(item.requestId) || 0) > Date.now());
      $('.age', card).textContent = R.timeAgo(item.createdAt);
      if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
    });

    $('#empty').hidden = visible.length > 0;
  }

  function buildCard(item) {
    const view = R.claimView(item, auth.user);
    const info = R.levelInfo(item.priorityLevel);
    const need = R.needLabel(item.needType);
    const card = el('li', {
      class: 'req',
      attrs: {
        'data-id': item.requestId,
        'data-level': String(item.priorityLevel || 'LOW').toUpperCase(),
        'data-status': item.status || 'OPEN',
      },
    });

    const main = el('button', {
      class: 'req-main',
      attrs: { type: 'button', 'aria-label': info.label + ' priority ' + need + ' request. Show on map.' },
      on: { click: () => selectRequest(item.requestId) },
    },
    el('span', { class: 'req-head' },
      el('span', { class: 'badge' }, el('span', { class: 'dot' }), info.label),
      el('span', { class: 'score', text: 'Score ' + (item.priorityScore === undefined ? '–' : item.priorityScore) }),
      el('span', { class: 'need', text: need }),
      view.label && view.kind !== 'resolved' ? el('span', { class: 'taken-chip', attrs: { 'data-kind': view.kind }, text: view.label }) : null,
      dash.hotspotOf.has(item.requestId)
        ? el('span', { class: 'hotspot-chip', attrs: { title: R.hotspotText(dash.hotspotOf.get(item.requestId)) }, text: 'Hotspot of ' + dash.hotspotOf.get(item.requestId).count })
        : null,
      el('span', { class: 'age', text: R.timeAgo(item.createdAt) })),
    el('span', { class: 'req-desc', text: item.description || 'No description given.' }),
    el('span', { class: 'req-meta' },
      el('span', { text: R.plural(item.peopleCount || 1, 'person', 'people') }),
      item.vulnerable ? el('span', { text: 'Children, elderly or disabled with them' }) : null));
    card.append(main);

    const actions = el('div', { class: 'req-actions' });
    const tel = R.telHref(item.contact);
    if (tel) {
      actions.append(el('a', { class: 'mini', attrs: { href: tel }, text: 'Call ' + item.contact }));
    } else if (item.contact) {
      actions.append(el('span', { class: 'mini-note', text: 'Contact: ' + item.contact }));
    }
    actions.append(el('a', {
      class: 'mini',
      attrs: { href: R.mapsUrl(item.lat, item.lon), target: '_blank', rel: 'noopener' },
      text: 'Open in Maps',
    }));
    card.append(actions);

    // A photo is only fetched when a responder asks for it, so the list stays light.
    if (item.hasPhoto) {
      const slot = el('div', { class: 'req-photo', attrs: { hidden: '' } });
      const toggle = el('button', { class: 'mini', attrs: { type: 'button', 'aria-expanded': 'false' }, text: 'Show photo' });
      toggle.addEventListener('click', () => togglePhoto(item.requestId, toggle, slot));
      actions.append(toggle);
      card.append(slot);
      if (photos.open.has(item.requestId)) showPhoto(item.requestId, toggle, slot);
    }

    // Second row: the reasons behind the score on the left, the decision on the right.
    const foot = el('div', { class: 'req-foot' });
    const reasons = Array.isArray(item.priorityReasons) ? item.priorityReasons : [];
    foot.append(reasons.length
      ? el('details', { class: 'why' },
        el('summary', { text: 'Why this priority' }),
        el('ul', {}, ...reasons.map((reason) => el('li', { text: String(reason) }))))
      : el('span', { class: 'why' }));
    if (view.kind === 'resolved') {
      foot.append(el('span', { class: 'resolved-tag', text: item.assignedTo ? 'Resolved. ' + item.assignedTo + ' took it.' : 'Resolved' }));
    } else {
      const buttons = el('div', { class: 'foot-buttons' });
      if (view.canClaim) {
        const take = el('button', { class: 'mini strong', attrs: { type: 'button' }, text: view.claimText });
        take.addEventListener('click', () => claimRequest(item, take, view.claimText));
        buttons.append(take);
      }
      if (view.canRelease) {
        const give = el('button', { class: 'mini', attrs: { type: 'button' }, text: view.releaseText });
        give.addEventListener('click', () => releaseRequest(item, give, view.releaseText));
        buttons.append(give);
      }
      const resolve = el('button', { class: view.canClaim ? 'mini' : 'mini strong', attrs: { type: 'button' }, text: 'Mark resolved' });
      resolve.addEventListener('click', () => resolveRequest(item, resolve));
      buttons.append(resolve);
      foot.append(buttons);
    }
    card.append(foot);
    return card;
  }

  // ----- photos on the dashboard -----

  const photos = { cache: new Map(), loading: new Map(), open: new Set(), epoch: 0 };

  function clearPhotos() {
    photos.epoch += 1; // a photo still on its way is thrown away when it arrives
    photos.cache.clear();
    photos.loading.clear();
    photos.open.clear();
  }

  // The picture as a web address the <img> can show, or null when none is stored (any more).
  function loadPhoto(id) {
    if (photos.cache.has(id)) return Promise.resolve(photos.cache.get(id));
    if (!photos.loading.has(id)) {
      const epoch = photos.epoch;
      const request = authedApi('/requests/' + encodeURIComponent(id) + '/photo').then((response) => {
        if (photos.epoch !== epoch) return null;
        photos.loading.delete(id);
        const text = response.ok && response.data && typeof response.data.data === 'string' ? response.data.data : '';
        if (text && /^[A-Za-z0-9+/]+={0,2}$/.test(text)) {
          const url = 'data:image/jpeg;base64,' + text;
          photos.cache.set(id, url);
          return url;
        }
        if (response.status === 404) {
          photos.cache.set(id, null);
          return null;
        }
        throw new Error('photo');
      }, (error) => {
        photos.loading.delete(id);
        throw error;
      });
      photos.loading.set(id, request);
    }
    return photos.loading.get(id);
  }

  function togglePhoto(id, toggle, slot) {
    if (photos.open.has(id)) {
      photos.open.delete(id);
      slot.hidden = true;
      toggle.textContent = 'Show photo';
      toggle.setAttribute('aria-expanded', 'false');
      return;
    }
    photos.open.add(id);
    showPhoto(id, toggle, slot);
  }

  async function showPhoto(id, toggle, slot) {
    toggle.textContent = 'Hide photo';
    toggle.setAttribute('aria-expanded', 'true');
    slot.hidden = false;
    if (!photos.cache.has(id)) slot.replaceChildren(el('p', { class: 'photo-state', text: 'Loading the photo' }));
    let url;
    try {
      url = await loadPhoto(id);
    } catch (_) {
      if (!auth.user) return;
      photos.open.delete(id);
      slot.hidden = true;
      toggle.textContent = 'Show photo';
      toggle.setAttribute('aria-expanded', 'false');
      toast("Couldn't load the photo. Try again.");
      return;
    }
    if (!auth.user || !photos.open.has(id)) return;
    if (!url) {
      slot.replaceChildren(el('p', { class: 'photo-state', text: 'This photo is not stored any more.' }));
      return;
    }
    const picture = el('img', { attrs: { src: url, alt: 'Photo sent with this request' } });
    const zoom = el('button', { class: 'photo-zoom', attrs: { type: 'button', 'aria-label': 'Enlarge the photo' } }, picture);
    zoom.addEventListener('click', () => {
      const large = zoom.classList.toggle('is-large');
      zoom.setAttribute('aria-label', large ? 'Make the photo smaller' : 'Enlarge the photo');
    });
    slot.replaceChildren(zoom);
  }

  // Take a request. The database lets only one responder win; the loser is told who got it.
  async function claimRequest(item, button, label) {
    button.disabled = true;
    button.textContent = 'Taking';
    const response = await authedApi('/requests/' + encodeURIComponent(item.requestId) + '/claim', { method: 'POST' });
    if (!auth.user) return;
    if (response.ok) {
      item.status = 'ASSIGNED';
      item.assignedTo = auth.user.name;
      item.assignedSub = auth.user.sub;
      item.assignedAt = new Date().toISOString();
      item.claimStale = false;
      renderDashboard();
      toast('You took this request.');
    } else if (response.status === 409 && response.data) {
      applyConflict(item, response.data);
      toast(R.conflictMessage(response.data));
    } else {
      button.disabled = false;
      button.textContent = label;
      toast(response.status === 404
        ? 'That request is not saved yet. Try again in a few seconds.'
        : "Couldn't reach the system. Try again.");
    }
  }

  async function releaseRequest(item, button, label) {
    button.disabled = true;
    button.textContent = 'Releasing';
    const response = await authedApi('/requests/' + encodeURIComponent(item.requestId) + '/release', { method: 'POST' });
    if (!auth.user) return;
    if (response.ok) {
      item.status = 'OPEN';
      delete item.assignedTo;
      delete item.assignedSub;
      delete item.assignedAt;
      delete item.claimStale;
      renderDashboard();
      toast('Released. Other responders can take it now.');
    } else if (response.status === 409 && response.data) {
      applyConflict(item, response.data);
      toast(response.data.status === 'ASSIGNED' ? 'Only ' + response.data.assignedTo + ' or the control room can release it.' : R.conflictMessage(response.data));
    } else {
      button.disabled = false;
      button.textContent = label;
      toast("Couldn't reach the system. Try again.");
    }
  }

  // The server's answer is the truth: show it right away instead of waiting for the next refresh.
  function applyConflict(item, data) {
    if (data.status === 'RESOLVED') {
      item.status = 'RESOLVED';
    } else if (data.assignedTo) {
      item.status = 'ASSIGNED';
      item.assignedTo = data.assignedTo;
      item.claimStale = false;
    }
    renderDashboard();
  }

  async function resolveRequest(item, button) {
    button.disabled = true;
    button.textContent = 'Resolving';
    const response = await authedApi('/requests/' + encodeURIComponent(item.requestId) + '/resolve', { method: 'POST' });
    if (!auth.user) return;
    if (response.ok) {
      item.status = 'RESOLVED';
      renderDashboard();
      toast('Marked as resolved.');
    } else {
      button.disabled = false;
      button.textContent = 'Mark resolved';
      toast("Couldn't mark it as resolved. Try again.");
    }
  }

  // ----- map markers -----

  function markerStyle(item) {
    const info = R.levelInfo(item.priorityLevel);
    const selected = dash.selected === item.requestId;
    if (item.status === 'RESOLVED') {
      return { radius: Math.max(info.radius - 3, 5), color: '#5B677D', weight: 2, dashArray: null, fillColor: '#FFFFFF', fillOpacity: 0.7 };
    }
    if (item.status === 'ASSIGNED') {
      // Taken: same colour, but paler with a dashed ring, so it is not read as "still waiting".
      return {
        radius: info.radius,
        color: selected ? '#17233B' : info.color,
        weight: selected ? 4 : 3,
        dashArray: selected ? null : '3 4',
        fillColor: info.color,
        fillOpacity: 0.35,
      };
    }
    return {
      radius: info.radius,
      color: selected ? '#17233B' : '#FFFFFF',
      weight: selected ? 4 : 2,
      dashArray: null,
      fillColor: info.color,
      fillOpacity: 0.92,
    };
  }

  function buildPopup(item) {
    const info = R.levelInfo(item.priorityLevel);
    return el('div', { class: 'pop' },
      el('strong', { text: info.label + ' priority: ' + R.needLabel(item.needType) }),
      el('p', { text: item.description || 'No description given.' }),
      el('p', { text: R.plural(item.peopleCount || 1, 'person', 'people') + (item.vulnerable ? ', including vulnerable people' : '') }),
      item.contact ? el('p', { text: 'Contact: ' + item.contact }) : null,
      item.status === 'ASSIGNED' ? el('p', { text: 'Taken by ' + item.assignedTo }) : null,
      el('p', { text: R.timeAgo(item.createdAt) }));
  }

  function hasLocation(item) {
    return Number.isFinite(item.lat) && Number.isFinite(item.lon) && Math.abs(item.lat) <= 90 && Math.abs(item.lon) <= 180;
  }

  function renderMarkers(visible) {
    if (!dash.map) return;
    const wanted = new Set(visible.map((item) => item.requestId));
    dash.markers.forEach((marker, id) => {
      if (!wanted.has(id)) {
        dash.layer.removeLayer(marker);
        dash.markers.delete(id);
      }
    });

    // Lowest priority first, so the most urgent markers end up on top.
    visible.slice().reverse().forEach((item) => {
      if (!hasLocation(item)) return;
      let marker = dash.markers.get(item.requestId);
      if (!marker) {
        marker = L.circleMarker([item.lat, item.lon], markerStyle(item));
        marker.bindPopup(() => buildPopup(marker.item));
        marker.on('click', () => highlightCard(marker.item.requestId, true));
        marker.addTo(dash.layer);
        dash.markers.set(item.requestId, marker);
      }
      marker.item = item;
      marker.setStyle(markerStyle(item));
      marker.setRadius(markerStyle(item).radius);
      marker.bringToFront();
    });
  }

  // A dashed ring around each hotspot, with how many are waiting. Rings that are still the same
  // group are left alone, so an open ring does not flicker every few seconds.
  function renderHotspots() {
    if (!dash.map) return;
    const wanted = new Set(dash.hotspots.map((h) => h.key));
    dash.rings.forEach((ring, key) => {
      if (!wanted.has(key)) {
        dash.ringLayer.removeLayer(ring.circle);
        dash.ringLayer.removeLayer(ring.label);
        dash.rings.delete(key);
      }
    });
    dash.hotspots.forEach((h) => {
      if (dash.rings.has(h.key)) return;
      const color = R.levelInfo(h.level).color;
      const circle = L.circle([h.lat, h.lon], {
        radius: h.radiusM, pane: 'hotspots', color: color, weight: 2, dashArray: '8 6',
        fillColor: color, fillOpacity: 0.12, interactive: false,
      });
      const sentence = R.hotspotText(h);
      const label = L.marker([h.lat + h.radiusM / 111195, h.lon], { // sits on the top edge of the ring
        icon: L.divIcon({ className: 'hotspot-tag', html: el('span', { class: 'hotspot-count', text: h.count + ' waiting' }), iconSize: [84, 26], iconAnchor: [42, 40] }),
        title: sentence, alt: sentence, riseOnHover: true,
      });
      label.on('click', () => zoomToHotspot(h));
      label.on('keypress', (e) => { // the count is a button: Enter or Space does what a tap does
        const key = e.originalEvent && e.originalEvent.key;
        if (key === 'Enter' || key === ' ') {
          e.originalEvent.preventDefault();
          zoomToHotspot(h);
        }
      });
      circle.addTo(dash.ringLayer);
      label.addTo(dash.ringLayer);
      dash.rings.set(h.key, { circle: circle, label: label });
    });
    $('#lg-hotspot').hidden = dash.hotspots.length === 0;
  }

  function zoomToHotspot(h) {
    const ring = h && dash.rings.get(h.key);
    if (!ring || !dash.map) return;
    if (narrow.matches) $('#dash-map').scrollIntoView({ block: 'nearest', behavior: reducedMotion ? 'auto' : 'smooth' });
    // room above for the count, and clear of the "Show all requests" button
    dash.map.fitBounds(ring.circle.getBounds().pad(0.1), {
      maxZoom: 18, animate: !reducedMotion, paddingTopLeft: [16, 74], paddingBottomRight: [16, 16],
    });
  }

  function fitAll(visible) {
    const points = (visible || R.visibleRequests(dash.items, dash.filter)).filter(hasLocation).map((item) => [item.lat, item.lon]);
    if (!points.length || !dash.map) return;
    dash.map.fitBounds(L.latLngBounds(points).pad(0.25), { maxZoom: 15, animate: !reducedMotion });
  }

  function highlightCard(id, scrollIntoView) {
    dash.selected = id;
    dash.cards.forEach((card, cardId) => card.classList.toggle('is-selected', cardId === id));
    dash.markers.forEach((marker) => marker.setStyle(markerStyle(marker.item)));
    if (scrollIntoView) {
      const card = dash.cards.get(id);
      if (card) card.scrollIntoView({ block: 'nearest', behavior: reducedMotion ? 'auto' : 'smooth' });
    }
  }

  function selectRequest(id) {
    highlightCard(id, false);
    const marker = dash.markers.get(id);
    if (!marker || !dash.map) return;
    if (narrow.matches) $('#dash-map').scrollIntoView({ block: 'nearest', behavior: reducedMotion ? 'auto' : 'smooth' });
    dash.map.flyTo(marker.getLatLng(), Math.max(dash.map.getZoom(), 14), { animate: !reducedMotion, duration: 0.6 });
    marker.openPopup();
  }

  document.querySelectorAll('.seg button').forEach((button) => {
    button.addEventListener('click', () => {
      dash.filter = button.dataset.filter;
      document.querySelectorAll('.seg button').forEach((other) => other.setAttribute('aria-pressed', String(other === button)));
      renderDashboard();
    });
  });
  $('#fit').addEventListener('click', () => fitAll());

  // ------------------------------------------------------------------
  // Start
  // ------------------------------------------------------------------

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    clearTimeout(statusTimer);
    statusLoop();
    if (currentView === 'dash') startDashboard();
    if (outbox.items.length) {
      outbox.attempts = 0; // the person is back: try right away
      flushOutbox(false);
    }
  });

  initPickMap();
  showView(viewFromHash(), false, anchorFromHash());
  statusLoop();

  if (outbox.items.length) {
    // A request was left waiting last time. Show it, and try to send it now.
    renderOutbox();
    showPending(false);
    flushOutbox(false);
  } else {
    const previous = loadLast();
    if (previous) showTracker(previous.id, true);
  }
})();
