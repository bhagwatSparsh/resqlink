/* ResQLink: logic that does not touch the page.
 *
 * Kept separate from app.js so it can be tested on its own with Node
 * (see tests/js/logic.test.js). In the browser it is available as window.ResQ.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.ResQ = factory();
  }
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // Priority scale. Colour is never the only signal: every level also has a
  // text label and a different marker size on the map.
  const LEVELS = {
    CRITICAL: { rank: 4, label: 'Critical', color: '#B3122E', radius: 14 },
    HIGH: { rank: 3, label: 'High', color: '#E0600F', radius: 11 },
    MEDIUM: { rank: 2, label: 'Medium', color: '#D9A21B', radius: 9 },
    LOW: { rank: 1, label: 'Low', color: '#6F8AAE', radius: 7 },
  };

  const NEEDS = {
    medical: 'Medical help',
    rescue: 'Rescue',
    water: 'Drinking water',
    food: 'Food',
    shelter: 'Shelter',
    other: 'Something else',
  };
  const NEED_SHORT = {
    medical: 'Medical',
    rescue: 'Rescue',
    water: 'Water',
    food: 'Food',
    shelter: 'Shelter',
    other: 'Other',
  };

  function levelInfo(level) {
    return LEVELS[String(level || '').toUpperCase()] || LEVELS.LOW;
  }

  function needLabel(type) {
    return NEED_SHORT[String(type || '').toLowerCase()] || 'Other';
  }

  function plural(n, one, many) {
    return n + ' ' + (n === 1 ? one : many);
  }

  function isResolved(item) {
    return item && item.status === 'RESOLVED';
  }

  function isAssigned(item) {
    return item && item.status === 'ASSIGNED';
  }

  // Waiting for a responder, then taken, then resolved.
  function stateRank(item) {
    return isResolved(item) ? 2 : isAssigned(item) ? 1 : 0;
  }

  // Requests nobody has taken come first, most urgent first. Taken ones come
  // next and resolved ones last, so the top of the list is always the most
  // urgent request that still needs a responder.
  function sortRequests(items) {
    return items.slice().sort(function (a, b) {
      const ar = stateRank(a);
      const br = stateRank(b);
      if (ar !== br) return ar - br;
      const byScore = (b.priorityScore || 0) - (a.priorityScore || 0);
      if (byScore) return byScore;
      return String(a.createdAt || '').localeCompare(String(b.createdAt || ''));
    });
  }

  function visibleRequests(items, filter) {
    return filter === 'all' ? items : items.filter(function (i) { return !isResolved(i); });
  }

  function summarize(items) {
    const out = { total: items.length, open: 0, waiting: 0, taken: 0, critical: 0, high: 0, resolved: 0 };
    items.forEach(function (i) {
      if (isResolved(i)) {
        out.resolved += 1;
        return;
      }
      out.open += 1;
      if (isAssigned(i)) out.taken += 1;
      else out.waiting += 1;
      const level = String(i.priorityLevel || '').toUpperCase();
      if (level === 'CRITICAL') out.critical += 1;
      if (level === 'HIGH') out.high += 1;
    });
    return out;
  }

  // ----- hotspots: several waiting requests close together -----

  // A hotspot is 3 or more requests that nobody has taken yet, all within 150 m of the same spot,
  // so any two of them are within 300 m of each other. It helps responders send one team to a
  // street instead of reading the same street five times.
  const HOTSPOT = { radiusM: 150, minCount: 3, minRingM: 60, ringPaddingM: 30 };
  const EARTH_M = 6371008.8;

  // Straight-line distance in metres between two points (the haversine formula).
  function distanceM(lat1, lon1, lat2, lon2) {
    const rad = Math.PI / 180;
    const dLat = (lat2 - lat1) * rad;
    const dLon = (lon2 - lon1) * rad;
    const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
      Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) * Math.sin(dLon / 2);
    return 2 * EARTH_M * Math.asin(Math.min(1, Math.sqrt(a)));
  }

  function hasPlace(item) {
    return Number.isFinite(item.lat) && Number.isFinite(item.lon) && Math.abs(item.lat) <= 90 && Math.abs(item.lon) <= 180;
  }

  // The more urgent of two requests: higher level, then higher score, then the smaller id (so the
  // answer never depends on the order the server happened to list them in).
  function moreUrgent(a, b) {
    const ra = levelInfo(a.priorityLevel).rank;
    const rb = levelInfo(b.priorityLevel).rank;
    if (ra !== rb) return ra > rb;
    const sa = Number(a.priorityScore) || 0;
    const sb = Number(b.priorityScore) || 0;
    if (sa !== sb) return sa > sb;
    return String(a.requestId) < String(b.requestId);
  }

  function describeHotspot(members) {
    const ordered = members.slice().sort(function (a, b) { return a.requestId < b.requestId ? -1 : 1; });
    const lat = ordered.reduce(function (sum, m) { return sum + m.lat; }, 0) / ordered.length;
    const lon = ordered.reduce(function (sum, m) { return sum + m.lon; }, 0) / ordered.length;
    const reach = Math.max.apply(null, ordered.map(function (m) { return distanceM(lat, lon, m.lat, m.lon); }));
    const top = ordered.reduce(function (best, m) { return moreUrgent(m, best) ? m : best; });
    return {
      key: ordered.map(function (m) { return m.requestId; }).join('|'),
      ids: ordered.map(function (m) { return m.requestId; }),
      count: ordered.length,
      lat: lat,
      lon: lon,
      radiusM: Math.max(HOTSPOT.minRingM, Math.ceil(reach + HOTSPOT.ringPaddingM)),
      level: String(levelInfo(top.priorityLevel).label).toUpperCase(),
    };
  }

  // Groups the requests that are still waiting (not taken, not resolved) into hotspots, the
  // biggest group first. A request belongs to at most one hotspot.
  function hotspots(items) {
    const list = (Array.isArray(items) ? items : []).filter(function (i) {
      return i && typeof i.requestId === 'string' && !isResolved(i) && !isAssigned(i) && hasPlace(i);
    });
    const near = list.map(function () { return []; });
    for (let a = 0; a < list.length; a += 1) {
      for (let b = a + 1; b < list.length; b += 1) {
        // one degree of latitude is at least 111 km, so a bigger gap can never be within range
        if (Math.abs(list[a].lat - list[b].lat) * 111000 > HOTSPOT.radiusM) continue;
        if (distanceM(list[a].lat, list[a].lon, list[b].lat, list[b].lon) <= HOTSPOT.radiusM) {
          near[a].push(b);
          near[b].push(a);
        }
      }
    }

    const left = new Set(list.map(function (_, i) { return i; }));
    const found = [];
    for (;;) {
      let best = -1;
      let bestMembers = null;
      left.forEach(function (i) {
        const members = [i].concat(near[i].filter(function (j) { return left.has(j); }));
        if (members.length < HOTSPOT.minCount) return;
        if (best === -1 || members.length > bestMembers.length ||
            (members.length === bestMembers.length && moreUrgent(list[i], list[best]))) {
          best = i;
          bestMembers = members;
        }
      });
      if (best === -1) break;
      bestMembers.forEach(function (i) { left.delete(i); });
      found.push(describeHotspot(bestMembers.map(function (i) { return list[i]; })));
    }
    return found.sort(function (a, b) {
      if (a.count !== b.count) return b.count - a.count;
      const la = levelInfo(a.level).rank;
      const lb = levelInfo(b.level).rank;
      if (la !== lb) return lb - la;
      return a.key < b.key ? -1 : 1;
    });
  }

  function hotspotText(h) {
    return h.count + ' requests waiting within ' + (HOTSPOT.radiusM * 2) + ' m of each other';
  }

  function timeAgo(iso, now) {
    const then = Date.parse(iso);
    if (Number.isNaN(then)) return '';
    const seconds = Math.max(0, Math.round(((now === undefined ? Date.now() : now) - then) / 1000));
    if (seconds < 45) return 'just now';
    if (seconds < 90) return '1 min ago';
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return minutes + ' min ago';
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + ' h ago';
    return Math.floor(hours / 24) + ' d ago';
  }

  // ----- signing in -----
  //
  // The page never decides who may do what: API Gateway checks the token and the
  // server enforces the roles. Everything here only decides what to SHOW.

  function base64UrlToText(part) {
    const b64 = String(part).replace(/-/g, '+').replace(/_/g, '/');
    const padded = b64 + '==='.slice((b64.length + 3) % 4);
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    return new TextDecoder().decode(bytes);
  }

  // The claims inside a token, or null if it is not a token. This does NOT check the
  // signature (the browser cannot be trusted to; the server does that on every call).
  function decodeJwt(token) {
    try {
      const parts = String(token).split('.');
      if (parts.length !== 3) return null;
      const claims = JSON.parse(base64UrlToText(parts[1]));
      return claims && typeof claims === 'object' ? claims : null;
    } catch (_) {
      return null;
    }
  }

  // "[Responders ControlRoom]", "Responders,ControlRoom" or a real list, as a list.
  function parseGroups(raw) {
    const items = Array.isArray(raw) ? raw : String(raw === undefined || raw === null ? '' : raw)
      .replace(/^\s*\[|\]\s*$/g, '').split(/[,\s]+/);
    return items.map(function (g) { return String(g).replace(/^["']|["']$/g, '').trim(); })
      .filter(Boolean);
  }

  const RESPONDER_NAME_MAX = 40;

  function displayName(claims) {
    let name = String((claims && claims.name) || '').replace(/\s+/g, ' ').trim();
    if (!name) name = String((claims && claims.email) || '').split('@')[0];
    return name.slice(0, RESPONDER_NAME_MAX).trim() || 'Responder';
  }

  // Who the page is showing as signed in, from a session. null = nobody (or not a responder).
  function sessionUser(session) {
    const claims = session && decodeJwt(session.idToken);
    if (!claims || !claims.sub) return null;
    const groups = parseGroups(claims['cognito:groups']);
    const controlRoom = groups.indexOf('ControlRoom') !== -1;
    if (!controlRoom && groups.indexOf('Responders') === -1) return null;
    return { sub: String(claims.sub), name: displayName(claims), email: String(claims.email || ''), controlRoom: controlRoom };
  }

  function roleLabel(user) {
    return user && user.controlRoom ? 'Control room' : 'Responder';
  }

  // What Cognito answered to a sign-in, as a session ({idToken, refreshToken, expiresAt}) or null.
  function sessionFromResult(result, previous, now) {
    const auth = result && result.AuthenticationResult;
    if (!auth || !auth.IdToken) return null;
    const claims = decodeJwt(auth.IdToken);
    const fallback = (now === undefined ? Date.now() : now) + (Number(auth.ExpiresIn) || 3600) * 1000;
    return {
      idToken: auth.IdToken,
      refreshToken: auth.RefreshToken || (previous && previous.refreshToken) || '',
      expiresAt: claims && claims.exp ? claims.exp * 1000 : fallback,
    };
  }

  // True when the token is gone or will be within `marginMs` (so refresh before using it).
  function sessionExpiring(session, now, marginMs) {
    if (!session || !session.idToken) return true;
    return (session.expiresAt || 0) - (now === undefined ? Date.now() : now) < (marginMs === undefined ? 60000 : marginMs);
  }

  // Plain words for what Cognito said when a sign-in failed.
  function signInError(errorType) {
    switch (errorType) {
      case 'NotAuthorizedException':
      case 'UserNotFoundException':
        return 'Wrong email or password.';
      case 'TooManyRequestsException':
      case 'LimitExceededException':
        return 'Too many tries. Wait a minute and try again.';
      case 'PasswordResetRequiredException':
      case 'NEW_PASSWORD_REQUIRED':
        return 'This account needs a new password. Ask the control room to reset it.';
      case 'UserNotConfirmedException':
        return 'This account is not active yet. Ask the control room.';
      case 'offline':
        return "Couldn't reach the sign-in service. Check your connection and try again.";
      default:
        return "Couldn't sign in. Try again, or ask the control room.";
    }
  }

  // ----- responders taking requests -----

  // What a request's card should offer this responder (me = sessionUser(), or null).
  function claimView(item, me) {
    if (isResolved(item)) {
      return { kind: 'resolved', label: 'Resolved', canClaim: false, canRelease: false, canResolve: false };
    }
    if (!isAssigned(item)) {
      const open = { kind: 'open', label: '', canClaim: true, claimText: "I'll take this", canRelease: false, canResolve: true };
      // The system has already emailed responders once because nobody took this critical request.
      return item && item.escalatedAt ? Object.assign(open, { kind: 'escalated', label: 'Escalated, still untaken' }) : open;
    }
    if (me && item.assignedSub && item.assignedSub === me.sub) {
      return { kind: 'mine', label: 'Taken by you', canClaim: false, canRelease: true, releaseText: 'Release', canResolve: true };
    }
    // Somebody else has it. The control room may reassign it; anyone may take over a silent claim.
    const others = {
      label: 'Taken by ' + item.assignedTo,
      canClaim: false,
      canRelease: !!(me && me.controlRoom),
      releaseText: 'Reassign',
      canResolve: true,
    };
    if (item.claimStale) {
      return Object.assign(others, { kind: 'stale', label: 'Taken by ' + item.assignedTo + ', quiet for a while', canClaim: true, claimText: 'Take over' });
    }
    return Object.assign(others, { kind: 'other' });
  }

  // What to tell a responder when the server says no (HTTP 409).
  function conflictMessage(data) {
    if (data && data.status === 'RESOLVED') return 'That request was already resolved.';
    if (data && data.assignedTo) return data.assignedTo + ' took it a moment ago.';
    return 'Someone else already took it.';
  }

  // What the person who sent the request reads, from the request's current state.
  function trackerCopy(item) {
    const status = item && item.status;
    if (status === 'RESOLVED') {
      return {
        title: 'Responders marked this request as resolved',
        detail: 'If you still need help, send a new request.',
      };
    }
    if (status === 'ASSIGNED') {
      return {
        title: 'A responder has taken your request',
        detail: 'Someone is arranging help now. Keep your phone nearby. If someone is in danger, call 112.',
      };
    }
    return {
      title: 'Responders can see your request',
      detail: 'Priority: ' + levelInfo(item && item.priorityLevel).label +
        '. Responders work through requests from most urgent to least urgent.',
    };
  }

  // What the system health strip should say.
  //   status: the answer from GET /status, or null if it could not be reached
  //   opts.queueStreak: how many checks in a row found requests waiting
  function healthState(status, opts) {
    const streak = (opts && opts.queueStreak) || 0;
    if (!status) {
      return {
        tone: 'error',
        label: "Can't reach the system",
        detail: 'Showing the last information received. Trying again every few seconds.',
      };
    }
    const dead = status.deadLetterCount || 0;
    const queued = (status.queueWaiting || 0) + (status.queueInFlight || 0);
    if (dead > 0) {
      return {
        tone: 'warn',
        label: 'Recovering',
        detail:
          plural(dead, 'request is', 'requests are') +
          ' safe in the dead-letter queue. They are replayed automatically as soon as processing works again.',
      };
    }
    if (queued > 0 && streak >= 2) {
      return {
        tone: 'warn',
        label: 'Processing is delayed',
        detail:
          plural(queued, 'request is', 'requests are') +
          ' waiting in the queue. Nothing is lost. They are processed as soon as possible.',
      };
    }
    return {
      tone: 'ok',
      label: 'All systems working',
      detail: 'Every request is stored in a queue before it is processed, so none can be lost.',
    };
  }

  function round5(n) {
    return Math.round(n * 1e5) / 1e5;
  }

  // Mirrors the rules in the API, so people get a helpful message before
  // anything is sent. The API checks everything again.
  function validateSos(raw) {
    const errors = {};

    const needType = String(raw.needType || '').toLowerCase();
    if (!Object.prototype.hasOwnProperty.call(NEEDS, needType)) {
      errors.needType = 'Choose what you need.';
    }

    const peopleText = String(raw.people === undefined || raw.people === null ? '' : raw.people).trim();
    const people = Number(peopleText);
    if (!peopleText || !Number.isInteger(people) || people < 1 || people > 1000) {
      errors.people = 'Enter a whole number from 1 to 1000.';
    }

    const description = String(raw.description || '').trim();
    if (description.length > 500) errors.description = 'Keep the description under 500 characters.';

    const contact = String(raw.contact || '').trim();
    if (contact.length > 60) errors.contact = 'Keep the phone number under 60 characters.';

    const latText = String(raw.lat === undefined || raw.lat === null ? '' : raw.lat).trim();
    const lonText = String(raw.lon === undefined || raw.lon === null ? '' : raw.lon).trim();
    const lat = Number(latText);
    const lon = Number(lonText);
    if (!latText || !lonText) {
      errors.location = 'Choose where you are: tap the map or use your location.';
    } else if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) {
      errors.location = 'That location is not valid. Tap the map to choose again.';
    }

    const photo = typeof raw.photo === 'string' ? raw.photo : '';
    if (photo && (photo.length > PHOTO_B64_MAX || !BASE64_RE.test(photo))) {
      errors.photo = 'This photo cannot be sent. Remove it and choose another, or send without a photo.';
    }

    if (Object.keys(errors).length) return { ok: false, errors: errors };
    const payload = {
      needType: needType,
      lat: round5(lat),
      lon: round5(lon),
      peopleCount: people,
      vulnerable: Boolean(raw.vulnerable),
      description: description,
      contact: contact,
    };
    if (photo) payload.photo = photo;
    return { ok: true, errors: {}, payload: payload };
  }

  // ----- a photo with the SOS -----
  //
  // The phone shrinks the photo before sending: a few tries, from large to small, until it is
  // under maxBytes. (Re-drawing a picture also drops the location tags a phone puts inside it.)
  // The API checks everything again.

  const PHOTO = {
    maxBytes: 100 * 1024,
    serverMaxBytes: 120 * 1024,
    maxInputBytes: 40 * 1024 * 1024,
    steps: [
      { side: 1024, quality: 0.72 }, { side: 1024, quality: 0.6 }, { side: 800, quality: 0.6 },
      { side: 800, quality: 0.48 }, { side: 640, quality: 0.45 }, { side: 480, quality: 0.4 },
    ],
  };
  const PHOTO_B64_MAX = Math.ceil(PHOTO.serverMaxBytes / 3) * 4;
  const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

  // The picture's size after shrinking so that its longer side is at most maxSide (never enlarged).
  function photoSize(width, height, maxSide) {
    const w = Number(width);
    const h = Number(height);
    if (!(w >= 1) || !(h >= 1) || !(maxSide >= 1)) return null;
    const scale = Math.min(1, maxSide / Math.max(w, h));
    return { width: Math.max(1, Math.round(w * scale)), height: Math.max(1, Math.round(h * scale)) };
  }

  // '' when the chosen file can be tried, otherwise a sentence for the person.
  function photoCheck(file) {
    if (!file) return 'Choose a photo.';
    if (typeof file.type !== 'string' || file.type.indexOf('image/') !== 0) return 'That file is not a photo. Choose a picture from your gallery, or take one.';
    if (!file.size) return 'That photo is empty. Choose another.';
    if (file.size > PHOTO.maxInputBytes) return 'That photo is too large. Choose another.';
    return '';
  }

  function sizeLabel(bytes) {
    return Math.max(1, Math.round(Number(bytes) / 1024)) + ' KB';
  }

  // The SOS matters more than its photo. If sending with the photo keeps timing out (a very slow
  // connection), the next try goes without it, so the SOS itself gets through.
  const PHOTO_TIMEOUTS_BEFORE_DROP = 2;
  const PHOTO_SEND_TIMEOUT_MS = 20000;

  // What to post for an outbox entry: the entry itself, or a copy without its photo.
  function entryToSend(entry) {
    if (!entry.payload.photo || (entry.photoTimeouts || 0) < PHOTO_TIMEOUTS_BEFORE_DROP) return entry;
    const payload = Object.assign({}, entry.payload);
    delete payload.photo;
    return Object.assign({}, entry, { payload: payload });
  }

  // What to tell the person when the SOS was sent but its photo was not kept.
  function photoNote(response) {
    const data = response && response.data;
    if (!data || data.photo !== 'not_attached') return '';
    const why = data.photoNote ? ' ' + sentence(data.photoNote) : '';
    return 'Your SOS was sent, but the photo was not attached.' + why;
  }

  // Only digits (and a leading +) can become a tap-to-call link.
  function telHref(contact) {
    const cleaned = String(contact || '').replace(/[\s().-]/g, '');
    return /^\+?\d{6,15}$/.test(cleaned) ? 'tel:' + cleaned : null;
  }

  function mapsUrl(lat, lon) {
    return 'https://www.google.com/maps?q=' + encodeURIComponent(lat + ',' + lon);
  }

  // ------------------------------------------------------------------
  // Sending when the signal is bad
  //
  // An SOS that cannot be sent is kept on the phone (the "outbox") and sent
  // again by itself. Every request carries an id made on the phone, so a retry
  // can never create a second request: the server saves each id only once.
  // ------------------------------------------------------------------

  const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const OUTBOX_MAX = 5;
  const WEEK_MS = 7 * 24 * 3600 * 1000;
  const RETRY_STEPS_MS = [3000, 5000, 8000, 13000, 20000, 30000, 45000, 60000];

  // A random version-4 UUID. "fill" is only for tests.
  function newRequestId(fill) {
    const bytes = new Uint8Array(16);
    const c = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined;
    if (fill) fill(bytes);
    else if (c && c.getRandomValues) c.getRandomValues(bytes);
    else for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, function (b) { return (b + 256).toString(16).slice(1); }).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  }

  // Worth trying again later? No connection, a busy system and server trouble are.
  // A request the server refused as invalid (400) will never be accepted.
  function isRetryable(response) {
    if (!response) return false;
    if (response.offline) return true;
    return response.status === 408 || response.status === 429 || response.status >= 500;
  }

  // How long to wait before try number "attempt" (0, 1, 2 ...): quick at first,
  // then calmer, never longer than a minute. A little jitter keeps many phones
  // that come back online together from all knocking at the same moment.
  function retryDelayMs(attempt, random) {
    const base = RETRY_STEPS_MS[Math.min(Math.max(0, attempt), RETRY_STEPS_MS.length - 1)];
    const r = random === undefined ? Math.random() : random;
    return Math.round(base * (0.8 + 0.4 * r));
  }

  // Seconds this request has been waiting for a signal. Counted on the phone, so
  // a wrong phone clock cannot make a request look older or newer than it is.
  function delaySeconds(queuedAt, now) {
    const seconds = Math.round(((now === undefined ? Date.now() : now) - queuedAt) / 1000);
    return Math.min(Math.max(0, seconds), WEEK_MS / 1000);
  }

  // What is posted to the server for an outbox entry.
  function requestBody(entry, now) {
    return Object.assign({}, entry.payload, { requestId: entry.id, delayedSeconds: delaySeconds(entry.queuedAt, now) });
  }

  function cleanPayload(p) {
    if (!p || typeof p !== 'object') return null;
    if (typeof p.needType !== 'string' || !Object.prototype.hasOwnProperty.call(NEEDS, p.needType)) return null;
    if (!Number.isFinite(p.lat) || !Number.isFinite(p.lon) || Math.abs(p.lat) > 90 || Math.abs(p.lon) > 180) return null;
    const people = Number.isInteger(p.peopleCount) ? p.peopleCount : 1;
    const clean = {
      needType: p.needType,
      lat: p.lat,
      lon: p.lon,
      peopleCount: Math.min(Math.max(people, 1), 1000),
      vulnerable: Boolean(p.vulnerable),
      description: typeof p.description === 'string' ? p.description.slice(0, 500) : '',
      contact: typeof p.contact === 'string' ? p.contact.slice(0, 60) : '',
    };
    // a damaged photo is dropped, the request itself is kept
    if (typeof p.photo === 'string' && p.photo.length <= PHOTO_B64_MAX && BASE64_RE.test(p.photo)) clean.photo = p.photo;
    return clean;
  }

  // Read the saved outbox back from storage. Anything damaged or older than a
  // week is dropped, so one bad entry can never block the rest.
  function parseOutbox(text, now) {
    let data;
    try { data = JSON.parse(text || '[]'); } catch (_) { return []; }
    if (!Array.isArray(data)) return [];
    const at = now === undefined ? Date.now() : now;
    const kept = [];
    data.forEach(function (entry) {
      if (!entry || typeof entry.id !== 'string' || !UUID_RE.test(entry.id)) return;
      if (!Number.isFinite(entry.queuedAt) || at - entry.queuedAt > WEEK_MS) return;
      const payload = cleanPayload(entry.payload);
      if (!payload) return;
      if (kept.some(function (k) { return k.id === entry.id; })) return;
      kept.push({ id: entry.id, payload: payload, queuedAt: entry.queuedAt });
    });
    return kept.slice(0, OUTBOX_MAX);
  }

  function outboxAdd(list, entry) {
    if (list.length >= OUTBOX_MAX) return { ok: false, list: list };
    return { ok: true, list: list.concat([entry]) };
  }

  function outboxRemove(list, id) {
    return list.filter(function (entry) { return entry.id !== id; });
  }

  function outboxMessage(count) {
    if (count === 1) return '1 SOS is saved on this phone. It will be sent automatically when you are online.';
    return count + ' SOS requests are saved on this phone. They will be sent automatically when you are online.';
  }

  // ----- becoming a volunteer, and the control room's decision -----
  //
  // Anyone may ask. Only the control room sees the list and decides. Everything here only decides
  // what to SHOW; the server checks every rule again.

  const VOLUNTEER_LIMITS = { nameMin: 2, nameMax: RESPONDER_NAME_MAX, areaMin: 2, areaMax: 80, noteMax: 200 };
  const EMAIL_RE = /^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$/;
  const PASSWORD_MIN = 10; // the same rule the sign-in pool enforces

  // One tidy line: control characters and runs of spaces become single spaces.
  function oneLine(value) {
    return String(value === undefined || value === null ? '' : value)
      .replace(/[\u0000-\u001f\u007f]/g, ' ').replace(/\s+/g, ' ').trim();
  }

  function validateVolunteer(raw) {
    const errors = {};
    const name = oneLine(raw.name);
    if (name.length < VOLUNTEER_LIMITS.nameMin || name.length > VOLUNTEER_LIMITS.nameMax || !/\p{L}/u.test(name)) {
      errors.name = 'Enter your name (' + VOLUNTEER_LIMITS.nameMin + ' to ' + VOLUNTEER_LIMITS.nameMax + ' characters).';
    }
    const email = String(raw.email || '').trim().toLowerCase();
    if (!email || email.length > 120 || !EMAIL_RE.test(email)) errors.email = 'Enter an email address like name@example.com.';
    const phone = String(raw.phone || '').replace(/[\s\-()]/g, '');
    if (!/^\+?[0-9]{7,15}$/.test(phone)) errors.phone = 'Enter a phone number with 7 to 15 digits.';
    const area = oneLine(raw.area);
    if (area.length < VOLUNTEER_LIMITS.areaMin || area.length > VOLUNTEER_LIMITS.areaMax) {
      errors.area = 'Tell us where you can help (up to ' + VOLUNTEER_LIMITS.areaMax + ' characters).';
    }
    const note = oneLine(raw.note);
    if (note.length > VOLUNTEER_LIMITS.noteMax) errors.note = 'Keep this under ' + VOLUNTEER_LIMITS.noteMax + ' characters.';
    if (raw.consent !== true) errors.consent = 'Tick the box so the control room may contact you.';
    if (Object.keys(errors).length) return { ok: false, errors: errors };
    return {
      ok: true,
      errors: {},
      // "website" is a box people never see; only a script fills it in, and the server ignores those requests
      payload: { name: name, email: email, phone: phone, area: area, note: note, consent: true, website: String(raw.website || '') },
    };
  }

  function sentence(text) {
    const t = String(text || '').trim();
    if (!t) return '';
    return t.charAt(0).toUpperCase() + t.slice(1) + (/[.!?]$/.test(t) ? '' : '.');
  }

  // Plain words for why a volunteer request did not go through.
  function volunteerApplyError(response) {
    if (!response || response.offline || response.status === 0) return "Couldn't reach the server. Check your connection and try again. Your details are still here.";
    const said = response.data && response.data.error ? sentence(response.data.error) : '';
    if (response.status === 400 && said) return said;
    if (response.status === 429) return 'Too many requests right now. Wait a minute and try again.';
    if (response.status === 503) return said || 'Volunteer sign-up is not available right now. Try again later.';
    return "Couldn't send your request. Try again in a moment. Your details are still here.";
  }

  // What one waiting volunteer looks like on the control room's list.
  function volunteerCard(item, now) {
    return {
      id: String(item.volunteerId || ''),
      name: oneLine(item.name) || 'Unnamed',
      area: oneLine(item.area),
      email: oneLine(item.email),
      phone: oneLine(item.phone),
      phoneHref: telHref(item.phone),
      note: oneLine(item.note),
      applied: timeAgo(item.createdAt, now),
    };
  }

  // What to tell the control room after Approve or Decline. kind: 'approve' | 'decline'.
  function decisionMessage(kind, response, name) {
    const who = name || 'This volunteer';
    if (!response || response.offline) return "Couldn't reach the server. Try again.";
    const data = response.data || {};
    if (response.ok) {
      if (kind === 'decline') return who + ' was declined.';
      if (data.existing) return who + "'s email already has an account. Nothing was changed.";
      if (!data.temporaryPassword) return who + ' was already approved.';
      return who + ' was approved.';
    }
    if (response.status === 409) {
      if (data.status === 'APPROVING') return 'Someone in the control room is approving this right now.';
      return 'This request was already ' + String(data.status || 'decided').toLowerCase() + '.';
    }
    if (response.status === 404) return 'That request is gone. It may have been decided already.';
    return data.error ? sentence(data.error) : "Couldn't finish that. Try again.";
  }

  // ----- choosing a new password (the first time a volunteer signs in) -----

  // '' when the password is fine, otherwise one plain sentence about what to fix.
  function passwordProblem(password, repeat) {
    const p = String(password || '');
    if (p.length < PASSWORD_MIN) return 'Use at least ' + PASSWORD_MIN + ' characters.';
    if (!/[a-z]/.test(p) || !/[A-Z]/.test(p) || !/[0-9]/.test(p)) return 'Use a capital letter, a small letter and a number.';
    if (repeat !== undefined && p !== String(repeat)) return 'The two passwords are different.';
    return '';
  }

  // Cognito answers a first sign-in with a temporary password by asking for a new one.
  // Returns what is needed to answer it, or null when this is some other kind of answer.
  function newPasswordChallenge(result, email) {
    const data = result && result.data;
    if (!data || data.ChallengeName !== 'NEW_PASSWORD_REQUIRED' || typeof data.Session !== 'string' || !data.Session) return null;
    // answer with the account name Cognito itself gave (it is the exact internal one); the email is the fallback
    const given = data.ChallengeParameters || {};
    const username = [given.USER_ID_FOR_SRP, given.USERNAME].find((v) => typeof v === 'string' && v) || email;
    return { session: data.Session, email: email, username: username };
  }

  function newPasswordRequest(clientId, challenge, newPassword) {
    return {
      ChallengeName: 'NEW_PASSWORD_REQUIRED',
      ClientId: clientId,
      Session: challenge.session,
      ChallengeResponses: { USERNAME: challenge.username || challenge.email, NEW_PASSWORD: newPassword },
    };
  }

  function newPasswordError(errorType) {
    switch (errorType) {
      case 'InvalidPasswordException':
      case 'InvalidParameterException':
        return 'That password is not allowed. Use at least ' + PASSWORD_MIN + ' characters with a capital letter, a small letter and a number.';
      case 'NotAuthorizedException':
      case 'ExpiredCodeException':
        return 'That took too long, or the temporary password was already used. Go back and sign in again.';
      case 'TooManyRequestsException':
      case 'LimitExceededException':
        return 'Too many tries. Wait a minute and try again.';
      case 'offline':
        return "Couldn't reach the sign-in service. Check your connection and try again.";
      default:
        return "Couldn't save the password. Try again, or ask the control room.";
    }
  }

  // ----- speaking instead of typing -----
  // The browser's own speech service turns the voice into text. These helpers only tidy what comes
  // back and fit it into the emergency message box (which holds at most 500 characters).
  const VOICE = {
    MAX_LISTEN_MS: 60000, // the microphone switches itself off after this long
    LANGS: ['en-IN', 'hi-IN', 'ta-IN'],
  };
  const SENTENCE_END = /[.!?\u0964]$/; // . ! ? or the Hindi danda

  function voiceLang(code) {
    return VOICE.LANGS.indexOf(code) >= 0 ? code : VOICE.LANGS[0];
  }

  // The browser's speech recogniser, or null when this browser has none (Firefox, for example).
  function speechRecognition(win) {
    if (!win) return null;
    return win.SpeechRecognition || win.webkitSpeechRecognition || null;
  }

  // Splits on . ! ? only when followed by a space or the end, so "3.5 metres" stays in one piece.
  function splitSentences(text) {
    const clean = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
    if (!clean) return [];
    const parts = clean.match(/.+?(?:[.!?\u0964]+(?=\s|$)|$)/g) || [];
    return parts.map((part) => part.trim()).filter((part) => /[\p{L}\p{N}]/u.test(part));
  }

  // The recogniser hands back a list of pieces. Some phones send each new piece as the whole sentence so
  // far ("hello", "hello world", ...), which would repeat words; a piece that starts with the one before it
  // replaces it instead of being added after it.
  function joinHeard(pieces) {
    const out = [];
    (pieces || []).forEach((piece) => {
      const text = String(piece == null ? '' : piece).replace(/\s+/g, ' ').trim();
      if (!text) return;
      const last = out.length ? out[out.length - 1] : '';
      if (last && text.toLowerCase().indexOf(last.toLowerCase()) === 0) out[out.length - 1] = text;
      else out.push(text);
    });
    return out.join(' ');
  }

  function tidyEnd(text) {
    const trimmed = text.replace(/[,;:\s-]+$/, '');
    if (SENTENCE_END.test(trimmed)) return trimmed;
    return trimmed + (/[\u0900-\u097F]$/.test(trimmed) ? '\u0964' : '.'); // Hindi ends with a danda
  }

  function capital(text) {
    return text ? text.charAt(0).toLocaleUpperCase() + text.slice(1) : text;
  }

  // What was heard -> tidy text: spaces cleaned up, each sentence starts with a capital letter, and it
  // ends with a full stop. Nothing is cut here; the box's own limit is applied by placeSpoken.
  function tidySpoken(text) {
    const joined = splitSentences(text).map(capital).join(' ');
    return joined ? tidyEnd(joined) : '';
  }

  // How many more characters the box can take if spoken text is added after what is already in it.
  function roomLeft(current, maxChars) {
    const now = String(current == null ? '' : current);
    return (maxChars || 500) - now.length - (now && !/\s$/.test(now) ? 1 : 0);
  }

  function fitChars(text, room) {
    if (room <= 0) return '';
    if (text.length <= room) return text;
    let cut = text.slice(0, room);
    if (text.charAt(room) !== ' ') {
      const space = cut.lastIndexOf(' ');
      if (space <= 0) return ''; // not even the first word fits: add nothing rather than half a word
      cut = cut.slice(0, space);
    }
    cut = cut.replace(/[,;:\s-]+$/, '');
    return cut.length < room && !SENTENCE_END.test(cut) ? cut + '.' : cut;
  }

  // Adds the spoken text after what is already in the box, with one space between. Never goes over
  // maxChars (it cuts at a whole word). Returns { value, inserted, shortened }.
  function placeSpoken(current, spoken, maxChars) {
    const now = String(current == null ? '' : current);
    const text = String(spoken == null ? '' : spoken).trim();
    if (!text) return { value: now, inserted: '', shortened: false };
    const gap = now && !/\s$/.test(now) ? ' ' : '';
    const inserted = fitChars(text, roomLeft(now, maxChars));
    if (!inserted) return { value: now, inserted: '', shortened: true };
    return { value: now + gap + inserted, inserted: inserted, shortened: inserted.length < text.length };
  }

  // Plain words for what the speech recogniser reports when it stops.
  function speechError(code) {
    switch (code) {
      case 'not-allowed':
      case 'service-not-allowed':
        return 'The microphone is blocked. Allow it in your browser, or type below.';
      case 'no-speech':
        return "I didn't hear anything. Tap the button and try again.";
      case 'audio-capture':
        return 'No microphone was found. Please type below.';
      case 'network':
        return 'Voice needs an internet connection. Please type below.';
      case 'language-not-supported':
        return 'This language is not supported for voice here. Pick another or type below.';
      default:
        return "Voice didn't work this time. Please type below.";
    }
  }

  return {
    LEVELS: LEVELS,
    NEEDS: NEEDS,
    levelInfo: levelInfo,
    needLabel: needLabel,
    plural: plural,
    sortRequests: sortRequests,
    visibleRequests: visibleRequests,
    summarize: summarize,
    HOTSPOT: HOTSPOT,
    distanceM: distanceM,
    hotspots: hotspots,
    hotspotText: hotspotText,
    isAssigned: isAssigned,
    decodeJwt: decodeJwt,
    parseGroups: parseGroups,
    displayName: displayName,
    sessionUser: sessionUser,
    roleLabel: roleLabel,
    sessionFromResult: sessionFromResult,
    sessionExpiring: sessionExpiring,
    signInError: signInError,
    claimView: claimView,
    conflictMessage: conflictMessage,
    trackerCopy: trackerCopy,
    RESPONDER_NAME_MAX: RESPONDER_NAME_MAX,
    timeAgo: timeAgo,
    healthState: healthState,
    validateSos: validateSos,
    telHref: telHref,
    mapsUrl: mapsUrl,
    OUTBOX_MAX: OUTBOX_MAX,
    newRequestId: newRequestId,
    isRetryable: isRetryable,
    retryDelayMs: retryDelayMs,
    delaySeconds: delaySeconds,
    requestBody: requestBody,
    parseOutbox: parseOutbox,
    outboxAdd: outboxAdd,
    outboxRemove: outboxRemove,
    outboxMessage: outboxMessage,
    PHOTO: PHOTO,
    PHOTO_TIMEOUTS_BEFORE_DROP: PHOTO_TIMEOUTS_BEFORE_DROP,
    PHOTO_SEND_TIMEOUT_MS: PHOTO_SEND_TIMEOUT_MS,
    entryToSend: entryToSend,
    PHOTO_B64_MAX: PHOTO_B64_MAX,
    photoSize: photoSize,
    photoCheck: photoCheck,
    sizeLabel: sizeLabel,
    photoNote: photoNote,
    VOLUNTEER_LIMITS: VOLUNTEER_LIMITS,
    PASSWORD_MIN: PASSWORD_MIN,
    oneLine: oneLine,
    validateVolunteer: validateVolunteer,
    volunteerApplyError: volunteerApplyError,
    volunteerCard: volunteerCard,
    decisionMessage: decisionMessage,
    passwordProblem: passwordProblem,
    newPasswordChallenge: newPasswordChallenge,
    newPasswordRequest: newPasswordRequest,
    newPasswordError: newPasswordError,
    VOICE: VOICE,
    voiceLang: voiceLang,
    speechRecognition: speechRecognition,
    splitSentences: splitSentences,
    joinHeard: joinHeard,
    tidySpoken: tidySpoken,
    roomLeft: roomLeft,
    placeSpoken: placeSpoken,
    speechError: speechError,
  };
});
