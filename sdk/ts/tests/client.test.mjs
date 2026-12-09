import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import util from "node:util";

import {
  CathedralHTTPClient,
  DEFAULT_MAX_ERROR_BYTES,
  DEFAULT_MAX_RESPONSE_BYTES,
  DesktopAPIError,
  DesktopAuthError,
  DesktopSoldOutError,
  resolveCredentials,
  USER_AGENT,
  validateApiBase,
} from "../src/index.mjs";
import { startMockServer } from "./mock_server.mjs";

test("URL/Bearer guard rejects external paths and non-https non-loopback baseUrls", async () => {
  let fetchCalls = 0;
  const spyFetch = async () => {
    fetchCalls += 1;
    throw new Error("fetch must not be called for rejected URLs");
  };

  // Non-https remote baseUrl rejected by default.
  assert.throws(
    () => new CathedralHTTPClient({ apiKey: "cc_secret", apiBase: "http://evil.example.com", fetchImpl: spyFetch }),
    DesktopAuthError,
  );
  assert.throws(
    () => validateApiBase("ftp://cathedral.computer"),
    DesktopAuthError,
  );

  // Explicit allowInsecureHttp permits http:// for testing; loopback http:// always permitted.
  assert.doesNotThrow(() => validateApiBase("http://localhost:8080"));
  assert.doesNotThrow(() => validateApiBase("http://127.0.0.1:8080"));
  assert.doesNotThrow(() => validateApiBase("http://[::1]:8080"));
  assert.doesNotThrow(() => validateApiBase("https://cathedral.computer"));
  assert.doesNotThrow(() => validateApiBase("http://internal.test:8080", true));

  const client = new CathedralHTTPClient({
    apiKey: "cc_secret",
    apiBase: "https://cathedral.computer",
    fetchImpl: spyFetch,
  });

  // Never allow path arguments that could steer Authorization: Bearer to another host.
  for (const badPath of [
    "https://attacker.example/steal",
    "http://attacker.example/steal",
    "//attacker.example/steal",
    "v1/sandboxes",
    "/\\attacker.example/steal",
    "",
  ]) {
    await assert.rejects(() => client.requestRaw("GET", badPath), DesktopAuthError);
  }
  assert.equal(fetchCalls, 0, "Rejected paths must never invoke fetch");
});

test("CathedralHTTPClient never follows redirects and never leaks Authorization header", async () => {
  const mock = await startMockServer();
  let trapHits = 0;
  const trap = http.createServer((req, res) => {
    trapHits += 1;
    res.writeHead(200);
    res.end("leaked");
  });
  await new Promise((resolve) => trap.listen(0, "127.0.0.1", resolve));
  const trapAddr = trap.address();
  mock.state.redirectTarget = `http://127.0.0.1:${trapAddr.port}/steal`;

  try {
    const client = new CathedralHTTPClient({
      apiKey: "cc_secret_do_not_leak_12345",
      apiBase: mock.baseUrl,
    });
    await assert.rejects(
      () => client.requestJson("GET", "/v1/redirect-test"),
      (err) => {
        assert.ok(err instanceof DesktopAPIError);
        assert.equal(err.statusCode, 302);
        assert.equal(err.code, "unexpected_redirect");
        assert.ok(!err.message.includes("cc_secret_do_not_leak_12345"));
        return true;
      },
    );
    assert.equal(trapHits, 0, "Redirect target must never receive a request or Authorization header");
  } finally {
    await new Promise((resolve) => trap.close(resolve));
    await mock.close();
  }
});

test("CathedralHTTPClient never prints, serializes, or leaks API keys in errors", async () => {
  const mock = await startMockServer();
  const secret = "cc_live_super_secret_token_987654";
  try {
    const client = new CathedralHTTPClient({
      apiKey: secret,
      apiBase: mock.baseUrl,
      unsealedOptOut: true,
    });
    assert.ok(!String(client).includes(secret));
    assert.ok(!JSON.stringify(client).includes(secret));
    assert.ok(!util.inspect(client).includes(secret));

    await assert.rejects(
      () => client.requestJson("GET", "/v1/echo-secret-error"),
      (err) => {
        assert.ok(err instanceof DesktopAPIError);
        assert.ok(!err.message.includes(secret), "Error message must redact API key");
        assert.ok(err.message.includes("[REDACTED]"));
        return true;
      },
    );

    const req = mock.state.requests[0];
    assert.equal(req.headers.authorization, `Bearer ${secret}`);
    assert.equal(req.headers["user-agent"], USER_AGENT);
    assert.equal(req.headers["x-cathedral-unsealed"], "1");
  } finally {
    await mock.close();
  }
});

test("CathedralHTTPClient classifies 401 and 503 sold_out cleanly", async () => {
  const mock = await startMockServer();
  try {
    const client = new CathedralHTTPClient({ apiKey: "k", apiBase: mock.baseUrl });
    await assert.rejects(() => client.requestJson("GET", "/v1/auth-fail"), DesktopAuthError);
    await assert.rejects(() => client.requestJson("GET", "/v1/sold-out"), DesktopSoldOutError);
  } finally {
    await mock.close();
  }
});

test("resolveCredentials enforces chmod 600 on CATHEDRAL_KEY_FILE", () => {
  const dir = mkdtempSync(join(tmpdir(), "cathedral-key-test-"));
  const keyPath = join(dir, "cathedral.key");
  const prevEnv = {
    CATHEDRAL_API_KEY: process.env.CATHEDRAL_API_KEY,
    CTCLI_API_KEY: process.env.CTCLI_API_KEY,
    CATHEDRAL_KEY_FILE: process.env.CATHEDRAL_KEY_FILE,
    CTCLI_CONFIG: process.env.CTCLI_CONFIG,
  };
  try {
    delete process.env.CATHEDRAL_API_KEY;
    delete process.env.CTCLI_API_KEY;
    process.env.CTCLI_CONFIG = join(dir, "missing.json");
    writeFileSync(keyPath, "cc_file_key_abc\n", "utf8");

    if (process.platform !== "win32") {
      chmodSync(keyPath, 0o644);
      process.env.CATHEDRAL_KEY_FILE = keyPath;
      assert.throws(() => resolveCredentials(), DesktopAuthError);

      chmodSync(keyPath, 0o600);
      const resolved = resolveCredentials();
      assert.equal(resolved.apiKey, "cc_file_key_abc");
    }
  } finally {
    for (const [k, v] of Object.entries(prevEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});

test("CathedralHTTPClient rejects oversized 2xx and error responses without unbounded buffering", async () => {
  // 1. Oversized 2xx response rejected via Content-Length header up front.
  {
    let bodyRead = false;
    let bodyCanceled = false;
    const fakeFetch = async () =>
      new Response(
        new ReadableStream(
          {
            pull() {
              bodyRead = true;
            },
            cancel() {
              bodyCanceled = true;
            },
          },
          { highWaterMark: 0 },
        ),
        {
          status: 200,
          headers: { "Content-Length": String(DEFAULT_MAX_RESPONSE_BYTES + 1) },
        },
      );
    const client = new CathedralHTTPClient({
      apiKey: "cc_test",
      apiBase: "https://cathedral.computer",
      fetchImpl: fakeFetch,
    });
    await assert.rejects(
      () => client.requestRaw("GET", "/v1/sandboxes/sb-1/desktop/screenshot"),
      (err) => {
        assert.ok(err instanceof DesktopAPIError);
        assert.equal(err.code, "response_too_large");
        assert.match(err.message, /Content-Length/);
        return true;
      },
    );
    assert.equal(bodyRead, false, "Oversized Content-Length should be rejected before reading stream");
    assert.equal(bodyCanceled, true, "Oversized Content-Length should cancel underlying stream");
  }

  // 2. Oversized streamed 2xx response without Content-Length aborts early once cap is crossed.
  {
    let chunksSent = 0;
    const chunk = new Uint8Array(1024 * 1024); // 1 MiB reused chunk
    const fakeFetch = async () =>
      new Response(
        new ReadableStream({
          pull(controller) {
            chunksSent += 1;
            if (chunksSent > 30) {
              controller.close();
              return;
            }
            controller.enqueue(chunk);
          },
        }),
        { status: 200, headers: { "Content-Type": "image/png" } },
      );
    const client = new CathedralHTTPClient({
      apiKey: "cc_test",
      apiBase: "https://cathedral.computer",
      fetchImpl: fakeFetch,
    });
    await assert.rejects(
      () => client.requestRaw("GET", "/v1/sandboxes/sb-1/desktop/screenshot"),
      (err) => {
        assert.ok(err instanceof DesktopAPIError);
        assert.equal(err.code, "response_too_large");
        return true;
      },
    );
    assert.ok(
      chunksSent <= 22,
      `Expected stream to cancel right after crossing 20 MiB cap, pulled ${chunksSent} chunks`,
    );
  }

  // 3. Oversized error body rejected at the tighter 1 MiB error cap.
  {
    const chunk = new Uint8Array(256 * 1024); // 256 KiB
    let chunksSent = 0;
    const fakeFetch = async () =>
      new Response(
        new ReadableStream({
          pull(controller) {
            chunksSent += 1;
            if (chunksSent > 10) {
              controller.close();
              return;
            }
            controller.enqueue(chunk);
          },
        }),
        { status: 500, headers: { "Content-Type": "text/plain" } },
      );
    const client = new CathedralHTTPClient({
      apiKey: "cc_test",
      apiBase: "https://cathedral.computer",
      fetchImpl: fakeFetch,
    });
    assert.equal(client.maxErrorBytes, DEFAULT_MAX_ERROR_BYTES);
    await assert.rejects(
      () => client.requestRaw("GET", "/v1/sandboxes/sb-1/desktop/screenshot"),
      (err) => {
        assert.ok(err instanceof DesktopAPIError);
        assert.equal(err.statusCode, 500);
        assert.equal(err.code, "response_too_large");
        return true;
      },
    );
    assert.ok(
      chunksSent <= 6,
      `Expected oversized error stream to cancel right after crossing 1 MiB cap, pulled ${chunksSent} chunks`,
    );
  }
});
