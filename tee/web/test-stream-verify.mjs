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

const report = read('report.bin');
const bindingText = td.decode(read('binding.json'));
const staticKey = Uint8Array.from(atob(JSON.parse(bindingText).sealed_stream.x25519_public_b64), (c) => c.charCodeAt(0));
const certs = { ark: read('amd-genoa-ark.der'), ask: read('amd-genoa-ask.der'), vcek: read('vcek.der') };
const measurement = Array.from(report.slice(0x90, 0xc0), (b) => b.toString(16).padStart(2, '0')).join('');
const enc = (b) => btoa(String.fromCharCode(...b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const rawFrame = (body) => { const out = new Uint8Array(4 + body.length); new DataView(out.buffer).setUint32(0, body.length); out.set(body, 4); return out; };
const frame = (obj) => rawFrame(te.encode(JSON.stringify(obj)));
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

// Resolves with { status } when the open reaches "attested", or { error } when it is refused. The fake box says
// nothing after its first frame, so an open that got past verification is closed from the status callback.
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

// The two hooks a caller uses to add its own checks (checkAttestation) and to mint a ticket or grant for the
// box's per-boot key (ticket as a function). Both run after the report verified and before NK message 1:
// `sent` counts frames sent to the box, and HELLO is the only one before message 1.
async function openWithHooks(verify, ticket, { signal } = {}) {
  const sent = [];
  let closed = false;
  const pipe = { onbytes: null, onclose: null, close() { closed = true; this.onclose?.(); }, ready: Promise.resolve(),
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); else queueMicrotask(() => this.close()); } };
  try {
    await SealedStream.open({ pipe, target: 'vnc', ticket, signal, verify: { certs, ...verify } });
    return { sent: sent.length, closed };
  } catch (e) { return { sent: sent.length, closed, error: e.message }; }
}
const boxB64 = JSON.parse(bindingText).sealed_stream.x25519_public_b64;

let seen = null;
r = await openWithHooks({ allowedMeasurements: [measurement], checkAttestation: async (a) => { seen = { ...a }; } }, '');
check('checkAttestation sees the presented key, the binding and the certs', seen && seen.box === boxB64 && seen.staticKey.length === 32 && seen.binding?.sealed_stream?.x25519_public_b64 === boxB64 && seen.bindingText === bindingText && !!seen.certs?.vcek && seen.attestation?.ok === true, JSON.stringify({ box: seen?.box, r }));
check('after checkAttestation passes, NK message 1 goes out', r.sent === 2, JSON.stringify(r));

// Both hooks installed simultaneously: rejecting checkAttestation MUST prevent ticket from ever being called.
let ticketCalls = 0;
r = await openWithHooks(
  { allowedMeasurements: [measurement], checkAttestation: async () => { throw new Error('owner key is not the expected one'); } },
  async () => { ticketCalls++; return 'should-never-be-minted'; },
);
check('checkAttestation that throws refuses before ticket issuance and before NK message 1', /owner key is not the expected one/.test(r.error || '') && ticketCalls === 0 && r.sent === 1, JSON.stringify({ ticketCalls, r }));

// Deferred-promise ordering: only HELLO (sent === 1) goes out while either checkAttestation or ticket is pending.
{
  const sent = [];
  const attEntered = defer();
  const attGate = defer();
  const ticketEntered = defer();
  const ticketGate = defer();
  let tCalls = 0;
  const pipe = { onbytes: null, onclose: null, close() { this.onclose?.(); }, ready: Promise.resolve(),
    send(b) { sent.push(b); if (sent.length === 1) queueMicrotask(() => this.onbytes?.(frame({ static: enc(staticKey), report: enc(report), binding: bindingText }))); else queueMicrotask(() => this.close()); } };
  const openP = SealedStream.open({
    pipe, target: 'vnc',
    verify: {
      certs, allowedMeasurements: [measurement],
      checkAttestation: async () => { attEntered.resolve(); await attGate.promise; },
    },
    ticket: async (a) => { tCalls++; ticketEntered.resolve(); await ticketGate.promise; return 'minted-' + a.box; },
  }).catch((e) => ({ error: e.message }));
  await attEntered.promise;
  check('while checkAttestation is pending, only HELLO has been sent and ticket has not run', sent.length === 1 && tCalls === 0, JSON.stringify({ sent: sent.length, tCalls }));
  attGate.resolve();
  await ticketEntered.promise;
  check('while ticket hook is pending, still only HELLO has been sent', sent.length === 1 && tCalls === 1, JSON.stringify({ sent: sent.length, tCalls }));
  ticketGate.resolve();
  await openP;
  check('after both hooks resolve, NK message 1 is sent', sent.length === 2, JSON.stringify({ sent: sent.length }));
}

r = await openWithHooks({ allowedMeasurements: [measurement] }, async () => 42);
check('a ticket function that returns no string is refused before message 1', /ticket must be a string/.test(r.error || '') && r.sent === 1, JSON.stringify(r));

let asked = null;
r = await openWithHooks({ allowedMeasurements: ['ff'.repeat(48)] }, async (a) => { asked = a; return 'x'; });
check('a box that fails verification is never asked for a ticket', asked === null && r.sent === 1 && /not an allowed fingerprint/.test(r.error || ''), JSON.stringify(r));

// End-to-end Noise_NK responder: verifies exact decrypted target & minted ticket inside message 1,
// AND verifies that mutating staticKey inside checkAttestation and ticket does not corrupt Handshake.create.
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
      checkAttestation: async (a) => {
        // Mutate the callback copy aggressively; handshake must still use the verified original key.
        a.staticKey.fill(0);
      },
    },
    ticket: async (a) => {
      ticketSawIntactKey = equal(a.staticKey, testPub) && a.box === testBoxB64;
      a.staticKey.fill(0xff);
      return expectedTicket;
    },
  });
  stream.close();
  check('NK message 1 decrypts with exact minted ticket and target even after callback staticKey mutation',
    ticketSawIntactKey && decodedMsg1?.target === 'vnc' && decodedMsg1?.ticket === expectedTicket,
    JSON.stringify({ ticketSawIntactKey, decodedMsg1 }));
}

// Verified SNP report + binding + certs + staticKey immutability across callbacks:
// Both hooks mutate every object/buffer they receive; we assert ticket sees intact copies AND
// Noise Handshake.create mixes the original prologue (sha256(original report)) and original staticKey.
{
  const origDigest = subtle.digest.bind(subtle);
  const digestInputs = [];
  const expectedReportHash = await sha256(report);
  const name = te.encode('Noise_NK_25519_AESGCM_SHA256');
  const h0 = name.length <= 32 ? cat(name, new Uint8Array(32 - name.length)) : await sha256(name);
  const expectedPrologueMix = cat(h0, te.encode('sealed-stream/v1'), expectedReportHash);
  const h1 = await sha256(expectedPrologueMix);
  const expectedRsMix = cat(h1, staticKey);
  let ticketSawIntact = false;
  subtle.digest = async (alg, data) => {
    digestInputs.push(new Uint8Array(data instanceof ArrayBuffer ? data : data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)));
    return origDigest(alg, data);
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
  }
  const sawOriginalPrologue = digestInputs.some((buf) => equal(buf, expectedPrologueMix));
  const sawOriginalRs = digestInputs.some((buf) => equal(buf, expectedRsMix));
  check('verified report, staticKey, binding and attestation stay immutable across callback mutation',
    ticketSawIntact && sawOriginalPrologue && sawOriginalRs && r.sent === 2,
    JSON.stringify({ ticketSawIntact, sawOriginalPrologue, sawOriginalRs, r }));
}

// Cancellation via AbortSignal: aborting while checkAttestation or ticket is pending closes pipe and blocks msg 1.
{
  const ac = new AbortController();
  const entered = defer();
  const gate = defer();
  let tCalls = 0;
  const openP = openWithHooks(
    { allowedMeasurements: [measurement], checkAttestation: async () => { entered.resolve(); await gate.promise; } },
    async () => { tCalls++; return 'never'; },
    { signal: ac.signal },
  );
  await entered.promise;
  ac.abort(new Error('cancelled-in-attest'));
  const res = await openP;
  gate.resolve();
  check('aborting during checkAttestation closes pipe, skips ticket, and blocks NK message 1',
    /cancelled-in-attest/.test(res.error || '') && tCalls === 0 && res.sent === 1 && res.closed === true,
    JSON.stringify({ tCalls, res }));
}
{
  const ac = new AbortController();
  const entered = defer();
  const gate = defer();
  const openP = openWithHooks(
    { allowedMeasurements: [measurement] },
    async () => { entered.resolve(); await gate.promise; return 'late-ticket'; },
    { signal: ac.signal },
  );
  await entered.promise;
  ac.abort(new Error('cancelled-in-ticket'));
  const res = await openP;
  gate.resolve();
  await new Promise((res2) => setTimeout(res2, 20));
  check('aborting during ticket closes pipe and prevents NK message 1 even if ticket later resolves',
    /cancelled-in-ticket/.test(res.error || '') && res.sent === 1 && res.closed === true,
    JSON.stringify(res));
}

console.log(failures ? `${failures} failure(s)` : 'all checks passed');
process.exit(failures ? 1 : 0);
