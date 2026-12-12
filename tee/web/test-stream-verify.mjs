// node tee/web/test-stream-verify.mjs
// SealedStream.open hands the caller's verification options on to the report verifier. A fake box sends the
// saved chip report as its first frame; each case checks whether the open is refused or gets as far as
// "attested", which is where the real handshake would begin. No network and no boxd.
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { SealedStream } from './sealed-stream.js';
import { sha256, equal } from './snp-verify.js';

const fx = join(dirname(fileURLToPath(import.meta.url)), '..', 'fixtures');
const read = (n) => new Uint8Array(readFileSync(join(fx, n)));
const te = new TextEncoder();
const td = new TextDecoder();
const subtle = globalThis.crypto.subtle;
let failures = 0;
const check = (name, ok, detail = '') => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}${detail ? '  ' + detail : ''}`); if (!ok) failures++; };

let unhandledRejections = 0;
process.on('unhandledRejection', (err) => { unhandledRejections++; console.error('UNHANDLED:', err); });

const report = read('report.bin');
const bindingText = td.decode(read('binding.json'));
const staticKey = Uint8Array.from(atob(JSON.parse(bindingText).sealed_stream.x25519_public_b64), (c) => c.charCodeAt(0));
const certs = { ark: read('amd-genoa-ark.der'), ask: read('amd-genoa-ask.der'), vcek: read('vcek.der') };
const measurement = Array.from(report.slice(0x90, 0xc0), (b) => b.toString(16).padStart(2, '0')).join('');
const enc = (b) => btoa(String.fromCharCode(...b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const rawFrame = (body) => { const out = new Uint8Array(4 + body.length); new DataView(out.buffer).setUint32(0, body.length); out.set(body, 4); return out; };
const frame = (obj) => rawFrame(te.encode(JSON.stringify(obj)));
const decodeJsonFrame = (b) => { const n = new DataView(b.buffer, b.byteOffset).getUint32(0); if (b.length !== 4 + n) throw new Error(`trailing bytes: ${b.length} !== ${4 + n}`); return JSON.parse(td.decode(b.slice(4, 4 + n))); };
const cat = (...parts) => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
};
const defer = () => { let resolve, reject; const promise = new Promise((res, rej) => { resolve = res; reject = rej; }); return { promise, resolve, reject }; };

async function hmac(key, data) {
  const k = await subtle.importKey('raw', key, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  return new Uint8Array(await subtle.sign('HMAC', k, data));
}
async function hkdf2(ck, ikm) {
  const temp = await hmac(ck, ikm);
  const out1 = await hmac(temp, new Uint8Array([1]));
  const out2 = await hmac(temp, cat(out1, new Uint8Array([2])));
  return [out1, out2];
}
function nonce(n) { const iv = new Uint8Array(12); new DataView(iv.buffer).setBigUint64(4, n); return iv; }

// Minimal Noise_NK_25519_AESGCM_SHA256 responder to decrypt message 1 and reply with message 2.
async function noiseResponderHandle(staticPair, staticPub, reportBytes, framedMsg1, replyObj) {
  const msg1Len = new DataView(framedMsg1.buffer, framedMsg1.byteOffset).getUint32(0);
  if (framedMsg1.length !== 4 + msg1Len) throw new Error(`msg1 length mismatch: ${framedMsg1.length} !== ${4 + msg1Len}`);
  const msg1 = framedMsg1.slice(4, 4 + msg1Len);
  const name = te.encode('Noise_NK_25519_AESGCM_SHA256');
  let h = name.length <= 32 ? cat(name, new Uint8Array(32 - name.length)) : await sha256(name);
  let ck = h.slice();
  const mixHash = async (d) => { h = await sha256(cat(h, d)); };
  const mixKey = async (ikm) => { const [nextCk, k] = await hkdf2(ck, ikm); ck = nextCk; return subtle.importKey('raw', k, { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']); };
  const prologue = cat(te.encode('sealed-stream/v1'), await sha256(reportBytes || new Uint8Array(0)));
  await mixHash(prologue);
  await mixHash(staticPub);
  const reBytes = msg1.slice(0, 32);
  const re = await subtle.importKey('raw', reBytes, { name: 'X25519' }, false, []);
  await mixHash(reBytes);
  const dh1 = new Uint8Array(await subtle.deriveBits({ name: 'X25519', public: re }, staticPair.privateKey, 256));
  const k1 = await mixKey(dh1);
  const ct1 = msg1.slice(32);
  const pt1 = new Uint8Array(await subtle.decrypt({ name: 'AES-GCM', iv: nonce(0n), additionalData: h }, k1, ct1));
  await mixHash(ct1);
  const e = await subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const eb = new Uint8Array(await subtle.exportKey('raw', e.publicKey));
  await mixHash(eb);
  const dh2 = new Uint8Array(await subtle.deriveBits({ name: 'X25519', public: re }, e.privateKey, 256));
  const k2 = await mixKey(dh2);
  const ct2 = new Uint8Array(await subtle.encrypt({ name: 'AES-GCM', iv: nonce(0n), additionalData: h }, k2, te.encode(JSON.stringify(replyObj))));
  await mixHash(ct2);
  return { payload: JSON.parse(td.decode(pt1)), msg2Frame: rawFrame(cat(eb, ct2)) };
}

async function tryOpen(verify) {
  const pipe = { onbytes: null, onclose: null, close() { this.onclose?.(); }, ready: Promise.resolve(),
    send() { queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); } };
  let status = null;
  try {
    await SealedStream.open({ pipe, target: 'job', verify: { certs, ...verify }, onstatus: (m) => { if (m.startsWith('attested')) { status = m; pipe.close(); } } });
  } catch (e) {
    return status ? { status } : { error: e.message };
  }
  return { status };
}

let r = await tryOpen({ allowedMeasurements: [measurement] });
check('a listed fingerprint reaches attested, not marked as any build', !!r.status && !/any build/.test(r.status), JSON.stringify(r));

r = await tryOpen({});
check('no list and no waiver: refused', /no fingerprint list/.test(r.error || ''), JSON.stringify(r));

r = await tryOpen({ allowAnyMeasurement: true });
check('the explicit waiver reaches attested and says any build was accepted', /any build accepted/.test(r.status || ''), JSON.stringify(r));

r = await tryOpen({ allowAnyMeasurement: 'yes' });
check('only the value true is a waiver', /no fingerprint list/.test(r.error || ''), JSON.stringify(r));

r = await tryOpen({ allowAnyMeasurement: true, minTcb: { snp: 29 } });
check('a floor the report does not meet: refused', /below the floor/.test(r.error || ''), JSON.stringify(r));

r = await tryOpen({ allowAnyMeasurement: true, minTcb: { bl: 12, tee: 0, snp: 28, ucode: 88 } });
check('a floor the report meets: reaches attested', !!r.status, JSON.stringify(r));

r = await tryOpen({ allowedMeasurements: ['ff'.repeat(48)], allowAnyMeasurement: true });
check('a list that does not match is refused even with the waiver', /not an allowed fingerprint/.test(r.error || ''), JSON.stringify(r));

// Live-observation harness: exposes live sent frames and closeCount so post-release assertions see real state.
function makeHookPipe() {
  const sent = [];
  let closeCount = 0;
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCount++; this.onclose?.(); },
    send(b) {
      sent.push(b);
      if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText })));
      else queueMicrotask(() => this.close());
    },
  };
  return { pipe, sent, getCloseCount: () => closeCount };
}

async function openWithHooks(verify, ticket, { signal, onstatus } = {}) {
  const h = makeHookPipe();
  try {
    await SealedStream.open({ pipe: h.pipe, target: 'vnc', ticket, signal, onstatus, verify: { certs, ...verify } });
    return { sent: h.sent, closeCount: h.getCloseCount(), pipe: h.pipe };
  } catch (e) {
    return { sent: h.sent, closeCount: h.getCloseCount(), pipe: h.pipe, error: e.message };
  }
}
const boxB64 = JSON.parse(bindingText).sealed_stream.x25519_public_b64;

let seen = null;
r = await openWithHooks({ allowedMeasurements: [measurement], checkAttestation: async (a) => { seen = { ...a }; } }, '');
const helloObj = decodeJsonFrame(r.sent[0]);
check('HELLO frame contains exact version payload {v:1}', Object.keys(helloObj).length === 1 && helloObj.v === 1, JSON.stringify(helloObj));
check('checkAttestation sees the presented key, the binding and the certs', seen && seen.box === boxB64 && seen.staticKey.length === 32 && seen.binding?.sealed_stream?.x25519_public_b64 === boxB64 && seen.bindingText === bindingText && !!seen.certs?.vcek && seen.attestation?.ok === true, JSON.stringify({ box: seen?.box }));
check('after checkAttestation passes, NK message 1 goes out', r.sent.length === 2, JSON.stringify({ sent: r.sent.length }));

// Both hooks installed simultaneously: rejecting checkAttestation MUST prevent ticket from ever being called.
let ticketCalls = 0;
r = await openWithHooks(
  { allowedMeasurements: [measurement], checkAttestation: async () => { throw new Error('owner key is not the expected one'); } },
  async () => { ticketCalls++; return 'should-never-be-minted'; },
);
check('checkAttestation that throws refuses before ticket issuance and before NK message 1', /owner key is not the expected one/.test(r.error || '') && ticketCalls === 0 && r.sent.length === 1 && r.closeCount === 1 && r.pipe.onbytes === null, JSON.stringify({ ticketCalls, sent: r.sent.length, closeCount: r.closeCount, error: r.error }));

// Deferred-promise ordering: only HELLO (sent.length === 1) goes out while either checkAttestation or ticket is pending.
{
  const h = makeHookPipe();
  const attEntered = defer(), attGate = defer(), ticketEntered = defer(), ticketGate = defer();
  let tCalls = 0;
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc',
    verify: {
      certs, allowedMeasurements: [measurement],
      checkAttestation: async () => { attEntered.resolve(); await attGate.promise; },
    },
    ticket: async (a) => { tCalls++; ticketEntered.resolve(); await ticketGate.promise; return 'minted-' + a.box; },
  }).catch((e) => ({ error: e.message }));
  await attEntered.promise;
  check('while checkAttestation is pending, only HELLO has been sent and ticket has not run', h.sent.length === 1 && tCalls === 0, JSON.stringify({ sent: h.sent.length, tCalls }));
  attGate.resolve();
  await ticketEntered.promise;
  check('while ticket hook is pending, still only HELLO has been sent', h.sent.length === 1 && tCalls === 1, JSON.stringify({ sent: h.sent.length, tCalls }));
  ticketGate.resolve();
  await openP;
  check('after both hooks resolve, NK message 1 is sent', h.sent.length === 2, JSON.stringify({ sent: h.sent.length }));
}

r = await openWithHooks({ allowedMeasurements: [measurement] }, async () => 42);
check('a ticket function that returns no string is refused before message 1', /ticket must be a string/.test(r.error || '') && r.sent.length === 1, JSON.stringify({ sent: r.sent.length, error: r.error }));

r = await openWithHooks({ allowedMeasurements: [measurement] }, async () => { throw new Error('grant mint denied'); });
check('a ticket function that rejects refuses before message 1', /grant mint denied/.test(r.error || '') && r.sent.length === 1, JSON.stringify({ sent: r.sent.length, error: r.error }));

let attCallsOnBadFp = 0;
let ticketCallsOnBadFp = 0;
r = await openWithHooks(
  { allowedMeasurements: ['ff'.repeat(48)], checkAttestation: async () => { attCallsOnBadFp++; } },
  async () => { ticketCallsOnBadFp++; return 'x'; },
);
check('failed verification skips both checkAttestation and ticket before message 1', attCallsOnBadFp === 0 && ticketCallsOnBadFp === 0 && r.sent.length === 1 && /not an allowed fingerprint/.test(r.error || ''), JSON.stringify({ attCallsOnBadFp, ticketCallsOnBadFp, sent: r.sent.length, error: r.error }));

// End-to-end Noise_NK responder: verifies exact decrypted target & minted ticket inside message 1,
// verifies callback mutation isolation, AND verifies returned stream state remains intact.
{
  const staticPair = await subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const testPub = new Uint8Array(await subtle.exportKey('raw', staticPair.publicKey));
  const testBoxB64 = btoa(String.fromCharCode(...testPub));
  const expectedTicket = 'grant-for-' + testBoxB64;
  let decodedMsg1 = null;
  let ticketSawIntactKey = false;
  let sentCount = 0;
  const pipe = {
    onbytes: null, onclose: null, close() { this.onclose?.(); }, ready: Promise.resolve(),
    send(b) {
      sentCount++;
      if (sentCount === 1) {
        queueMicrotask(() => this.onbytes?.(frame({ static: enc(testPub) })));
      } else if (sentCount === 2) {
        noiseResponderHandle(staticPair, testPub, null, b, { ok: true })
          .then(({ payload, msg2Frame }) => { decodedMsg1 = payload; this.onbytes?.(msg2Frame); })
          .catch(() => this.close());
      }
    },
  };
  const stream = await SealedStream.open({
    pipe, target: 'vnc',
    verify: {
      allowDev: true,
      checkAttestation: async (a) => { a.staticKey.fill(0); a.attestation.dev = false; },
    },
    ticket: async (a) => {
      ticketSawIntactKey = equal(a.staticKey, testPub) && a.box === testBoxB64 && a.attestation.dev === true;
      a.staticKey.fill(0xff);
      a.attestation.dev = false;
      return expectedTicket;
    },
  });
  const intactSession = stream.attestation?.dev === true && stream.target === 'vnc' && !stream.closed;
  stream.close();
  check('NK message 1 decrypts with exact minted ticket/target and session state stays intact after mutation',
    ticketSawIntactKey && intactSession && decodedMsg1?.target === 'vnc' && decodedMsg1?.ticket === expectedTicket,
    JSON.stringify({ ticketSawIntactKey, intactSession, decodedMsg1 }));
}

// Verified SNP report + binding + certs + staticKey immutability across callbacks:
{
  const origDigest = subtle.digest.bind(subtle);
  const origEncrypt = subtle.encrypt.bind(subtle);
  const digestInputs = [];
  const encryptedPlaintexts = [];
  const expectedReportHash = await sha256(report);
  const name = te.encode('Noise_NK_25519_AESGCM_SHA256');
  const h0 = name.length <= 32 ? cat(name, new Uint8Array(32 - name.length)) : await sha256(name);
  const expectedPrologueMix = cat(h0, te.encode('sealed-stream/v1'), expectedReportHash);
  const h1 = await sha256(expectedPrologueMix);
  const expectedRsMix = cat(h1, staticKey);
  const vcekCopy = certs.vcek.slice();
  let ticketSawIntact = false;
  subtle.digest = async (alg, data) => {
    digestInputs.push(new Uint8Array(data instanceof ArrayBuffer ? data : data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)));
    return origDigest(alg, data);
  };
  subtle.encrypt = async (alg, key, data) => {
    encryptedPlaintexts.push(new Uint8Array(data instanceof ArrayBuffer ? data : data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)));
    return origEncrypt(alg, key, data);
  };
  try {
    r = await openWithHooks(
      {
        allowedMeasurements: [measurement],
        checkAttestation: async (a) => {
          a.staticKey.fill(0);
          a.report.fill(0);
          a.certs.vcek.fill(0);
          a.binding.sealed_stream.x25519_public_b64 = 'tampered';
          a.attestation.ok = false;
        },
      },
      async (a) => {
        ticketSawIntact = equal(a.staticKey, staticKey)
          && a.binding?.sealed_stream?.x25519_public_b64 === boxB64
          && a.attestation?.ok === true;
        a.staticKey.fill(0xaa);
        a.binding.sealed_stream.x25519_public_b64 = 'tampered-2';
        return 'grant-for-' + a.box;
      },
    );
  } finally {
    subtle.digest = origDigest;
    subtle.encrypt = origEncrypt;
  }
  const sawOriginalPrologue = digestInputs.some((buf) => equal(buf, expectedPrologueMix));
  const sawOriginalRs = digestInputs.some((buf) => equal(buf, expectedRsMix));
  const callerCertIntact = equal(certs.vcek, vcekCopy);
  const snpMsg1Plaintext = encryptedPlaintexts.length ? JSON.parse(td.decode(encryptedPlaintexts[0])) : null;
  const snpTicketOk = snpMsg1Plaintext?.target === 'vnc' && snpMsg1Plaintext?.ticket === 'grant-for-' + boxB64;
  check('verified SNP report path encrypts exact minted ticket/target and keeps report, staticKey, certs, binding immutable',
    ticketSawIntact && callerCertIntact && sawOriginalPrologue && sawOriginalRs && snpTicketOk && r.sent.length === 2,
    JSON.stringify({ ticketSawIntact, callerCertIntact, sawOriginalPrologue, sawOriginalRs, snpMsg1Plaintext, sent: r.sent.length }));
}

// Pre-aborted AbortSignal: nothing sent (not even HELLO), neither hook called, pipe closed once.
{
  const ac = new AbortController();
  ac.abort(new Error('pre-aborted'));
  let attCalls = 0, tCalls = 0;
  const h = makeHookPipe();
  let err = null;
  try {
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', signal: ac.signal,
      verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { attCalls++; } },
      ticket: async () => { tCalls++; return 'never'; },
    });
  } catch (e) { err = e.message; }
  check('pre-aborted signal sends nothing, skips all hooks, and closes pipe once',
    /pre-aborted/.test(err || '') && h.sent.length === 0 && attCalls === 0 && tCalls === 0 && h.getCloseCount() === 1,
    JSON.stringify({ err, sent: h.sent.length, attCalls, tCalls, closeCount: h.getCloseCount() }));
}

// Cancellation during fetchVcek: stops before checkAttestation, ticket, and NK message 1.
{
  const ac = new AbortController();
  const entered = defer(), gate = defer(), done = defer();
  let attCalls = 0, tCalls = 0;
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: {
      certs: { ark: certs.ark, ask: certs.ask },
      allowedMeasurements: [measurement],
      fetchVcek: async () => { entered.resolve(); await gate.promise; done.resolve(); return certs.vcek; },
      checkAttestation: async () => { attCalls++; },
    },
    ticket: async () => { tCalls++; return 'never'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  ac.abort(new Error('cancelled-in-fetch'));
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((res2) => setTimeout(res2, 20));
  check('aborting during fetchVcek skips attestation/ticket hooks and blocks NK message 1 after release',
    /cancelled-in-fetch/.test(res.error || '') && attCalls === 0 && tCalls === 0 && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ res, attCalls, tCalls, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Cancellation while checkAttestation is pending: check LIVE counters after releasing deferred continuation!
{
  const ac = new AbortController();
  const entered = defer(), gate = defer(), done = defer();
  let tCalls = 0;
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { entered.resolve(); await gate.promise; done.resolve(); } },
    ticket: async () => { tCalls++; return 'never'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  ac.abort(new Error('cancelled-in-attest'));
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((res2) => setTimeout(res2, 20));
  check('aborting during checkAttestation closes pipe once, skips ticket, and blocks NK message 1 even after release',
    /cancelled-in-attest/.test(res.error || '') && tCalls === 0 && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ res, tCalls, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Cancellation while ticket is pending (including late rejection): check LIVE counters after release!
{
  const ac = new AbortController();
  const entered = defer(), gate = defer(), done = defer();
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: { certs, allowedMeasurements: [measurement] },
    ticket: async () => { entered.resolve(); await gate.promise; done.resolve(); throw new Error('late-ticket-error'); },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  ac.abort(new Error('cancelled-in-ticket'));
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((res2) => setTimeout(res2, 20));
  check('aborting during ticket blocks NK message 1 after release and absorbs late rejection',
    /cancelled-in-ticket/.test(res.error || '') && h.sent.length === 1 && h.getCloseCount() === 1 && unhandledRejections === 0,
    JSON.stringify({ res, liveSent: h.sent.length, closeCount: h.getCloseCount(), unhandledRejections }));
}

// Reentrant cancellation from onstatus('attested ...') (when no checkAttestation is set): ticket MUST NOT start!
{
  const ac = new AbortController();
  let tCalls = 0;
  const h = makeHookPipe();
  let err = null;
  try {
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', signal: ac.signal,
      verify: { certs, allowedMeasurements: [measurement] },
      onstatus: (m) => { if (m.startsWith('attested')) ac.abort(new Error('reentrant-abort-before-ticket')); },
      ticket: async () => { tCalls++; return 'should-not-start'; },
    });
  } catch (e) { err = e.message; }
  check('reentrant abort before ticket prevents ticket callback from ever starting',
    /reentrant-abort-before-ticket/.test(err || '') && tCalls === 0 && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ err, tCalls, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Queued abort before deferred callback entry: abort scheduled on microtask before fn runs -> 0 invocations!
{
  const ac = new AbortController();
  let attCalls = 0, tCalls = 0;
  const h = makeHookPipe();
  let err = null;
  try {
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', signal: ac.signal,
      onstatus: (m) => {
        // Schedule abort after runWithAbort has queued its microtask continuation (via Promise.resolve().then)
        if (m === 'checking attestation') queueMicrotask(() => ac.abort(new Error('queued-before-entry')));
      },
      verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { attCalls++; } },
      ticket: async () => { tCalls++; return 'never'; },
    });
  } catch (e) { err = e.message; }
  await new Promise((r2) => setTimeout(r2, 20));
  check('abort firing while hook dispatch is queued prevents hook entry, closes once, and sends no extra frames',
    /queued-before-entry/.test(err || '') && attCalls === 0 && tCalls === 0 && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ err, attCalls, tCalls, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Helper for full Noise_NK responder handshakes (B2 & B3 finalization tests)
async function makeResponderPipe() {
  const staticPair = await subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const testPub = new Uint8Array(await subtle.exportKey('raw', staticPair.publicKey));
  let sentCount = 0, closeCount = 0;
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCount++; this.onclose?.(); },
    send(b) {
      sentCount++;
      if (sentCount === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(testPub) })));
      else if (sentCount === 2) {
        noiseResponderHandle(staticPair, testPub, null, b, { ok: true })
          .then(({ msg2Frame }) => this.onbytes?.(msg2Frame))
          .catch(() => this.close());
      }
    },
  };
  return { pipe, getCloseCount: () => closeCount };
}

// B2: Throwing from final onstatus("open vnc") rejects open(), closes pipe once, and detaches pipe handlers.
{
  const h = await makeResponderPipe();
  let err = null;
  try {
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', verify: { allowDev: true },
      onstatus: (m) => { if (m === 'open vnc') throw new Error('status-boom'); },
    });
  } catch (e) { err = e.message; }
  check('throwing in final open status callback rejects open, closes pipe once, and detaches handlers',
    /status-boom/.test(err || '') && h.getCloseCount() === 1 && h.pipe.onbytes === null && h.pipe.onclose === null,
    JSON.stringify({ err, closeCount: h.getCloseCount(), onbytes: h.pipe.onbytes, onclose: h.pipe.onclose }));
}

// B3a: Aborting inside final onstatus("open vnc") rejects open() and closes pipe once.
{
  const ac = new AbortController();
  const h = await makeResponderPipe();
  let err = null;
  try {
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', signal: ac.signal, verify: { allowDev: true },
      onstatus: (m) => { if (m === 'open vnc') ac.abort(new Error('abort-in-final-status')); },
    });
  } catch (e) { err = e.message; }
  check('aborting in final open status callback rejects open and closes pipe once',
    /abort-in-final-status/.test(err || '') && h.getCloseCount() === 1 && h.pipe.onbytes === null && h.pipe.onclose === null,
    JSON.stringify({ err, closeCount: h.getCloseCount() }));
}

// B3b: Aborting AFTER open() resolves leaves the established stream open and unaffected.
{
  const ac = new AbortController();
  const h = await makeResponderPipe();
  const stream = await SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal, verify: { allowDev: true },
  });
  ac.abort(new Error('post-open-abort'));
  await new Promise((r2) => setTimeout(r2, 10));
  const stillLive = !stream.closed && h.getCloseCount() === 0;
  stream.close();
  check('aborting after open() resolves leaves established stream unaffected',
    stillLive && h.getCloseCount() === 1,
    JSON.stringify({ stillLive, closeCount: h.getCloseCount() }));
}

// Transport pipe closure during fetchVcek, checkAttestation, and ticket terminates open immediately
// without calling subsequent hooks, sending NK msg 1, or calling pipe.close() again after observed close.
{
  const entered = defer(), gate = defer(), done = defer();
  let attCalls = 0, tCalls = 0, closeCalls = 0;
  const sent = [];
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCalls++; this.onclose?.(); },
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); },
  };
  const openP = SealedStream.open({
    pipe, target: 'vnc',
    verify: {
      certs: { ark: certs.ark, ask: certs.ask }, allowedMeasurements: [measurement],
      fetchVcek: async () => { entered.resolve(); await gate.promise; done.resolve(); return certs.vcek; },
      checkAttestation: async () => { attCalls++; },
    },
    ticket: async () => { tCalls++; return 'never'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  pipe.onclose?.(); // Observed transport closure (no pipe.close() call from client!)
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((r2) => setTimeout(r2, 20));
  check('transport close during fetchVcek terminates open, skips hooks, sends no msg 1, and never calls pipe.close()',
    /pipe closed/.test(res.error || '') && attCalls === 0 && tCalls === 0 && sent.length === 1 && closeCalls === 0 && pipe.onbytes === null && pipe.onclose === null,
    JSON.stringify({ res, attCalls, tCalls, liveSent: sent.length, closeCalls }));
}
{
  const entered = defer(), gate = defer(), done = defer();
  let tCalls = 0, closeCalls = 0;
  const sent = [];
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCalls++; this.onclose?.(); },
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); },
  };
  const openP = SealedStream.open({
    pipe, target: 'vnc',
    verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { entered.resolve(); await gate.promise; done.resolve(); } },
    ticket: async () => { tCalls++; return 'never'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  pipe.onclose?.();
  // Assert bounded settlement WHILE checkAttestation is still blocked on gate!
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((r2) => setTimeout(r2, 20));
  check('transport close during checkAttestation settles open while blocked, skips ticket, sends no msg 1, and never calls pipe.close()',
    /pipe closed/.test(res.error || '') && tCalls === 0 && sent.length === 1 && closeCalls === 0 && pipe.onbytes === null && pipe.onclose === null,
    JSON.stringify({ res, tCalls, liveSent: sent.length, closeCalls }));
}
{
  const entered = defer(), gate = defer(), done = defer();
  let closeCalls = 0;
  const sent = [];
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCalls++; this.onclose?.(); },
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); },
  };
  const openP = SealedStream.open({
    pipe, target: 'vnc',
    verify: { certs, allowedMeasurements: [measurement] },
    ticket: async () => { entered.resolve(); await gate.promise; done.resolve(); return 'late-grant'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  pipe.onclose?.();
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((r2) => setTimeout(r2, 20));
  check('transport close during ticket terminates open, blocks msg 1 after release, and never calls pipe.close()',
    /pipe closed/.test(res.error || '') && sent.length === 1 && closeCalls === 0 && pipe.onbytes === null && pipe.onclose === null,
    JSON.stringify({ res, liveSent: sent.length, closeCalls }));
}

// B1a: Earlier listener calling stopImmediatePropagation() on caller signal cannot suppress cancellation.
{
  const ac = new AbortController();
  ac.signal.addEventListener('abort', (e) => e.stopImmediatePropagation());
  const entered = defer(), gate = defer(), done = defer();
  let tCalls = 0;
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { entered.resolve(); await gate.promise; done.resolve(); } },
    ticket: async () => { tCalls++; return 'never'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  ac.abort(new Error('suppressed-caller-abort'));
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((r2) => setTimeout(r2, 20));
  check('stopImmediatePropagation on caller signal still cancels open, skips ticket, and blocks msg 1',
    /suppressed-caller-abort/.test(res.error || '') && tCalls === 0 && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ res, tCalls, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// B1b: Hook calling stopImmediatePropagation() on its cooperative hookSignal cannot block open() settlement.
{
  const entered = defer(), neverResolves = defer();
  let closeCalls = 0;
  const sent = [];
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { closeCalls++; this.onclose?.(); },
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); },
  };
  const openP = SealedStream.open({
    pipe, target: 'vnc',
    verify: {
      certs, allowedMeasurements: [measurement],
      checkAttestation: async ({ signal: hookSig }) => {
        hookSig?.addEventListener('abort', (e) => e.stopImmediatePropagation());
      },
    },
    ticket: async () => { entered.resolve(); return neverResolves.promise; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  pipe.onclose?.();
  const res = await openP;
  check('stopImmediatePropagation on hook signal cannot prevent private settlement on transport close',
    /pipe closed/.test(res.error || '') && sent.length === 1 && closeCalls === 0,
    JSON.stringify({ res, liveSent: sent.length, closeCalls }));
}

// B2: Abort while writeMessage1 subtle.generateKey is deliberately unresolved settles open() boundedly and blocks msg 1!
{
  const ac = new AbortController();
  const h = makeHookPipe();
  const genEntered = defer(), genGate = defer();
  const origGen = subtle.generateKey.bind(subtle);
  subtle.generateKey = async (...args) => {
    genEntered.resolve();
    await genGate.promise;
    return origGen(...args);
  };
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: { certs, allowedMeasurements: [measurement] },
    ticket: async (a) => 'grant-for-' + a.box,
  }).catch((e) => ({ error: e.message }));
  let res;
  try {
    await genEntered.promise;
    ac.abort(new Error('abort-during-writeMessage1'));
    // Must settle boundedly BEFORE genGate resolves!
    res = await openP;
  } finally {
    genGate.resolve();
    subtle.generateKey = origGen;
  }
  await new Promise((r2) => setTimeout(r2, 20));
  check('aborting while writeMessage1 is unresolved settles open immediately and blocks NK message 1',
    /abort-during-writeMessage1/.test(res?.error || '') && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ res, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Runtime without AbortSignal.any() must fail closed before HELLO with pipe cleanup when signal is supplied.
{
  const origAny = AbortSignal.any;
  const ac = new AbortController();
  let attCalls = 0, tCalls = 0;
  const h = makeHookPipe();
  let err = null;
  try {
    Object.defineProperty(AbortSignal, 'any', { value: undefined, configurable: true, writable: true });
    await SealedStream.open({
      pipe: h.pipe, target: 'vnc', signal: ac.signal,
      verify: { certs, allowedMeasurements: [measurement], checkAttestation: async () => { attCalls++; } },
      ticket: async () => { tCalls++; return 'never'; },
    });
  } catch (e) {
    err = e.message;
  } finally {
    Object.defineProperty(AbortSignal, 'any', { value: origAny, configurable: true, writable: true });
  }
  check('missing AbortSignal.any fails closed before HELLO with cleanup when signal is supplied',
    /AbortSignal\.any is required/.test(err || '') && h.sent.length === 0 && attCalls === 0 && tCalls === 0 && h.getCloseCount() === 1,
    JSON.stringify({ err, sent: h.sent.length, attCalls, tCalls, closeCount: h.getCloseCount() }));
}

// Fatal framing error (frame too large) during pending ticket terminates open immediately and blocks NK msg 1!
{
  const entered = defer(), gate = defer(), done = defer();
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc',
    verify: { certs, allowedMeasurements: [measurement] },
    ticket: async () => { entered.resolve(); await gate.promise; done.resolve(); return 'late-grant'; },
  }).catch((e) => ({ error: e.message }));
  await entered.promise;
  // Deliver an oversized 4-byte length header (> 1 MiB) while ticket is pending
  const oversized = new Uint8Array(4);
  new DataView(oversized.buffer).setUint32(0, (1 << 20) + 1);
  h.pipe.onbytes?.(oversized);
  const res = await openP;
  gate.resolve();
  await done.promise;
  await new Promise((r2) => setTimeout(r2, 20));
  check('fatal framing error during ticket settles open immediately and prevents NK message 1 after release',
    /frame too large/.test(res.error || '') && h.sent.length === 1 && h.getCloseCount() === 1,
    JSON.stringify({ res, liveSent: h.sent.length, closeCount: h.getCloseCount() }));
}

// Cooperative hookSignal delivery & abort reason propagation across fetchVcek, checkAttestation, and ticket!
{
  const ac = new AbortController();
  const signalsSeen = { fetch: null, attest: null, ticket: null };
  const ticketEntered = defer(), ticketGate = defer();
  const h = makeHookPipe();
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal,
    verify: {
      certs: { ark: certs.ark, ask: certs.ask }, allowedMeasurements: [measurement],
      fetchVcek: async (_url, opts) => { signalsSeen.fetch = { sig: opts?.signal, wasAborted: opts?.signal?.aborted }; return certs.vcek; },
      checkAttestation: async ({ signal: hs }) => { signalsSeen.attest = { sig: hs, wasAborted: hs?.aborted }; },
    },
    ticket: async ({ signal: hs }) => {
      signalsSeen.ticket = { sig: hs, wasAborted: hs?.aborted };
      ticketEntered.resolve();
      await ticketGate.promise;
      return 'never';
    },
  }).catch((e) => ({ error: e.message }));
  await ticketEntered.promise;
  const reason = new Error('coop-cancel-reason');
  ac.abort(reason);
  await openP;
  ticketGate.resolve();
  const allLiveOnEntry = signalsSeen.fetch?.sig instanceof AbortSignal && !signalsSeen.fetch.wasAborted
    && signalsSeen.attest?.sig instanceof AbortSignal && !signalsSeen.attest.wasAborted
    && signalsSeen.ticket?.sig instanceof AbortSignal && !signalsSeen.ticket.wasAborted;
  const allAbortedWithReason = [signalsSeen.fetch.sig, signalsSeen.attest.sig, signalsSeen.ticket.sig].every((sig) => sig.aborted && sig.reason === reason);
  check('cooperative hookSignal is delivered live to all three hooks and aborts with caller reason',
    allLiveOnEntry && allAbortedWithReason,
    JSON.stringify({ allLiveOnEntry, allAbortedWithReason, reasonMsg: signalsSeen.ticket?.sig?.reason?.message }));
}

// B1a: Cancellation during unresolved readMessage2 settles open() boundedly, prevents session, and absorbs late rejection!
{
  const ac = new AbortController();
  const h = await makeResponderPipe();
  const decEntered = defer(), decGate = defer();
  const origDecrypt = subtle.decrypt.bind(subtle);
  let decCalls = 0;
  subtle.decrypt = async (...args) => {
    if (++decCalls === 2) {
      decEntered.resolve();
      await decGate.promise;
      throw new Error('late-msg2-decrypt-failure');
    }
    return origDecrypt(...args);
  };
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal, verify: { allowDev: true },
  }).then(() => ({ ok: true })).catch((e) => ({ error: e.message }));
  let res;
  try {
    await decEntered.promise;
    ac.abort(new Error('abort-during-readMessage2'));
    // Must settle immediately BEFORE decGate resolves!
    res = await openP;
  } finally {
    decGate.resolve();
    subtle.decrypt = origDecrypt;
  }
  await new Promise((r2) => setTimeout(r2, 20));
  check('aborting while readMessage2 is unresolved settles open immediately without unhandled rejection',
    /abort-during-readMessage2/.test(res?.error || '') && !res?.ok && h.getCloseCount() === 1 && unhandledRejections === 0,
    JSON.stringify({ res, closeCount: h.getCloseCount(), unhandledRejections }));
}

// B1b: Authenticated guest refusal {ok:false} in msg 2 followed immediately by pipe.onclose() preserves refusal error!
{
  const staticPair = await subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
  const testPub = new Uint8Array(await subtle.exportKey('raw', staticPair.publicKey));
  let sentCount = 0;
  const pipe = {
    onbytes: null, onclose: null, ready: Promise.resolve(),
    close() { this.onclose?.(); },
    send(b) {
      sentCount++;
      if (sentCount === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(testPub) })));
      else if (sentCount === 2) {
        noiseResponderHandle(staticPair, testPub, null, b, { ok: false, error: 'grant refused by guest' })
          .then(({ msg2Frame }) => {
            this.onbytes?.(msg2Frame);
            this.onclose?.(); // Immediate peer close right after sending refusal msg 2!
          });
      }
    },
  };
  let err = null;
  try {
    await SealedStream.open({ pipe, target: 'vnc', verify: { allowDev: true } });
  } catch (e) { err = e.message; }
  check('authenticated guest refusal in msg 2 is preserved even when peer closes immediately',
    /box refused: grant refused by guest/.test(err || ''),
    JSON.stringify({ err }));
}


// B1c: Successful late completion of readMessage2 after caller abort cannot establish a session!
{
  const ac = new AbortController();
  const h = await makeResponderPipe();
  const decEntered = defer(), decGate = defer();
  const origDecrypt = subtle.decrypt.bind(subtle);
  const statuses = [];
  const decDone = defer();
  let decCalls = 0;
  let lateDecryptSucceeded = false;
  subtle.decrypt = async (...args) => {
    if (++decCalls === 2) {
      decEntered.resolve();
      await decGate.promise;
      const plain = await origDecrypt(...args);
      lateDecryptSucceeded = true;
      decDone.resolve();
      return plain;
    }
    return origDecrypt(...args);
  };
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', signal: ac.signal, verify: { allowDev: true },
    onstatus: (st) => statuses.push(st),
  }).then(() => ({ ok: true })).catch((e) => ({ error: e.message }));
  let res;
  try {
    await decEntered.promise;
    ac.abort(new Error('abort-before-late-success'));
    res = await openP;
    decGate.resolve();
    await decDone.promise;
    await new Promise((r2) => setTimeout(r2, 20));
  } finally {
    decGate.resolve();
    subtle.decrypt = origDecrypt;
  }
  const sawOpenStatus = statuses.some((st) => st.startsWith('open '));
  const detached = h.pipe.onbytes === null && h.pipe.onclose === null;
  check('successful late completion of readMessage2 after abort cannot establish a session',
    /abort-before-late-success/.test(res?.error || '') && !res?.ok && lateDecryptSucceeded && detached && !sawOpenStatus && h.getCloseCount() === 1 && unhandledRejections === 0,
    JSON.stringify({ res, lateDecryptSucceeded, detached, sawOpenStatus, closeCount: h.getCloseCount(), unhandledRejections }));
}

// B1d: Fatal framing error during unresolved readMessage2 interrupts open() immediately!
{
  const h = await makeResponderPipe();
  const decEntered = defer(), decGate = defer();
  const origDecrypt = subtle.decrypt.bind(subtle);
  let decCalls = 0;
  subtle.decrypt = async (...args) => {
    if (++decCalls === 2) {
      decEntered.resolve();
      await decGate.promise;
      return origDecrypt(...args);
    }
    return origDecrypt(...args);
  };
  const openP = SealedStream.open({
    pipe: h.pipe, target: 'vnc', verify: { allowDev: true },
  }).then(() => ({ ok: true })).catch((e) => ({ error: e.message }));
  let res;
  try {
    await decEntered.promise;
    const huge = new Uint8Array(4);
    new DataView(huge.buffer).setUint32(0, 0x02000000);
    h.pipe.onbytes?.(huge);
    res = await openP;
    decGate.resolve();
    await new Promise((r2) => setTimeout(r2, 20));
  } finally {
    decGate.resolve();
    subtle.decrypt = origDecrypt;
  }
  check('fatal framing error during unresolved readMessage2 settles open immediately',
    /frame too large/.test(res?.error || '') && !res?.ok && h.getCloseCount() === 1 && unhandledRejections === 0,
    JSON.stringify({ res, closeCount: h.getCloseCount(), unhandledRejections }));
}

await new Promise((r2) => setTimeout(r2, 20));
check('zero unhandled promise rejections across entire suite', unhandledRejections === 0, JSON.stringify({ unhandledRejections }));

console.log(failures ? `${failures} failure(s)` : 'all checks passed');
process.exit(failures ? 1 : 0);
