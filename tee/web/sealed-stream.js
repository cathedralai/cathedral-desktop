// Sealed stream client: Noise_NK_25519_AESGCM_SHA256 initiator over any byte pipe, with the box's
// static key proven by its SEV-SNP report (tee/SEALED-STREAM.md). WebCrypto only; runs in browsers
// (Chrome 133+, Safari 17+, Firefox 130+ for X25519) and in Node 20+.
//
//   const s = await SealedStream.open({ pipe, target: 'vnc', ticket, verify: { certs, allowedMeasurements } });
//   s.onmessage = (bytes) => ...; s.send(bytes); s.close();
//
// `pipe` is a byte pipe: { send(Uint8Array), onbytes: set by the client, close() }. Frames are
// reassembled here, so WebSocket relays (websockify) may split or merge TCP chunks freely.
// `SealedStream.websocketLike(stream)` returns a WebSocket-shaped object that noVNC's RFB accepts.

import { verifySnp, parseReport, kdsVcekUrl, sha256, equal, hex } from './snp-verify.js';

const subtle = globalThis.crypto.subtle;
const PROTOCOL = 'Noise_NK_25519_AESGCM_SHA256';
const PROLOGUE = 'sealed-stream/v1';
const MAX_FRAME = 1 << 20;
const MAX_DATA = 64 << 10;
const REKEY_EVERY = 1 << 20;
const te = new TextEncoder();
const td = new TextDecoder();

const b64u = {
  enc: (u8) => btoa(String.fromCharCode(...u8)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''),
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(s.length / 4) * 4, '=')), (c) => c.charCodeAt(0)),
};
const cat = (...parts) => {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
};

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

class CipherState {
  constructor() { this.key = null; this.n = 0n; this.frames = 0; }
  async init(k) { this.raw = k; this.key = await subtle.importKey('raw', k, { name: 'AES-GCM' }, false, ['encrypt', 'decrypt']); this.n = 0n; }
  nonce(n) { const iv = new Uint8Array(12); new DataView(iv.buffer).setBigUint64(4, n); return iv; }
  async encryptWithAd(ad, pt) {
    if (!this.key) return pt;
    if (this.n === 0xffffffffffffffffn) throw new Error('nonce exhausted');
    const ct = new Uint8Array(await subtle.encrypt({ name: 'AES-GCM', iv: this.nonce(this.n), additionalData: ad }, this.key, pt));
    this.n++;
    return ct;
  }
  async decryptWithAd(ad, ct) {
    if (!this.key) return ct;
    if (this.n === 0xffffffffffffffffn) throw new Error('nonce exhausted');
    let pt;
    try { pt = new Uint8Array(await subtle.decrypt({ name: 'AES-GCM', iv: this.nonce(this.n), additionalData: ad }, this.key, ct)); }
    catch { throw new Error('authentication failed'); }
    this.n++;
    return pt;
  }
  async rekey() {
    const nk = new Uint8Array(await subtle.encrypt({ name: 'AES-GCM', iv: this.nonce(0xffffffffffffffffn) }, this.key, new Uint8Array(32))).slice(0, 32);
    await this.init(nk);
  }
  async encrypt(pt) {
    if (pt.length > MAX_DATA) throw new Error('frame over maxData');
    const ct = await this.encryptWithAd(new Uint8Array(0), pt);
    if (++this.frames % REKEY_EVERY === 0) await this.rekey();
    return ct;
  }
  async decrypt(ct) {
    const pt = await this.decryptWithAd(new Uint8Array(0), ct);
    if (++this.frames % REKEY_EVERY === 0) await this.rekey();
    return pt;
  }
}

class Handshake {
  static async create(prologue, rs) {
    const hs = new Handshake();
    const name = te.encode(PROTOCOL);
    hs.h = name.length <= 32 ? cat(name, new Uint8Array(32 - name.length)) : await sha256(name);
    hs.ck = hs.h.slice();
    hs.cs = new CipherState();
    hs.rs = await subtle.importKey('raw', rs, { name: 'X25519' }, false, []);
    await hs.mixHash(prologue);
    await hs.mixHash(rs);
    return hs;
  }
  async mixHash(data) { this.h = await sha256(cat(this.h, data)); }
  async mixKey(ikm) { const [ck, k] = await hkdf2(this.ck, ikm); this.ck = ck; await this.cs.init(k); }
  async dh(priv, pub) { return new Uint8Array(await subtle.deriveBits({ name: 'X25519', public: pub }, priv, 256)); }
  async writeMessage1(payload) {
    this.e = await subtle.generateKey({ name: 'X25519' }, true, ['deriveBits']);
    const eb = new Uint8Array(await subtle.exportKey('raw', this.e.publicKey));
    await this.mixHash(eb);
    await this.mixKey(await this.dh(this.e.privateKey, this.rs));
    const ct = await this.cs.encryptWithAd(this.h, payload);
    await this.mixHash(ct);
    return cat(eb, ct);
  }
  async readMessage2(msg) {
    if (msg.length < 32) throw new Error('short message 2');
    const re = await subtle.importKey('raw', msg.slice(0, 32), { name: 'X25519' }, false, []);
    await this.mixHash(msg.slice(0, 32));
    await this.mixKey(await this.dh(this.e.privateKey, re));
    const pt = await this.cs.decryptWithAd(this.h, msg.slice(32));
    await this.mixHash(msg.slice(32));
    return pt;
  }
  async split() {
    const [k1, k2] = await hkdf2(this.ck, new Uint8Array(0));
    const send = new CipherState(); await send.init(k1);
    const recv = new CipherState(); await recv.init(k2);
    return { send, recv };
  }
}

/** Length-prefixed frame reader over an arbitrary byte stream. */
class Frames {
  constructor(onFail = null) { this.buf = new Uint8Array(0); this.waiters = []; this.queue = []; this.closed = false; this.onFail = onFail; }
  push(bytes) {
    this.buf = cat(this.buf, bytes);
    for (;;) {
      if (this.buf.length < 4) break;
      const n = new DataView(this.buf.buffer, this.buf.byteOffset).getUint32(0);
      if (n > MAX_FRAME) { this.fail(new Error('frame too large')); return; }
      if (this.buf.length < 4 + n) break;
      const frame = this.buf.slice(4, 4 + n);
      this.buf = this.buf.slice(4 + n);
      const w = this.waiters.shift();
      if (w) w.resolve(frame); else this.queue.push(frame);
    }
  }
  fail(err) { if (this.closed) return; this.closed = true; this.err = err; this.onFail?.(err); for (const w of this.waiters.splice(0)) w.reject(err); }
  next() {
    if (this.queue.length) return Promise.resolve(this.queue.shift());
    if (this.closed) return Promise.reject(this.err || new Error('closed'));
    return new Promise((resolve, reject) => this.waiters.push({ resolve, reject }));
  }
}
const frame = (b) => { const h = new Uint8Array(4); new DataView(h.buffer).setUint32(0, b.length); return cat(h, b); };

export class SealedStream {
  /**
   * verify: { certs: {ark, ask, vcek?}, allowedMeasurements: [], allowAnyMeasurement?: false, minTcb?: {bl, tee, snp, ucode}, product, fetchVcek?: async (url) => Uint8Array, allowDev?: false,
   *           checkAttestation?: async ({ staticKey, box, binding, bindingText, report, certs, attestation, signal }) => void }
   * checkAttestation runs after every check above passed and before NK message 1; it throws to refuse the box
   * (a caller's own second verifier, or a check of a key the binding names beside sealed_stream).
   * ticket: a string, or async ({ box, staticKey, binding, attestation, signal }) => string, called after the box is
   * verified, so a ticket or grant that names the box's per-boot key (`box`, standard base64 as the binding
   * spells it) can be minted for the key the report vouches for. Only the initial unauthenticated HELLO
   * precedes verification; neither NK message 1 nor any ticket/grant reaches the box before both hooks return.
   * signal: optional AbortSignal governing the opening handshake only (detached once open() settles); aborting
   * closes the pipe once and prevents subsequent hook invocation, NK message 1 transmission, or resolving open().
   * The box's static key and optional TLS SPKI hash are bound via REPORT_DATA = sha256(canonical(binding)) || zeros.
   */
  static async open({ pipe, target, ticket = '', verify, signal, onstatus = () => {} }) {
    const privateAbort = new AbortController();
    const privateSignal = privateAbort.signal;
    // Msg2-only abort controller: aborts on caller signal or fatal framing errors, NOT ordinary peer close,
    // so an authenticated guest refusal in msg 2 is preserved even if the peer closes immediately after sending it.
    const msg2Abort = new AbortController();
    const msg2Signal = msg2Abort.signal;
    const hookAbort = new AbortController();
    const hookSignal = hookAbort.signal;
    let externalWatch = null;
    let transportClosed = false;
    let handlersDetached = false;
    let closeRequested = false;
    let opened = false;
    const toErr = (r, fallback) => {
      try {
        if (r instanceof Error) return r;
        if (typeof r === 'string' && r) return new Error(r);
      } catch {}
      return new Error(fallback);
    };
    const copyBytes = (v) => {
      const u = v instanceof Uint8Array ? v : new Uint8Array(v);
      const out = new Uint8Array(u.byteLength);
      out.set(u);
      return out;
    };
    const abortErr = () => toErr(privateSignal.reason, 'aborted');
    const detachHandlers = () => {
      if (handlersDetached) return;
      handlersDetached = true;
      pipe.onbytes = null;
      pipe.onclose = null;
    };
    const cleanupFailedOpen = () => {
      detachHandlers();
      if (!transportClosed && !closeRequested) {
        closeRequested = true;
        try { pipe.close(); } catch {}
      }
    };
    let frames = null;
    const terminateOpen = (err, { fromTransport = false } = {}) => {
      if (fromTransport) transportClosed = true;
      const reason = toErr(err, fromTransport ? 'pipe closed' : 'aborted');
      if (!privateSignal.aborted) privateAbort.abort(reason);
      if (!fromTransport && !msg2Signal.aborted) msg2Abort.abort(reason);
      if (!hookSignal.aborted) hookAbort.abort(reason);
      frames?.fail(reason);
      cleanupFailedOpen();
    };
    frames = new Frames((err) => {
      if (!opened && !privateSignal.aborted) terminateOpen(err);
    });
    const checkOpenAlive = () => {
      if (signal?.aborted && !privateSignal.aborted) terminateOpen(toErr(signal.reason, 'aborted'));
      if (frames.closed && !privateSignal.aborted) terminateOpen(frames.err || new Error('frame error'));
      if (!privateSignal.aborted) return;
      const e = abortErr();
      frames.fail(e);
      cleanupFailedOpen();
      throw e;
    };
    // Unified bounded opening-scoped runner: terminates immediately on caller signal, transport closure,
    // or fatal framing error; rechecks checkOpenAlive() inside the queued continuation and absorbs late rejections.
    const runWithSignal = (sig, checkFn, fn) => {
      checkFn();
      return new Promise((resolve, reject) => {
        let settled = false;
        const onStop = () => {
          if (settled) return;
          settled = true;
          reject(toErr(sig.reason, 'aborted'));
        };
        sig.addEventListener('abort', onStop, { once: true });
        Promise.resolve()
          .then(() => {
            checkFn();
            return fn();
          })
          .then(
            (v) => {
              sig.removeEventListener('abort', onStop);
              if (!settled) { settled = true; resolve(v); }
            },
            (e) => {
              sig.removeEventListener('abort', onStop);
              if (!settled) { settled = true; reject(e); }
            },
          );
      });
    };
    const runWithOpenAbort = (fn) => runWithSignal(privateSignal, checkOpenAlive, fn);
    const checkMsg2Alive = () => {
      if (signal?.aborted && !privateSignal.aborted) terminateOpen(toErr(signal.reason, 'aborted'));
      if (msg2Signal.aborted) {
        const e = toErr(msg2Signal.reason, 'aborted');
        frames.fail(e);
        cleanupFailedOpen();
        throw e;
      }
    };
    const onExternalAbort = () => terminateOpen(toErr(signal?.reason, 'aborted'));
    try {
      if (signal) {
        if (typeof AbortSignal?.any !== 'function') {
          throw new Error('AbortSignal.any is required when signal is provided');
        }
        externalWatch = AbortSignal.any([signal]);
        if (signal.aborted || externalWatch.aborted) {
          const e = toErr(signal.reason ?? externalWatch.reason, 'aborted');
          terminateOpen(e);
          throw e;
        }
        externalWatch.addEventListener('abort', onExternalAbort, { once: true });
      }
      pipe.onbytes = (b) => frames.push(b);
      pipe.onclose = () => terminateOpen(new Error('pipe closed'), { fromTransport: true });
      const s = new SealedStream(pipe, frames);
      onstatus('hello');
      checkOpenAlive();
      pipe.send(frame(te.encode(JSON.stringify({ v: 1 }))));
      const att = JSON.parse(td.decode(await frames.next()));
      // Only stop here if the caller explicitly cancelled; do not let an immediate peer close
      // mask an already-delivered invalid/unattested ATTEST frame as a retryable pipe close.
      if (signal?.aborted) checkOpenAlive();
      if (att.error) throw new Error(`box: ${att.error}`);
      const rs = b64u.dec(att.static);
      const report = att.report ? b64u.dec(att.report) : null;
      if (!report) {
        if (!verify?.allowDev) throw new Error('box presented no attestation report');
        s.attestation = { ok: false, dev: true };
        onstatus('dev box, no attestation');
        checkOpenAlive();
      } else {
        onstatus('verifying report');
        const rep = parseReport(report);
        // Validate local binding fields BEFORE any network fetch so malformed bindings always fail locally.
        if (typeof att.binding !== 'string') throw new Error('box presented no key binding');
        const bindingBytes = te.encode(att.binding);
        let bound;
        try { bound = JSON.parse(att.binding); } catch { throw new Error('binding is not JSON'); }
        const named = bound?.sealed_stream;
        if (named?.schema !== 'sealed-stream/v1' || typeof named.x25519_public_b64 !== 'string') throw new Error('binding has no sealed_stream key');
        if (!equal(Uint8Array.from(atob(named.x25519_public_b64), (c) => c.charCodeAt(0)), rs)) throw new Error('binding names a different stream key than the box presented');
        if (verify.tlsSpki && bound.tls_spki_sha256 !== hex(await runWithOpenAbort(() => sha256(verify.tlsSpki)))) throw new Error('binding names a different TLS key');
        const certs = {};
        for (const k of ['vcek', 'ask', 'ark']) {
          if (verify.certs?.[k]) certs[k] = copyBytes(verify.certs[k]);
          else if (att.certs?.[k]) certs[k] = b64u.dec(att.certs[k]);
        }
        if (!certs.vcek && verify.fetchVcek) {
          const fetched = await runWithOpenAbort(() => verify.fetchVcek(kdsVcekUrl(rep, verify.product), { signal: hookSignal }));
          checkOpenAlive();
          if (fetched) certs.vcek = copyBytes(fetched);
        }
        if (signal?.aborted) checkOpenAlive();
        const binding = { first: await runWithOpenAbort(() => sha256(bindingBytes)), second: null };
        s.certs = certs;
        s.attestation = await runWithOpenAbort(() => verifySnp({ report, certs, product: verify.product, binding, allowedMeasurements: verify.allowedMeasurements || [], allowAnyMeasurement: verify.allowAnyMeasurement === true, minTcb: verify.minTcb }));
        s.attestation.binding = bound;
        checkOpenAlive();
        onstatus(`attested ${s.attestation.measurement.slice(0, 12)}${s.attestation.testMode ? ' (any build accepted)' : ''}`);
        checkOpenAlive();
      }
      // Snapshot verified inputs and derive the handshake prologue before running caller hooks,
      // passing independent copies so callback mutation cannot alter handshake or stored state.
      const verifiedRs = copyBytes(rs);
      const verifiedReport = report ? copyBytes(report) : null;
      const prologue = cat(te.encode(PROLOGUE), await runWithOpenAbort(() => sha256(verifiedReport || new Uint8Array(0))));
      const box = s.attestation.binding?.sealed_stream?.x25519_public_b64 || btoa(String.fromCharCode(...verifiedRs));
      const snapBinding = () => (s.attestation.binding ? structuredClone(s.attestation.binding) : null);
      const snapCerts = () => (s.certs ? structuredClone(s.certs) : null);
      const snapAttestation = () => structuredClone(s.attestation);
      if (verify?.checkAttestation) {
        checkOpenAlive();
        onstatus('checking attestation');
        await runWithOpenAbort(() => verify.checkAttestation({
          staticKey: copyBytes(verifiedRs),
          box,
          binding: snapBinding(),
          bindingText: typeof att.binding === 'string' ? att.binding : null,
          report: verifiedReport ? copyBytes(verifiedReport) : null,
          certs: snapCerts(),
          attestation: snapAttestation(),
          signal: hookSignal,
        }));
        checkOpenAlive();
      }
      const ticketText = typeof ticket === 'function'
        ? await runWithOpenAbort(() => ticket({
            box,
            staticKey: copyBytes(verifiedRs),
            binding: snapBinding(),
            attestation: snapAttestation(),
            signal: hookSignal,
          }))
        : ticket;
      checkOpenAlive();
      if (typeof ticketText !== 'string') throw new Error('ticket must be a string');
      const hs = await runWithOpenAbort(() => Handshake.create(prologue, verifiedRs));
      const msg1 = await runWithOpenAbort(() => hs.writeMessage1(te.encode(JSON.stringify({ target, ticket: ticketText }))));
      checkOpenAlive();
      pipe.send(frame(msg1));
      const msg2 = await frames.next();
      checkMsg2Alive();
      const readyBytes = await runWithSignal(msg2Signal, checkMsg2Alive, () => hs.readMessage2(msg2));
      // Preserve an authenticated guest refusal even if the peer closes the socket immediately after msg 2.
      checkMsg2Alive();
      const ready = JSON.parse(td.decode(readyBytes));
      if (!ready.ok) throw new Error(`box refused: ${ready.error}`);
      checkOpenAlive();
      const { send, recv } = await runWithOpenAbort(() => hs.split());
      checkOpenAlive();
      s.send_ = send; s.recv_ = recv; s.target = target;
      onstatus(`open ${target}`);
      checkOpenAlive();
      // Transfer ownership atomically to the returned stream: opening-scoped signal and onclose terminate here.
      externalWatch?.removeEventListener('abort', onExternalAbort);
      frames.onFail = null;
      pipe.onclose = () => frames.fail(new Error(frames.buf.length > 0 ? 'truncated frame' : 'pipe closed'));
      opened = true;
      s.loop();
      return s;
    } finally {
      externalWatch?.removeEventListener('abort', onExternalAbort);
      if (!opened) {
        frames.fail(new Error('open failed'));
        cleanupFailedOpen();
      }
    }
  }
  constructor(pipe, frames) { this.pipe = pipe; this.frames = frames; this.onmessage = null; this.onclose = null; this.closed = false; this.sending = Promise.resolve(); this.pending = null; }
  async loop() {
    try {
      for (;;) {
        const ct = await this.frames.next();
        const pt = await this.recv_.decrypt(ct);
        // Plaintext can arrive before anyone is listening: the stream is open as
        // soon as the handshake ends, and the VNC server's banner lands while
        // rfb.js is still being imported. Dropping it loses the session.
        if (this.onmessage) this.onmessage(pt);
        else (this.pending ||= []).push(pt);
      }
    } catch (e) { this.close(e); }
  }
  send(bytes) {
    const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
    for (let o = 0; o < u8.length; o += MAX_DATA) {
      const chunk = u8.slice(o, o + MAX_DATA);
      this.sending = this.sending.then(async () => this.pipe.send(frame(await this.send_.encrypt(chunk)))).catch((e) => this.close(e));
    }
  }
  // The reason is kept: a stream can close before anyone listens (a tampered first frame lands while
  // rfb.js is still loading), and websocketLike() hands that close over when noVNC attaches.
  close(err) { if (this.closed) return; this.closed = true; this.error = err || null; try { this.pipe.close(); } catch {} this.onclose?.(err); }

  /** A WebSocket-shaped object for noVNC: `new RFB(el, SealedStream.websocketLike(stream))`. */
  static websocketLike(stream) {
    const ws = { binaryType: 'arraybuffer', protocol: 'binary', readyState: 1, bufferedAmount: 0,
      onopen: null, onclose: null, onerror: null,
      send: (d) => stream.send(d instanceof ArrayBuffer ? new Uint8Array(d) : d),
      close: () => stream.close(),
      addEventListener(t, f) { ws['on' + t] = f; }, removeEventListener() {} };
    // noVNC's Websock.attach assigns ws.onmessage directly, so the handover of
    // frames buffered before it attached hangs off that assignment, not off a
    // timer: whenever the handler lands, the backlog goes out right after it.
    // Deferred to a microtask so the bytes arrive after attach has returned and
    // RFB has run its open step, never from inside it.
    let handler = null;
    const flush = () => { for (const pt of (stream.pending || []).splice(0)) stream.onmessage(pt); if (stream.closed) stream.onclose(stream.error); };
    Object.defineProperty(ws, 'onmessage', { enumerable: true, configurable: true,
      get: () => handler, set: (f) => { handler = f; if (f) queueMicrotask(flush); } });
    stream.onmessage = (pt) => handler?.({ data: pt.buffer.slice(pt.byteOffset, pt.byteOffset + pt.byteLength) });
    let closeDelivered = false;
    stream.onclose = (err) => { if (closeDelivered) return; closeDelivered = true; ws.readyState = 3; if (err) ws.onerror?.({ message: err.message }); ws.onclose?.({ code: err ? 1006 : 1000, reason: err?.message || '', wasClean: !err }); };
    // No onopen here. readyState is 1 already, so RFB calls its open step itself
    // when it attaches (core/rfb.js, "if (this._sock.readyState === 'open')"); a
    // second open runs the handshake twice and fails the session.
    return ws;
  }
}

/** A byte pipe over a browser WebSocket (websockify relay). */
export function websocketPipe(url) {
  const ws = new WebSocket(url, ['binary']);
  ws.binaryType = 'arraybuffer';
  const pipe = { onbytes: null, onclose: null, ready: new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('websocket error')); }),
    send: (b) => ws.send(b), close: () => ws.close() };
  ws.onmessage = (ev) => pipe.onbytes?.(new Uint8Array(ev.data));
  ws.onclose = () => pipe.onclose?.();
  return pipe;
}

export { b64u, hex, equal };
