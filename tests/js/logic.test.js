// Tests for the page logic that does not touch the browser.
// Run with:  node --test tests/js/logic.test.js
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const R = require(path.join(__dirname, '..', '..', 'src', 'web', 'static', 'logic.js'));

const valid = {
  needType: 'medical',
  people: '3',
  vulnerable: true,
  description: '  insulin needed  ',
  contact: ' +91 98765 43210 ',
  lat: '11.0168',
  lon: '76.9558',
};

test('validateSos accepts a good request and cleans it up', () => {
  const r = R.validateSos(valid);
  assert.equal(r.ok, true);
  assert.deepEqual(r.payload, {
    needType: 'medical',
    lat: 11.0168,
    lon: 76.9558,
    peopleCount: 3,
    vulnerable: true,
    description: 'insulin needed',
    contact: '+91 98765 43210',
  });
});

test('validateSos rounds coordinates to 5 decimals', () => {
  const r = R.validateSos({ ...valid, lat: '11.016812345', lon: '76.955801234' });
  assert.equal(r.payload.lat, 11.01681);
  assert.equal(r.payload.lon, 76.9558);
});

test('validateSos needs a need type', () => {
  for (const needType of ['', undefined, 'pizza']) {
    const r = R.validateSos({ ...valid, needType });
    assert.equal(r.ok, false);
    assert.ok(r.errors.needType);
  }
});

test('validateSos people must be a whole number from 1 to 1000', () => {
  for (const people of ['', '0', '-2', '1.5', 'abc', '1001', undefined, null]) {
    const r = R.validateSos({ ...valid, people });
    assert.equal(r.ok, false, `people=${people}`);
    assert.ok(r.errors.people);
  }
  for (const people of ['1', '1000', 7]) {
    assert.equal(R.validateSos({ ...valid, people }).ok, true, `people=${people}`);
  }
});

test('validateSos needs a valid location', () => {
  for (const [lat, lon] of [['', ''], ['11', ''], ['', '76'], ['x', 'y'], ['91', '10'], ['10', '181'], ['-91', '0']]) {
    const r = R.validateSos({ ...valid, lat, lon });
    assert.equal(r.ok, false, `${lat},${lon}`);
    assert.ok(r.errors.location);
  }
  assert.equal(R.validateSos({ ...valid, lat: '-90', lon: '180' }).ok, true);
  assert.equal(R.validateSos({ ...valid, lat: '0', lon: '0' }).ok, true);
});

test('validateSos limits text length', () => {
  assert.ok(R.validateSos({ ...valid, description: 'x'.repeat(501) }).errors.description);
  assert.ok(R.validateSos({ ...valid, contact: '1'.repeat(61) }).errors.contact);
  assert.equal(R.validateSos({ ...valid, description: 'x'.repeat(500) }).ok, true);
});

test('validateSos reports every problem at once', () => {
  const r = R.validateSos({ needType: '', people: '0', lat: '', lon: '' });
  assert.deepEqual(Object.keys(r.errors).sort(), ['location', 'needType', 'people']);
});

test('sortRequests puts the most urgent first and resolved last', () => {
  const items = [
    { requestId: 'a', priorityScore: 40, createdAt: '2026-10-10T10:00:00Z' },
    { requestId: 'b', priorityScore: 90, createdAt: '2026-10-10T10:05:00Z', status: 'RESOLVED' },
    { requestId: 'c', priorityScore: 90, createdAt: '2026-10-10T10:02:00Z' },
    { requestId: 'd', priorityScore: 90, createdAt: '2026-10-10T10:01:00Z' },
    { requestId: 'e', priorityScore: 70, createdAt: '2026-10-10T09:00:00Z' },
  ];
  const copy = JSON.stringify(items);
  assert.deepEqual(R.sortRequests(items).map((i) => i.requestId), ['d', 'c', 'e', 'a', 'b']);
  assert.equal(JSON.stringify(items), copy, 'input must not be changed');
});

test('visibleRequests and summarize', () => {
  const items = [
    { priorityLevel: 'CRITICAL' },
    { priorityLevel: 'HIGH' },
    { priorityLevel: 'high' },
    { priorityLevel: 'LOW' },
    { priorityLevel: 'CRITICAL', status: 'RESOLVED' },
  ];
  assert.equal(R.visibleRequests(items, 'open').length, 4);
  assert.equal(R.visibleRequests(items, 'all').length, 5);
  assert.deepEqual(R.summarize(items), { total: 5, open: 4, waiting: 4, taken: 0, critical: 1, high: 2, resolved: 1 });
  assert.deepEqual(R.summarize([]), { total: 0, open: 0, waiting: 0, taken: 0, critical: 0, high: 0, resolved: 0 });
});

test('taken requests count as open but not as waiting, and sort after the waiting ones', () => {
  const items = [
    { requestId: 'taken-urgent', priorityScore: 95, status: 'ASSIGNED', assignedTo: 'Priya', priorityLevel: 'CRITICAL' },
    { requestId: 'waiting-low', priorityScore: 20, status: 'OPEN', priorityLevel: 'LOW' },
    { requestId: 'done', priorityScore: 99, status: 'RESOLVED', priorityLevel: 'CRITICAL' },
    { requestId: 'waiting-high', priorityScore: 70, status: 'OPEN', priorityLevel: 'HIGH' },
  ];
  assert.deepEqual(R.sortRequests(items).map((i) => i.requestId), ['waiting-high', 'waiting-low', 'taken-urgent', 'done']);
  assert.deepEqual(R.summarize(items), { total: 4, open: 3, waiting: 2, taken: 1, critical: 1, high: 1, resolved: 1 });
  assert.equal(R.visibleRequests(items, 'open').length, 3, 'a taken request is still open work');
});

function fakeJwt(claims) {
  const part = (obj) => Buffer.from(JSON.stringify(obj)).toString('base64url');
  return part({ alg: 'RS256', typ: 'JWT' }) + '.' + part(claims) + '.signature';
}

test('decodeJwt reads the claims, and refuses anything that is not a token', () => {
  const token = fakeJwt({ sub: 'abc', name: 'Priya Nair', 'cognito:groups': ['Responders'], exp: 1900000000 });
  assert.equal(R.decodeJwt(token).sub, 'abc');
  assert.equal(R.decodeJwt(fakeJwt({ name: 'Zoë ✓ 日本' })).name, 'Zoë ✓ 日本', 'accents and other scripts survive');
  for (const bad of ['', 'abc', 'a.b', 'a.b.c', null, undefined, 42, 'x.' + Buffer.from('"just a string"').toString('base64url') + '.y']) {
    assert.equal(R.decodeJwt(bad), null, String(bad));
  }
});

test('parseGroups understands every format API Gateway and Cognito use', () => {
  assert.deepEqual(R.parseGroups('[Responders ControlRoom]'), ['Responders', 'ControlRoom']);
  assert.deepEqual(R.parseGroups('Responders,ControlRoom'), ['Responders', 'ControlRoom']);
  assert.deepEqual(R.parseGroups(['Responders']), ['Responders']);
  assert.deepEqual(R.parseGroups('["ControlRoom"]'), ['ControlRoom']);
  assert.deepEqual(R.parseGroups('[]'), []);
  assert.deepEqual(R.parseGroups(undefined), []);
});

test('displayName uses the name, then the start of the email, and stays short', () => {
  assert.equal(R.displayName({ name: '  Priya \n Nair ', email: 'p@x.org' }), 'Priya Nair');
  assert.equal(R.displayName({ email: 'arjun.k@example.org' }), 'arjun.k');
  assert.equal(R.displayName({}), 'Responder');
  assert.equal(R.displayName({ name: 'N'.repeat(90) }).length, R.RESPONDER_NAME_MAX);
  assert.equal(R.RESPONDER_NAME_MAX, 40, 'must match RESPONDER_NAME_MAX in src/api/app.py');
});

test('sessionUser: only accounts with a role count as signed in', () => {
  const user = (claims) => R.sessionUser({ idToken: fakeJwt(claims) });
  assert.deepEqual(user({ sub: 's1', name: 'Priya', email: 'p@x.org', 'cognito:groups': '[Responders]' }),
    { sub: 's1', name: 'Priya', email: 'p@x.org', controlRoom: false });
  assert.equal(user({ sub: 's2', name: 'Dispatcher', 'cognito:groups': '[ControlRoom]' }).controlRoom, true);
  assert.equal(user({ sub: 's3', 'cognito:groups': '[Guests]' }), null, 'no role');
  assert.equal(user({ sub: 's4' }), null, 'no groups at all');
  assert.equal(user({ name: 'x', 'cognito:groups': '[Responders]' }), null, 'no account id');
  assert.equal(R.sessionUser(null), null);
  assert.equal(R.sessionUser({ idToken: 'garbage' }), null);
  assert.equal(R.roleLabel({ controlRoom: true }), 'Control room');
  assert.equal(R.roleLabel({ controlRoom: false }), 'Responder');
  assert.equal(R.roleLabel(null), 'Responder');
});

test('sessionFromResult and sessionExpiring', () => {
  const now = 1_800_000_000_000;
  const token = fakeJwt({ sub: 'a', exp: now / 1000 + 3600 });
  const session = R.sessionFromResult({ AuthenticationResult: { IdToken: token, RefreshToken: 'r1', ExpiresIn: 3600 } }, null, now);
  assert.deepEqual(session, { idToken: token, refreshToken: 'r1', expiresAt: now + 3600 * 1000 });
  // a refresh answer carries no new refresh token: keep the old one
  const again = R.sessionFromResult({ AuthenticationResult: { IdToken: token } }, session, now);
  assert.equal(again.refreshToken, 'r1');
  assert.equal(R.sessionFromResult({ ChallengeName: 'NEW_PASSWORD_REQUIRED' }, null, now), null);
  assert.equal(R.sessionFromResult(null, null, now), null);
  // expiring: gone, already past, within the margin, or comfortably valid
  assert.equal(R.sessionExpiring(null, now), true);
  assert.equal(R.sessionExpiring({ idToken: 't', expiresAt: now - 1 }, now), true);
  assert.equal(R.sessionExpiring({ idToken: 't', expiresAt: now + 30_000 }, now), true, 'inside the 60 s margin');
  assert.equal(R.sessionExpiring({ idToken: 't', expiresAt: now + 600_000 }, now), false);
});

test('signInError speaks plainly and never says which half was wrong', () => {
  assert.equal(R.signInError('NotAuthorizedException'), 'Wrong email or password.');
  assert.equal(R.signInError('UserNotFoundException'), R.signInError('NotAuthorizedException'),
    'an unknown email must look the same as a wrong password');
  assert.match(R.signInError('TooManyRequestsException'), /Too many/);
  assert.match(R.signInError('NEW_PASSWORD_REQUIRED'), /control room/);
  assert.match(R.signInError('offline'), /connection/);
  assert.match(R.signInError('SomethingNew'), /Try again/);
});

test('claimView says what each card offers this signed-in responder', () => {
  const priya = { sub: 's-priya', controlRoom: false };
  const arjun = { sub: 's-arjun', controlRoom: false };
  const boss = { sub: 's-boss', controlRoom: true };
  const open = { status: 'OPEN' };
  const taken = { status: 'ASSIGNED', assignedTo: 'Priya', assignedSub: 's-priya' };

  assert.deepEqual(R.claimView(open, priya),
    { kind: 'open', label: '', canClaim: true, claimText: "I'll take this", canRelease: false, canResolve: true });
  const mine = R.claimView(taken, priya);
  assert.deepEqual([mine.kind, mine.label, mine.canClaim, mine.canRelease, mine.releaseText], ['mine', 'Taken by you', false, true, 'Release']);

  const other = R.claimView(taken, arjun);
  assert.deepEqual([other.kind, other.label, other.canClaim, other.canRelease], ['other', 'Taken by Priya', false, false]);
  const reassign = R.claimView(taken, boss);
  assert.deepEqual([reassign.kind, reassign.canRelease, reassign.releaseText], ['other', true, 'Reassign']);

  const stale = R.claimView({ ...taken, claimStale: true }, arjun);
  assert.deepEqual([stale.kind, stale.canClaim, stale.claimText], ['stale', true, 'Take over']);
  assert.match(stale.label, /Priya, quiet/);
  assert.equal(R.claimView({ ...taken, claimStale: true }, priya).kind, 'mine', 'my own claim is never "stale" to me');

  // a critical request nobody took, which the system has already emailed about
  const escalated = R.claimView({ status: 'OPEN', escalatedAt: '2026-10-12T10:10:00+00:00' }, priya);
  assert.deepEqual([escalated.kind, escalated.label, escalated.canClaim, escalated.canResolve], ['escalated', 'Escalated, still untaken', true, true]);
  assert.equal(R.claimView({ status: 'OPEN', escalatedAt: '' }, priya).kind, 'open', 'no time, no tag');
  // once somebody takes it, the "escalated" tag gives way to who has it
  assert.equal(R.claimView({ ...taken, escalatedAt: '2026-10-12T10:10:00+00:00' }, priya).label, 'Taken by you');
  assert.equal(R.claimView({ status: 'RESOLVED', escalatedAt: '2026-10-12T10:10:00+00:00' }, priya).kind, 'resolved');

  const done = R.claimView({ status: 'RESOLVED', assignedTo: 'Priya', assignedSub: 's-priya' }, priya);
  assert.deepEqual([done.kind, done.canClaim, done.canRelease, done.canResolve], ['resolved', false, false, false]);

  // the account is what counts, not the name: a namesake does not own it
  const namesake = { sub: 's-other-priya', controlRoom: false };
  assert.equal(R.claimView(taken, namesake).kind, 'other');
  assert.equal(R.claimView(taken, null).kind, 'other', 'nobody signed in: never treated as the owner');
  assert.equal(R.claimView({ status: 'ASSIGNED', assignedTo: 'Old' }, priya).kind, 'other', 'a claim with no account id is never mine');
});

test('conflictMessage tells the loser what happened', () => {
  assert.match(R.conflictMessage({ status: 'ASSIGNED', assignedTo: 'Priya' }), /Priya took it/);
  assert.match(R.conflictMessage({ status: 'RESOLVED' }), /already resolved/);
  assert.match(R.conflictMessage(null), /already took it/);
});

test('trackerCopy tells the person who sent the request where it stands, without naming the responder', () => {
  const sent = R.trackerCopy({ status: 'OPEN', priorityLevel: 'CRITICAL' });
  assert.equal(sent.title, 'Responders can see your request');
  assert.match(sent.detail, /Critical/);
  const taken = R.trackerCopy({ status: 'ASSIGNED', assignedTo: 'Priya', priorityLevel: 'CRITICAL' });
  assert.equal(taken.title, 'A responder has taken your request');
  assert.doesNotMatch(taken.title + taken.detail, /Priya/, "a volunteer's name is not shown to the public");
  assert.match(taken.detail, /112/);
  assert.match(R.trackerCopy({ status: 'RESOLVED' }).title, /resolved/);
});

test('levelInfo and needLabel fall back safely', () => {
  assert.equal(R.levelInfo('critical').label, 'Critical');
  assert.equal(R.levelInfo('nonsense').label, 'Low');
  assert.equal(R.levelInfo(undefined).label, 'Low');
  assert.equal(R.needLabel('MEDICAL'), 'Medical');
  assert.equal(R.needLabel('weird'), 'Other');
  const ranks = ['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'].map((l) => R.levelInfo(l).rank);
  assert.deepEqual(ranks, [1, 2, 3, 4]);
  const radii = ['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'].map((l) => R.levelInfo(l).radius);
  assert.deepEqual([...radii].sort((a, b) => a - b), radii, 'bigger marker for higher priority');
});

test('plural', () => {
  assert.equal(R.plural(1, 'request', 'requests'), '1 request');
  assert.equal(R.plural(0, 'request', 'requests'), '0 requests');
  assert.equal(R.plural(5, 'request', 'requests'), '5 requests');
});

test('timeAgo', () => {
  const now = Date.parse('2026-10-10T12:00:00Z');
  const ago = (s) => R.timeAgo(new Date(now - s * 1000).toISOString(), now);
  assert.equal(ago(5), 'just now');
  assert.equal(ago(60), '1 min ago');
  assert.equal(ago(5 * 60), '5 min ago');
  assert.equal(ago(3 * 3600), '3 h ago');
  assert.equal(ago(50 * 3600), '2 d ago');
  assert.equal(R.timeAgo('not a date', now), '');
  assert.equal(R.timeAgo(new Date(now + 60000).toISOString(), now), 'just now', 'future clock skew');
});

test('healthState', () => {
  assert.equal(R.healthState(null).tone, 'error');
  assert.equal(R.healthState({ queueWaiting: 0, queueInFlight: 0, deadLetterCount: 0 }).tone, 'ok');

  const dead = R.healthState({ queueWaiting: 0, queueInFlight: 0, deadLetterCount: 2 });
  assert.equal(dead.tone, 'warn');
  assert.equal(dead.label, 'Recovering');
  assert.match(dead.detail, /2 requests are safe/);
  assert.match(R.healthState({ deadLetterCount: 1 }).detail, /1 request is safe/);

  // a short queue is normal; only a queue that does not drain is a warning
  const busy = { queueWaiting: 3, queueInFlight: 1, deadLetterCount: 0 };
  assert.equal(R.healthState(busy, { queueStreak: 1 }).tone, 'ok');
  const stuck = R.healthState(busy, { queueStreak: 2 });
  assert.equal(stuck.tone, 'warn');
  assert.equal(stuck.label, 'Processing is delayed');
  assert.match(stuck.detail, /4 requests are waiting/);

  // the dead-letter queue wins over a delayed queue
  assert.equal(R.healthState({ ...busy, deadLetterCount: 1 }, { queueStreak: 5 }).label, 'Recovering');
});

test('telHref only makes links out of real phone numbers', () => {
  assert.equal(R.telHref('+91 98765-43210'), 'tel:+919876543210');
  assert.equal(R.telHref('(0422) 255 0000'), 'tel:04222550000');
  assert.equal(R.telHref('112'), null, 'too short to trust');
  assert.equal(R.telHref('javascript:alert(1)'), null);
  assert.equal(R.telHref('call me'), null);
  assert.equal(R.telHref(''), null);
  assert.equal(R.telHref(undefined), null);
});

test('mapsUrl encodes the coordinates', () => {
  assert.equal(R.mapsUrl(11.0168, 76.9558), 'https://www.google.com/maps?q=11.0168%2C76.9558');
});

// ---------- sending when the signal is bad ----------

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const goodPayload = { needType: 'water', lat: 11.01, lon: 76.95, peopleCount: 4, vulnerable: false, description: 'no water', contact: '' };
const id1 = '3f2b8c1e-7a4d-4e6b-9c0a-1d2e3f4a5b6c';
const id2 = '9a1c5e7b-2d3f-4a6b-8c9d-0e1f2a3b4c5d';

test('newRequestId makes valid, different version-4 UUIDs, in the form the API accepts', () => {
  const seen = new Set();
  for (let i = 0; i < 200; i += 1) {
    const id = R.newRequestId();
    assert.match(id, UUID_V4);
    seen.add(id);
  }
  assert.equal(seen.size, 200);
  // even all-zero or all-one random bytes give a valid id (version and variant bits are forced)
  assert.match(R.newRequestId((b) => b.fill(0)), UUID_V4);
  assert.match(R.newRequestId((b) => b.fill(255)), UUID_V4);
});

test('isRetryable: keep and retry on trouble, never retry a refusal', () => {
  assert.equal(R.isRetryable({ offline: true, status: 0 }), true, 'no connection');
  assert.equal(R.isRetryable({ ok: false, status: 429 }), true, 'system busy');
  assert.equal(R.isRetryable({ ok: false, status: 503 }), true);
  assert.equal(R.isRetryable({ ok: false, status: 500 }), true);
  assert.equal(R.isRetryable({ ok: false, status: 408 }), true);
  assert.equal(R.isRetryable({ ok: false, status: 400 }), false, 'the server will never accept this one');
  assert.equal(R.isRetryable({ ok: false, status: 404 }), false);
  assert.equal(R.isRetryable({ ok: true, status: 202 }), false);
  assert.equal(R.isRetryable(null), false);
});

test('retryDelayMs starts quick, grows, and never exceeds about a minute', () => {
  const mid = [0, 1, 2, 3, 4, 5, 6, 7, 8, 50].map((n) => R.retryDelayMs(n, 0.5));
  assert.deepEqual(mid.slice(0, 3), [3000, 5000, 8000]);
  for (let i = 1; i < mid.length; i += 1) assert.ok(mid[i] >= mid[i - 1], 'never gets shorter');
  assert.equal(mid[mid.length - 1], 60000);
  assert.ok(R.retryDelayMs(99, 1) <= 72000, 'jitter stays within 20 percent');
  assert.ok(R.retryDelayMs(0, 0) >= 2400);
  assert.equal(R.retryDelayMs(-5, 0.5), 3000, 'a bad attempt number does not break it');
});

test('delaySeconds counts waiting time on the phone and never goes negative or over a week', () => {
  assert.equal(R.delaySeconds(1000, 1000), 0);
  assert.equal(R.delaySeconds(0, 20 * 60 * 1000), 1200);
  assert.equal(R.delaySeconds(5000, 1000), 0, 'phone clock went backwards');
  assert.equal(R.delaySeconds(0, 400 * 24 * 3600 * 1000), 7 * 24 * 3600);
});

test('requestBody adds the id and the waiting time to the SOS', () => {
  const body = R.requestBody({ id: id1, payload: goodPayload, queuedAt: 0 }, 90 * 1000);
  assert.deepEqual(body, { ...goodPayload, requestId: id1, delayedSeconds: 90 });
  assert.equal(goodPayload.requestId, undefined, 'the stored payload is not changed');
});

test('parseOutbox keeps good entries and drops damaged, duplicate or stale ones', () => {
  const now = 10 * 24 * 3600 * 1000;
  const fresh = { id: id1, payload: goodPayload, queuedAt: now - 60000 };
  const text = JSON.stringify([
    fresh,
    { ...fresh },                                              // same id twice
    { id: 'not-a-uuid', payload: goodPayload, queuedAt: now }, // bad id
    { id: id2, payload: { ...goodPayload, needType: 'pizza' }, queuedAt: now }, // bad need
    { id: id2, payload: { ...goodPayload, lat: 999 }, queuedAt: now },          // bad location
    { id: id2, payload: goodPayload, queuedAt: now - 8 * 24 * 3600 * 1000 },    // older than a week
    { id: id2, payload: goodPayload },                                          // no time
    null,
    'text',
  ]);
  const kept = R.parseOutbox(text, now);
  assert.equal(kept.length, 1);
  assert.deepEqual(kept[0], fresh);
});

test('parseOutbox survives garbage and cleans odd values', () => {
  assert.deepEqual(R.parseOutbox('{not json'), []);
  assert.deepEqual(R.parseOutbox('{"a":1}'), []);
  assert.deepEqual(R.parseOutbox(null), []);
  assert.deepEqual(R.parseOutbox(''), []);
  const odd = { id: id1, queuedAt: Date.now(), payload: { ...goodPayload, peopleCount: 'many', description: 'x'.repeat(900), contact: 7, vulnerable: 1, extra: 'ignored' } };
  const [entry] = R.parseOutbox(JSON.stringify([odd]));
  assert.equal(entry.payload.peopleCount, 1);
  assert.equal(entry.payload.description.length, 500);
  assert.equal(entry.payload.contact, '');
  assert.equal(entry.payload.vulnerable, true);
  assert.equal('extra' in entry.payload, false);
});

test('parseOutbox keeps at most the limit', () => {
  const many = [];
  for (let i = 0; i < 9; i += 1) many.push({ id: R.newRequestId(), payload: goodPayload, queuedAt: Date.now() });
  assert.equal(R.parseOutbox(JSON.stringify(many)).length, R.OUTBOX_MAX);
});

test('outbox add and remove work on copies and respect the limit', () => {
  let list = [];
  for (let i = 0; i < R.OUTBOX_MAX; i += 1) {
    const added = R.outboxAdd(list, { id: R.newRequestId(), payload: goodPayload, queuedAt: 1 });
    assert.equal(added.ok, true);
    list = added.list;
  }
  const full = R.outboxAdd(list, { id: id1, payload: goodPayload, queuedAt: 1 });
  assert.equal(full.ok, false, 'a full outbox refuses more, and says so');
  assert.equal(full.list.length, R.OUTBOX_MAX);
  const smaller = R.outboxRemove(list, list[0].id);
  assert.equal(smaller.length, R.OUTBOX_MAX - 1);
  assert.equal(list.length, R.OUTBOX_MAX, 'the original list is untouched');
});

test('outboxMessage says what is happening, in the singular and the plural', () => {
  assert.match(R.outboxMessage(1), /^1 SOS is saved on this phone/);
  assert.match(R.outboxMessage(3), /^3 SOS requests are saved on this phone/);
  assert.match(R.outboxMessage(3), /sent automatically/);
});

// ----- becoming a volunteer -----

const goodVolunteer = {
  name: '  Meera   Nair ',
  email: ' Meera.Nair@Example.COM ',
  phone: '+91 98765-43210',
  area: ' Peelamedu,  Coimbatore ',
  note: 'I have a boat.',
  consent: true,
  website: '',
};

test('validateVolunteer accepts a good request and cleans it up', () => {
  const r = R.validateVolunteer(goodVolunteer);
  assert.equal(r.ok, true);
  assert.deepEqual(r.payload, {
    name: 'Meera Nair',
    email: 'meera.nair@example.com',
    phone: '+919876543210',
    area: 'Peelamedu, Coimbatore',
    note: 'I have a boat.',
    consent: true,
    website: '',
  });
});

test('validateVolunteer needs the consent box ticked', () => {
  for (const consent of [false, undefined, 'true', 1]) {
    const r = R.validateVolunteer({ ...goodVolunteer, consent });
    assert.equal(r.ok, false);
    assert.ok(r.errors.consent, 'consent ' + String(consent));
  }
});

test('validateVolunteer names each field that is wrong and nothing else', () => {
  const r = R.validateVolunteer({ name: '', email: 'nope', phone: '12', area: '', note: 'x'.repeat(R.VOLUNTEER_LIMITS.noteMax + 1), consent: true });
  assert.equal(r.ok, false);
  assert.deepEqual(Object.keys(r.errors).sort(), ['area', 'email', 'name', 'note', 'phone']);
  const fine = R.validateVolunteer({ ...goodVolunteer, note: '' });
  assert.equal(fine.ok, true, 'a note is optional');
});

test('validateVolunteer rejects names with no letters and over-long fields', () => {
  assert.ok(R.validateVolunteer({ ...goodVolunteer, name: '1234' }).errors.name);
  assert.ok(R.validateVolunteer({ ...goodVolunteer, name: 'A'.repeat(R.VOLUNTEER_LIMITS.nameMax + 1) }).errors.name);
  assert.ok(R.validateVolunteer({ ...goodVolunteer, area: 'x'.repeat(R.VOLUNTEER_LIMITS.areaMax + 1) }).errors.area);
  assert.ok(R.validateVolunteer({ ...goodVolunteer, email: 'a@b' }).errors.email);
  assert.ok(R.validateVolunteer({ ...goodVolunteer, email: 'a'.repeat(120) + '@example.com' }).errors.email);
});

test('validateVolunteer phone numbers: 7 to 15 digits, spaces and dashes allowed', () => {
  const phone = (value) => R.validateVolunteer({ ...goodVolunteer, phone: value });
  assert.ok(phone('123456').errors.phone, '6 digits is too short');
  assert.equal(phone('1234567').ok, true);
  assert.equal(phone('+123456789012345').ok, true, '15 digits is the most');
  assert.ok(phone('1234567890123456').errors.phone, '16 digits is too many');
  assert.ok(phone('98765 4321x').errors.phone, 'letters are not allowed');
  assert.equal(phone('(0422) 255-0000').ok, true);
});

test('validateVolunteer turns control characters into spaces and keeps the honeypot value', () => {
  const r = R.validateVolunteer({ ...goodVolunteer, name: 'Meera\n\tNair', website: 'http://spam.example' });
  assert.equal(r.ok, true);
  assert.equal(r.payload.name, 'Meera Nair');
  assert.equal(r.payload.website, 'http://spam.example', 'sent as is, so the server can ignore the request');
});

test('volunteerApplyError speaks plainly for each failure', () => {
  assert.match(R.volunteerApplyError({ offline: true }), /Couldn't reach the server/);
  assert.match(R.volunteerApplyError({ status: 0 }), /Couldn't reach the server/);
  assert.equal(R.volunteerApplyError({ status: 400, data: { error: 'phone number looks wrong' } }), 'Phone number looks wrong.');
  assert.match(R.volunteerApplyError({ status: 429, data: {} }), /Too many requests/);
  assert.match(R.volunteerApplyError({ status: 503, data: {} }), /not available right now/);
  assert.equal(R.volunteerApplyError({ status: 503, data: { error: 'Sign-up is closed.' } }), 'Sign-up is closed.');
  assert.match(R.volunteerApplyError({ status: 500, data: {} }), /Couldn't send your request/);
  assert.match(R.volunteerApplyError(undefined), /Couldn't reach the server/);
});

test('volunteerCard tidies one waiting volunteer', () => {
  const now = Date.parse('2026-10-11T12:00:00Z');
  const c = R.volunteerCard({
    volunteerId: 'abc123', name: ' Meera\n Nair', area: 'Peelamedu', email: 'm@example.com',
    phone: '+91 98765 43210', note: '', createdAt: '2026-10-11T10:00:00Z',
  }, now);
  assert.equal(c.id, 'abc123');
  assert.equal(c.name, 'Meera Nair');
  assert.equal(c.phoneHref, 'tel:+919876543210');
  assert.equal(c.applied, '2 h ago');
  assert.equal(R.volunteerCard({}, now).name, 'Unnamed');
  assert.equal(R.volunteerCard({ phone: 'abc' }, now).phoneHref, null);
});

test('decisionMessage tells the control room what happened', () => {
  assert.equal(R.decisionMessage('decline', { ok: true, data: {} }, 'Meera'), 'Meera was declined.');
  assert.equal(R.decisionMessage('approve', { ok: true, data: { temporaryPassword: 'x' } }, 'Meera'), 'Meera was approved.');
  assert.match(R.decisionMessage('approve', { ok: true, data: { existing: true } }, 'Meera'), /already has an account\. Nothing was changed/);
  assert.match(R.decisionMessage('approve', { ok: true, data: {} }, 'Meera'), /already approved/);
  assert.match(R.decisionMessage('approve', { ok: false, status: 409, data: { status: 'APPROVING' } }), /right now/);
  assert.equal(R.decisionMessage('approve', { ok: false, status: 409, data: { status: 'DECLINED' } }), 'This request was already declined.');
  assert.match(R.decisionMessage('decline', { ok: false, status: 404, data: {} }), /gone/);
  assert.match(R.decisionMessage('approve', { offline: true }), /Couldn't reach the server/);
  assert.equal(R.decisionMessage('approve', { ok: false, status: 503, data: { error: 'accounts are off' } }), 'Accounts are off.');
  assert.equal(R.decisionMessage('approve', { ok: true, data: { temporaryPassword: 'x' } }), 'This volunteer was approved.');
});

// ----- choosing a new password -----

test('passwordProblem matches the rule the sign-in pool enforces', () => {
  assert.equal(R.PASSWORD_MIN, 10);
  assert.match(R.passwordProblem('Short1a'), /at least 10/);
  assert.match(R.passwordProblem('alllowercase123'), /capital letter/);
  assert.match(R.passwordProblem('ALLUPPERCASE123'), /small letter/);
  assert.match(R.passwordProblem('NoNumbersHereAtAll'), /number/);
  assert.equal(R.passwordProblem('Goodpass1234'), '');
  assert.equal(R.passwordProblem('Goodpass1234', 'Goodpass1234'), '');
  assert.match(R.passwordProblem('Goodpass1234', 'Goodpass12345'), /different/);
  assert.match(R.passwordProblem(undefined), /at least 10/);
});

test('newPasswordChallenge only recognises the real challenge', () => {
  const ok = { data: { ChallengeName: 'NEW_PASSWORD_REQUIRED', Session: 'sess-1' } };
  assert.deepEqual(R.newPasswordChallenge(ok, 'm@example.com'), { session: 'sess-1', email: 'm@example.com', username: 'm@example.com' });
  const given = { data: { ...ok.data, ChallengeParameters: { USER_ID_FOR_SRP: 'uid-9', USERNAME: 'other' } } };
  assert.equal(R.newPasswordChallenge(given, 'm@example.com').username, 'uid-9', "Cognito's own account name wins");
  const onlyName = { data: { ...ok.data, ChallengeParameters: { USERNAME: 'uid-7' } } };
  assert.equal(R.newPasswordChallenge(onlyName, 'm@example.com').username, 'uid-7');
  assert.equal(R.newPasswordChallenge({ data: { ChallengeName: 'SMS_MFA', Session: 's' } }, 'x'), null);
  assert.equal(R.newPasswordChallenge({ data: { ChallengeName: 'NEW_PASSWORD_REQUIRED' } }, 'x'), null);
  assert.equal(R.newPasswordChallenge({ data: { ChallengeName: 'NEW_PASSWORD_REQUIRED', Session: '' } }, 'x'), null);
  assert.equal(R.newPasswordChallenge({ data: { AuthenticationResult: { IdToken: 't' } } }, 'x'), null);
  assert.equal(R.newPasswordChallenge(null, 'x'), null);
});

test('newPasswordRequest builds exactly what Cognito asks for', () => {
  const req = R.newPasswordRequest('client-1', { session: 'sess-1', email: 'm@example.com', username: 'uid-9' }, 'Goodpass1234');
  assert.deepEqual(req, {
    ChallengeName: 'NEW_PASSWORD_REQUIRED',
    ClientId: 'client-1',
    Session: 'sess-1',
    ChallengeResponses: { USERNAME: 'uid-9', NEW_PASSWORD: 'Goodpass1234' },
  });
  const noName = R.newPasswordRequest('client-1', { session: 'sess-1', email: 'm@example.com' }, 'Goodpass1234');
  assert.equal(noName.ChallengeResponses.USERNAME, 'm@example.com');
});

test('newPasswordError gives a plain sentence for each kind of failure', () => {
  assert.match(R.newPasswordError('InvalidPasswordException'), /not allowed/);
  assert.match(R.newPasswordError('NotAuthorizedException'), /sign in again/);
  assert.match(R.newPasswordError('ExpiredCodeException'), /sign in again/);
  assert.match(R.newPasswordError('InvalidParameterException'), /not allowed/);
  assert.match(R.newPasswordError('LimitExceededException'), /Too many tries/);
  assert.match(R.newPasswordError('TooManyRequestsException'), /Too many tries/);
  assert.match(R.newPasswordError('offline'), /Couldn't reach/);
  assert.match(R.newPasswordError('SomethingNew'), /ask the control room/);
  assert.match(R.newPasswordError(undefined), /ask the control room/);
});

// ----- a photo with the SOS -----

test('photoSize shrinks the longer side and never enlarges', () => {
  assert.deepEqual(R.photoSize(4000, 3000, 1024), { width: 1024, height: 768 });
  assert.deepEqual(R.photoSize(3000, 4000, 1024), { width: 768, height: 1024 }, 'a portrait photo keeps its shape');
  assert.deepEqual(R.photoSize(800, 600, 1024), { width: 800, height: 600 }, 'a small photo is left as it is');
  assert.deepEqual(R.photoSize(1024, 1024, 1024), { width: 1024, height: 1024 });
  assert.deepEqual(R.photoSize(10000, 1, 100), { width: 100, height: 1 }, 'never shrinks a side below one pixel');
});

test('photoSize refuses sizes that cannot be real', () => {
  for (const [w, h] of [[0, 100], [100, 0], [-5, 100], [NaN, 100], [undefined, 5], ['x', 5]]) {
    assert.equal(R.photoSize(w, h, 1024), null, w + 'x' + h);
  }
  assert.equal(R.photoSize(100, 100, 0), null);
});

test('the shrinking steps go from large to small and fit what the server takes', () => {
  const steps = R.PHOTO.steps;
  assert.ok(steps.length >= 4);
  for (let i = 1; i < steps.length; i += 1) {
    const a = steps[i - 1];
    const b = steps[i];
    assert.ok(b.side <= a.side && b.quality <= a.quality, 'step ' + i + ' is not smaller than step ' + (i - 1));
    assert.ok(b.side < a.side || b.quality < a.quality, 'step ' + i + ' repeats step ' + (i - 1));
  }
  assert.ok(steps.every((s) => s.quality > 0 && s.quality < 1 && s.side >= 256 && s.side <= 2048));
  assert.ok(R.PHOTO.maxBytes < R.PHOTO.serverMaxBytes, 'the page aims below the limit the API enforces');
  assert.equal(R.PHOTO_B64_MAX, 163840, 'the text form of 120 KB');
});

test('photoCheck lets photos through and explains why not', () => {
  assert.equal(R.photoCheck({ type: 'image/jpeg', size: 3 * 1024 * 1024 }), '');
  assert.equal(R.photoCheck({ type: 'image/png', size: 10 }), '');
  assert.equal(R.photoCheck({ type: 'image/heic', size: 10 }), '', 'the browser decides whether it can read it');
  assert.match(R.photoCheck(null), /Choose a photo/);
  assert.match(R.photoCheck({ type: 'application/pdf', size: 10 }), /not a photo/);
  assert.match(R.photoCheck({ type: '', size: 10 }), /not a photo/);
  assert.match(R.photoCheck({ type: 'image/jpeg', size: 0 }), /empty/);
  assert.match(R.photoCheck({ type: 'image/jpeg', size: R.PHOTO.maxInputBytes + 1 }), /too large/);
});

test('sizeLabel reads naturally', () => {
  assert.equal(R.sizeLabel(42 * 1024), '42 KB');
  assert.equal(R.sizeLabel(10), '1 KB');
  assert.equal(R.sizeLabel(100 * 1024 + 300), '100 KB');
});

test('photoNote only speaks when the photo was not kept', () => {
  assert.equal(R.photoNote({ ok: true, data: { requestId: 'x', status: 'QUEUED' } }), '');
  assert.equal(R.photoNote({ ok: true, data: { photo: 'attached' } }), '');
  assert.equal(R.photoNote(null), '');
  assert.equal(
    R.photoNote({ ok: true, data: { photo: 'not_attached', photoNote: 'photos are paused for today because many were sent.' } }),
    'Your SOS was sent, but the photo was not attached. Photos are paused for today because many were sent.');
  assert.equal(R.photoNote({ ok: true, data: { photo: 'not_attached' } }), 'Your SOS was sent, but the photo was not attached.');
});

const tinyPhoto = 'QUJDREVGRw==';

test('validateSos carries a photo only when there is one', () => {
  assert.equal('photo' in R.validateSos(valid).payload, false);
  assert.equal('photo' in R.validateSos({ ...valid, photo: '' }).payload, false);
  assert.equal('photo' in R.validateSos({ ...valid, photo: undefined }).payload, false);
  assert.equal(R.validateSos({ ...valid, photo: tinyPhoto }).payload.photo, tinyPhoto);
});

test('validateSos refuses a photo that cannot be real base64 or is too large', () => {
  for (const bad of ['has spaces in it', 'data:image/jpeg;base64,AAAA', 'A'.repeat(R.PHOTO_B64_MAX + 1), '====', 'abc$']) {
    const r = R.validateSos({ ...valid, photo: bad });
    assert.equal(r.ok, false, bad.slice(0, 20));
    assert.ok(r.errors.photo, bad.slice(0, 20));
  }
  assert.equal(R.validateSos({ ...valid, photo: 'A'.repeat(R.PHOTO_B64_MAX) }).ok, true, 'exactly at the limit is fine');
});

test('a bad photo does not hide the other problems', () => {
  const r = R.validateSos({ ...valid, needType: '', photo: 'bad photo' });
  assert.deepEqual(Object.keys(r.errors).sort(), ['needType', 'photo']);
});

test('the outbox keeps a photo with its request and drops a damaged one without losing the request', () => {
  const id = R.newRequestId();
  const withPhoto = JSON.stringify([{ id, queuedAt: Date.now(), payload: { ...goodPayload, photo: tinyPhoto } }]);
  assert.equal(R.parseOutbox(withPhoto)[0].payload.photo, tinyPhoto);
  for (const bad of ['not base64!', 42, ['x'], 'A'.repeat(R.PHOTO_B64_MAX + 1)]) {
    const kept = R.parseOutbox(JSON.stringify([{ id, queuedAt: Date.now(), payload: { ...goodPayload, photo: bad } }]));
    assert.equal(kept.length, 1, 'the request itself stays');
    assert.equal('photo' in kept[0].payload, false, 'the damaged photo does not');
  }
});

test('requestBody sends the photo and the retry details together', () => {
  const entry = { id: R.newRequestId(), queuedAt: 1000, payload: { ...goodPayload, photo: tinyPhoto } };
  const body = R.requestBody(entry, 61000);
  assert.equal(body.photo, tinyPhoto);
  assert.equal(body.requestId, entry.id);
  assert.equal(body.delayedSeconds, 60);
});

test('entryToSend keeps the photo until sending with it has timed out twice, then sends the SOS alone', () => {
  const entry = { id: R.newRequestId(), queuedAt: 1000, payload: { ...goodPayload, photo: tinyPhoto } };
  assert.equal(R.entryToSend(entry), entry, 'no timeouts yet: the very same entry');
  assert.equal(R.entryToSend({ ...entry, photoTimeouts: R.PHOTO_TIMEOUTS_BEFORE_DROP - 1 }).payload.photo, tinyPhoto);
  const dropped = R.entryToSend({ ...entry, photoTimeouts: R.PHOTO_TIMEOUTS_BEFORE_DROP });
  assert.equal('photo' in dropped.payload, false);
  assert.equal(dropped.payload.needType, goodPayload.needType, 'everything else is still sent');
  assert.equal(dropped.id, entry.id, 'same request id, so a retry can still never make a second request');
  assert.equal(entry.payload.photo, tinyPhoto, 'the saved entry is not changed');
});

test('entryToSend leaves an entry without a photo alone, however many timeouts it had', () => {
  const entry = { id: R.newRequestId(), queuedAt: 1000, payload: { ...goodPayload }, photoTimeouts: 9 };
  assert.equal(R.entryToSend(entry), entry);
});

test('the photo upload gets more time than an ordinary call', () => {
  assert.ok(R.PHOTO_SEND_TIMEOUT_MS > 10000 && R.PHOTO_SEND_TIMEOUT_MS <= 30000);
});

// ---------- hotspots: several waiting requests close together ----------

// metres -> degrees of latitude / longitude at a given latitude
const north = (m) => m / 111195;
const east = (m, lat) => m / (111195 * Math.cos((lat * Math.PI) / 180));
const waiting = (id, lat, lon, extra = {}) => ({ requestId: id, status: 'OPEN', lat, lon, priorityLevel: 'HIGH', priorityScore: 70, ...extra });
const BASE = { lat: 11.0168, lon: 76.9558 };

test('distanceM measures straight-line metres', () => {
  assert.equal(R.distanceM(11, 76, 11, 76), 0);
  assert.ok(Math.abs(R.distanceM(11, 76, 12, 76) - 111195) < 50, 'one degree of latitude is about 111 km');
  assert.ok(Math.abs(R.distanceM(11, 76, 11, 77) - 109170) < 200, 'one degree of longitude is shorter at 11 degrees north');
  assert.equal(R.distanceM(11, 76, 11.01, 76.02), R.distanceM(11.01, 76.02, 11, 76), 'the same both ways');
  assert.ok(Math.abs(R.distanceM(11, 76, 11 + north(150), 76) - 150) < 0.5);
});

test('three waiting requests close together make one hotspot', () => {
  const list = [
    waiting('c', BASE.lat, BASE.lon),
    waiting('a', BASE.lat + north(60), BASE.lon),
    waiting('b', BASE.lat, BASE.lon + east(60, BASE.lat)),
  ];
  const found = R.hotspots(list);
  assert.equal(found.length, 1);
  assert.equal(found[0].count, 3);
  assert.deepEqual(found[0].ids, ['a', 'b', 'c'], 'listed in a fixed order');
  assert.equal(found[0].key, 'a|b|c');
  assert.ok(Math.abs(found[0].lat - (BASE.lat + north(20))) < 1e-6, 'the centre is the average position');
  assert.equal(found[0].level, 'HIGH');
});

test('two requests, or none, are not a hotspot', () => {
  assert.deepEqual(R.hotspots([]), []);
  assert.deepEqual(R.hotspots(null), []);
  assert.deepEqual(R.hotspots(undefined), []);
  assert.deepEqual(R.hotspots('nonsense'), []);
  assert.deepEqual(R.hotspots([waiting('a', 11, 76), waiting('b', 11, 76)]), []);
});

test('the limit is 150 m from the centre of the group', () => {
  const centre = waiting('centre', BASE.lat, BASE.lon);
  const inside = (id, dir) => waiting(id, BASE.lat + dir * north(149), BASE.lon);
  const outside = (id, dir) => waiting(id, BASE.lat + dir * north(151), BASE.lon);
  assert.equal(R.hotspots([centre, inside('n', 1), inside('s', -1)]).length, 1, '149 m is inside');
  assert.equal(R.hotspots([centre, inside('n', 1), outside('s', -1)]).length, 0, '151 m is outside');
  assert.equal(R.hotspots([centre, outside('n', 1), outside('s', -1)]).length, 0);
  // so any two members of a hotspot are at most 300 m apart
  const wide = R.hotspots([centre, inside('n', 1), inside('s', -1)])[0];
  assert.equal(wide.count, 3);
});

test('requests at exactly the same place count', () => {
  const found = R.hotspots([waiting('a', 11, 76), waiting('b', 11, 76), waiting('c', 11, 76)]);
  assert.equal(found.length, 1);
  assert.equal(found[0].radiusM, 60, 'a ring is never smaller than 60 m, so it can be seen and tapped');
});

test('only requests nobody has taken count', () => {
  const three = [waiting('a', 11, 76), waiting('b', 11, 76), waiting('c', 11, 76)];
  assert.equal(R.hotspots([...three.slice(0, 2), waiting('c', 11, 76, { status: 'ASSIGNED' })]).length, 0, 'a taken request is not "waiting"');
  assert.equal(R.hotspots([...three.slice(0, 2), waiting('c', 11, 76, { status: 'RESOLVED' })]).length, 0, 'nor is a resolved one');
  const four = R.hotspots([...three, waiting('d', 11, 76, { status: 'ASSIGNED' }), waiting('e', 11, 76, { status: 'RESOLVED' })]);
  assert.equal(four.length, 1);
  assert.deepEqual(four[0].ids, ['a', 'b', 'c']);
});

test('requests with no usable place are ignored, never crash it', () => {
  const bad = [
    waiting('x1', NaN, 76), waiting('x2', 11, undefined), waiting('x3', '11', '76'), waiting('x4', 91, 76),
    waiting('x5', 11, 181), waiting('x6', null, null), waiting('x7', Infinity, 76), { status: 'OPEN', lat: 11, lon: 76 },
    waiting(7, 11, 76), null, undefined, 'text',
  ];
  assert.deepEqual(R.hotspots(bad), []);
  const three = [waiting('a', 11, 76), waiting('b', 11, 76), waiting('c', 11, 76)];
  assert.equal(R.hotspots([...bad, ...three]).length, 1, 'the good ones still group');
});

test('far apart groups are separate hotspots, the biggest first', () => {
  const street = (prefix, n, lat, lon, extra) => Array.from({ length: n }, (_, i) => waiting(prefix + i, lat + north(i * 10), lon, extra));
  const found = R.hotspots([
    ...street('s', 3, 11.0, 76.0),
    ...street('t', 5, 12.0, 77.0),
    ...street('u', 4, 13.0, 78.0),
  ]);
  assert.deepEqual(found.map((h) => h.count), [5, 4, 3]);
  assert.equal(found[0].ids[0], 't0');
});

test('equal-sized hotspots: the more urgent one comes first', () => {
  const trio = (prefix, lat, level) => [0, 1, 2].map((i) => waiting(prefix + i, lat + north(i * 5), 76, { priorityLevel: level }));
  const found = R.hotspots([...trio('m', 11.0, 'MEDIUM'), ...trio('c', 12.0, 'CRITICAL'), ...trio('h', 13.0, 'HIGH')]);
  assert.deepEqual(found.map((h) => h.level), ['CRITICAL', 'HIGH', 'MEDIUM']);
});

test('the ring takes the colour of the most urgent request in it', () => {
  const pos = (i) => BASE.lat + north(i * 20);
  const mixed = [
    waiting('a', pos(0), BASE.lon, { priorityLevel: 'LOW', priorityScore: 20 }),
    waiting('b', pos(1), BASE.lon, { priorityLevel: 'CRITICAL', priorityScore: 86 }),
    waiting('c', pos(2), BASE.lon, { priorityLevel: 'HIGH', priorityScore: 99 }),
  ];
  assert.equal(R.hotspots(mixed)[0].level, 'CRITICAL', 'level beats a higher score in a lower level');
  assert.equal(R.hotspots(mixed.map((m) => ({ ...m, priorityLevel: 'HIGH' })))[0].level, 'HIGH');
  assert.equal(R.hotspots(mixed.map((m) => ({ ...m, priorityLevel: 'strange' })))[0].level, 'LOW', 'an unknown level is treated as low');
});

test('the ring is big enough to hold every request in it', () => {
  const spread = [
    waiting('a', BASE.lat, BASE.lon),
    waiting('b', BASE.lat + north(140), BASE.lon),
    waiting('c', BASE.lat - north(140), BASE.lon),
  ];
  const h = R.hotspots(spread)[0];
  spread.forEach((m) => assert.ok(R.distanceM(h.lat, h.lon, m.lat, m.lon) <= h.radiusM, m.requestId + ' is inside the ring'));
  assert.ok(h.radiusM >= 169 && h.radiusM <= 172, 'about 140 m plus a 30 m margin, got ' + h.radiusM);
  assert.equal(Number.isInteger(h.radiusM), true);
});

// a small repeatable random generator, so a failure can be reproduced
function lcg(seed) {
  let x = seed >>> 0;
  return () => {
    x = (Math.imul(x, 1664525) + 1013904223) >>> 0;
    return x / 4294967296;
  };
}

test('whatever the input: one hotspot per request, at least 3 each, any two within 300 m', () => {
  for (let seed = 1; seed <= 40; seed += 1) {
    const rnd = lcg(seed);
    const items = Array.from({ length: 60 }, (_, i) => waiting('r' + String(i).padStart(3, '0'),
      BASE.lat + north((rnd() - 0.5) * 900), BASE.lon + east((rnd() - 0.5) * 900, BASE.lat),
      { priorityLevel: ['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'][Math.floor(rnd() * 4)], priorityScore: Math.floor(rnd() * 100) }));
    const found = R.hotspots(items);
    const used = new Set();
    found.forEach((h) => {
      assert.ok(h.count >= 3, 'seed ' + seed);
      assert.equal(h.ids.length, h.count);
      h.ids.forEach((id) => {
        assert.ok(!used.has(id), 'seed ' + seed + ': ' + id + ' is in two hotspots');
        used.add(id);
      });
      const members = h.ids.map((id) => items.find((i) => i.requestId === id));
      members.forEach((a) => members.forEach((b) => assert.ok(R.distanceM(a.lat, a.lon, b.lat, b.lon) <= 300.0001, 'seed ' + seed + ': two members are more than 300 m apart')));
      members.forEach((m) => assert.ok(R.distanceM(h.lat, h.lon, m.lat, m.lon) <= h.radiusM, 'seed ' + seed + ': ring too small'));
    });
    // nothing was left out that could have joined: no leftover trio sits within 150 m of one request
    const left = items.filter((i) => !used.has(i.requestId));
    left.forEach((seedItem) => {
      const close = left.filter((o) => R.distanceM(seedItem.lat, seedItem.lon, o.lat, o.lon) <= 150);
      assert.ok(close.length < 3, 'seed ' + seed + ': a hotspot was missed around ' + seedItem.requestId);
    });
    for (let i = 1; i < found.length; i += 1) assert.ok(found[i - 1].count >= found[i].count, 'biggest first');
  }
});

test('the answer does not depend on the order the server listed the requests in', () => {
  const rnd = lcg(99);
  const items = Array.from({ length: 50 }, (_, i) => waiting('r' + String(i).padStart(3, '0'),
    BASE.lat + north((rnd() - 0.5) * 500), BASE.lon + east((rnd() - 0.5) * 500, BASE.lat),
    { priorityLevel: ['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'][Math.floor(rnd() * 4)], priorityScore: Math.floor(rnd() * 100) }));
  const expected = JSON.stringify(R.hotspots(items));
  assert.ok(expected.length > 10, 'this data really does contain hotspots');
  for (let round = 0; round < 10; round += 1) {
    const shuffled = items.slice().sort(() => rnd() - 0.5);
    assert.equal(JSON.stringify(R.hotspots(shuffled)), expected);
  }
});

test('it does not change the list it is given', () => {
  const items = [waiting('a', 11, 76), waiting('b', 11, 76), waiting('c', 11, 76), waiting('d', 11, 76, { status: 'RESOLVED' })];
  const before = JSON.stringify(items);
  R.hotspots(items);
  assert.equal(JSON.stringify(items), before);
});

test('a thousand requests are no problem', () => {
  const rnd = lcg(7);
  const items = Array.from({ length: 1000 }, (_, i) => waiting('r' + i, BASE.lat + (rnd() - 0.5) * 0.5, BASE.lon + (rnd() - 0.5) * 0.5));
  const started = Date.now();
  const found = R.hotspots(items);
  assert.ok(Array.isArray(found));
  assert.ok(Date.now() - started < 3000, 'took ' + (Date.now() - started) + ' ms');
});

test('hotspotText says what the ring means, in plain words', () => {
  assert.equal(R.hotspotText({ count: 5 }), '5 requests waiting within 300 m of each other');
  assert.equal(R.hotspotText({ count: 3 }), '3 requests waiting within 300 m of each other');
});

test('three requests with an unusable place never form a hotspot', () => {
  const trio = (make) => ['a', 'b', 'c'].map((id) => make(id));
  assert.deepEqual(R.hotspots(trio((id) => waiting(id, '11', '76'))), [], 'a place written as text');
  assert.deepEqual(R.hotspots(trio((id) => waiting(id, 95, 76))), [], 'a latitude that does not exist');
  assert.deepEqual(R.hotspots(trio((id) => waiting(id, 11, 200))), [], 'a longitude that does not exist');
  assert.deepEqual(R.hotspots(trio((id) => waiting(id, NaN, NaN))), []);
  assert.deepEqual(R.hotspots(trio((id) => waiting(id, null, null))), []);
  assert.deepEqual(R.hotspots(trio((id) => ({ requestId: id, status: 'OPEN', priorityLevel: 'HIGH' }))), [], 'no place at all');
  assert.deepEqual(R.hotspots([1, 2, 3].map((id) => waiting(id, 11, 76))), [], 'ids that are not text');
});

test('the shortcut that skips far-away pairs never skips a pair that is in range', () => {
  const lat = 11;
  const pairs = [149, 140, 130, 120, 100, 50].map((m) => [waiting('a', lat, 76), waiting('b', lat + north(m), 76)]);
  pairs.forEach(([a, b], i) => {
    const group = R.hotspots([a, b, waiting('c', lat, 76)]);
    assert.equal(group.length, 1, 'a pair ' + [149, 140, 130, 120, 100, 50][i] + ' m apart is in range');
  });
});

test('the biggest group wins, so one street is one hotspot, not a hotspot plus a leftover', () => {
  // A at 0 m, three requests at 100 m, C at 200 m, along one street
  const street = [
    waiting('a', BASE.lat, BASE.lon),
    waiting('b1', BASE.lat + north(100), BASE.lon), waiting('b2', BASE.lat + north(100), BASE.lon), waiting('b3', BASE.lat + north(100), BASE.lon),
    waiting('c', BASE.lat + north(200), BASE.lon),
  ];
  const found = R.hotspots(street);
  assert.equal(found.length, 1);
  assert.equal(found[0].count, 5);
});

test('when two groupings are equally big, the one around the more urgent request wins', () => {
  // four requests 100 m apart along a street: either the first three or the last three can be a hotspot
  const along = (levels) => levels.map((level, i) => waiting('r' + i, BASE.lat + north(i * 100), BASE.lon, { priorityLevel: level, priorityScore: 50 }));
  const first = R.hotspots(along(['LOW', 'CRITICAL', 'LOW', 'LOW']));
  assert.deepEqual(first.map((h) => h.ids), [['r0', 'r1', 'r2']], 'the urgent request is r1, so r0, r1, r2');
  const last = R.hotspots(along(['LOW', 'LOW', 'CRITICAL', 'LOW']));
  assert.deepEqual(last.map((h) => h.ids), [['r1', 'r2', 'r3']], 'the urgent request is r2, so r1, r2, r3');
});

// ----- speaking instead of typing -----

test('tidySpoken adds a capital letter and a full stop to one unpunctuated utterance', () => {
  assert.equal(
    R.tidySpoken('water is at the first floor and my father needs insulin'),
    'Water is at the first floor and my father needs insulin.'
  );
});

test('tidySpoken keeps every sentence (there is no 2-sentence limit)', () => {
  assert.equal(
    R.tidySpoken('water is rising. my father needs insulin! please come fast. we are on the roof'),
    'Water is rising. My father needs insulin! Please come fast. We are on the roof.'
  );
});

test('tidySpoken does not split inside a number like 3.5', () => {
  assert.equal(R.tidySpoken('water is 3.5 metres deep. send a boat'), 'Water is 3.5 metres deep. Send a boat.');
});

test('tidySpoken understands the Hindi full stop', () => {
  assert.equal(R.tidySpoken('पानी बढ़ रहा है। मदद चाहिए। तीसरा वाक्य'), 'पानी बढ़ रहा है। मदद चाहिए। तीसरा वाक्य।');
});

test('tidySpoken tidies spaces and returns nothing for empty input', () => {
  assert.equal(R.tidySpoken('   '), '');
  assert.equal(R.tidySpoken(null), '');
  assert.equal(R.tidySpoken(' ... '), '');
  assert.equal(R.tidySpoken('  help   us\n now  '), 'Help us now.');
});

test('tidySpoken does not leave a dangling comma before the full stop', () => {
  assert.equal(R.tidySpoken('we are on the roof,'), 'We are on the roof.');
});

test('tidySpoken does not shorten a long speech', () => {
  const long = Array.from({ length: 120 }, (_, i) => 'word' + i).join(' ');
  assert.equal(R.tidySpoken(long).split(' ').length, 120);
});

test('joinHeard joins the pieces the recogniser returns', () => {
  assert.equal(R.joinHeard(['water is rising', ' my father needs insulin ']), 'water is rising my father needs insulin');
  assert.equal(R.joinHeard([]), '');
  assert.equal(R.joinHeard(null), '');
  assert.equal(R.joinHeard(['', '  ', null]), '');
});

test('joinHeard does not repeat words when a phone sends each piece as the sentence so far', () => {
  assert.equal(R.joinHeard(['hello', 'hello this is', 'hello this is a test']), 'hello this is a test');
  assert.equal(R.joinHeard(['Hello this', 'hello this is a test', 'and more words']), 'hello this is a test and more words');
});

test('roomLeft says how many characters can still be added', () => {
  assert.equal(R.roomLeft('', 500), 500);
  assert.equal(R.roomLeft('abc', 500), 496); // 3 characters and one space before the new text
  assert.equal(R.roomLeft('abc ', 500), 496);
  assert.equal(R.roomLeft('x'.repeat(500), 500) <= 0, true);
});

test('placeSpoken adds after what was typed, with one space', () => {
  const r = R.placeSpoken('Roof is leaking.', 'Send a boat.', 500);
  assert.equal(r.value, 'Roof is leaking. Send a boat.');
  assert.equal(r.inserted, 'Send a boat.');
  assert.equal(r.shortened, false);
  assert.equal(R.placeSpoken('', 'Send a boat.', 500).value, 'Send a boat.');
  assert.equal(R.placeSpoken('Ends with space ', 'Next.', 500).value, 'Ends with space Next.');
});

test('placeSpoken can be used again and again; each time it adds', () => {
  const one = R.placeSpoken('', 'Water is rising.', 500);
  const two = R.placeSpoken(one.value, 'Send a boat.', 500);
  assert.equal(two.value, 'Water is rising. Send a boat.');
});

test('placeSpoken never goes over the limit and cuts at a whole word', () => {
  const typed = 'x'.repeat(470);
  const r = R.placeSpoken(typed, 'Water is rising fast and we need help now.', 500);
  assert.ok(r.value.length <= 500);
  assert.equal(r.shortened, true);
  assert.ok(r.value.startsWith(typed + ' '));
  assert.ok(!r.inserted.includes('now'), 'cut at a whole word, not mid-word');
  assert.ok(r.inserted.endsWith('.'));
});

test('placeSpoken fills a long speech right up to 500 characters', () => {
  const long = R.tidySpoken(Array.from({ length: 300 }, () => 'water').join(' '));
  const r = R.placeSpoken('', long, 500);
  assert.ok(r.value.length <= 500 && r.value.length >= 495, String(r.value.length));
  assert.equal(r.shortened, true);
});

test('placeSpoken adds nothing rather than half a word when the first word does not fit', () => {
  const typed = 'z'.repeat(495); // room for 4 characters after the space
  const r = R.placeSpoken(typed, 'Water is rising fast.', 500);
  assert.equal(r.value, typed);
  assert.equal(r.inserted, '');
});

test('placeSpoken keeps a word that ends exactly at the limit', () => {
  const typed = 'z'.repeat(490); // space + 9 characters = 500
  const r = R.placeSpoken(typed, 'Waterline rising fast.', 500);
  assert.ok(r.value.length <= 500);
  assert.ok(r.inserted.startsWith('Waterline'));
  assert.equal(r.shortened, true);
});

test('placeSpoken leaves the box alone when it is full', () => {
  const typed = 'y'.repeat(500);
  const r = R.placeSpoken(typed, 'Hello there.', 500);
  assert.equal(r.value, typed);
  assert.equal(r.inserted, '');
});

test('speechRecognition finds the standard or the prefixed recogniser, or null', () => {
  class A {}
  class B {}
  assert.equal(R.speechRecognition({ SpeechRecognition: A }), A);
  assert.equal(R.speechRecognition({ webkitSpeechRecognition: B }), B);
  assert.equal(R.speechRecognition({}), null);
  assert.equal(R.speechRecognition(null), null);
});

test('voiceLang only allows the three languages on the page', () => {
  assert.equal(R.voiceLang('ta-IN'), 'ta-IN');
  assert.equal(R.voiceLang('hi-IN'), 'hi-IN');
  assert.equal(R.voiceLang('fr-FR'), 'en-IN');
  assert.equal(R.voiceLang(undefined), 'en-IN');
});

test('the microphone has a time limit', () => {
  assert.equal(R.VOICE.MAX_LISTEN_MS, 60000);
});

test('speechError gives plain words for each reason', () => {
  assert.match(R.speechError('not-allowed'), /microphone is blocked/);
  assert.match(R.speechError('service-not-allowed'), /microphone is blocked/);
  assert.match(R.speechError('no-speech'), /didn't hear/);
  assert.match(R.speechError('audio-capture'), /No microphone/);
  assert.match(R.speechError('network'), /internet/);
  assert.match(R.speechError('whatever'), /type below/);
});
