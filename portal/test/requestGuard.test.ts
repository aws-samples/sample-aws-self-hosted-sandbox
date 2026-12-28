// 纯函数单测。运行:npm test(先 next build,再 node --test;直接跑 .ts 需 Node 22.18+)
import test from "node:test";
import assert from "node:assert/strict";
import { checkRequest } from "../lib/requestGuard.ts";

const H = (o: Record<string, string>) => new Headers(o);
const SAME = { host: "127.0.0.1:3000", "sec-fetch-site": "same-origin" };

test("same-origin GET/POST from loopback hosts passes", () => {
  for (const host of ["127.0.0.1:3000", "[::1]:3000", "127.0.0.1"]) {
    assert.equal(checkRequest(H({ host, "sec-fetch-site": "same-origin" })), null);
    assert.equal(checkRequest(H({ host, origin: `http://${host}` })), null);
  }
});

test("DNS rebinding: foreign Host rejected even with full same-origin evidence", () => {
  for (const host of ["evil.example.com:3000", "localhost:3000", "127.0.0.1.evil.com", ""]) {
    const h = H({ host, "sec-fetch-site": "same-origin", "x-portal-request": "1" });
    assert.equal(checkRequest(h)?.status, 403);
  }
});

test("PORTAL_ALLOWED_HOSTS extends the allowlist", () => {
  const h = H({ host: "portal.lan:3000", "sec-fetch-site": "same-origin" });
  assert.equal(checkRequest(h, "http:", "portal.lan"), null);
  assert.equal(checkRequest(h, "http:", undefined)?.status, 403);
});

test("custom plain-HTTP hostname: browser sends no Sec-Fetch-Site/Origin on same-origin GET, UI header admits it", () => {
  const base = { host: "portal.lan:3000" };
  assert.equal(checkRequest(H(base), "http:", "portal.lan")?.status, 403);
  assert.equal(checkRequest(H({ ...base, "x-portal-request": "1" }), "http:", "portal.lan"), null);
  assert.equal(checkRequest(H({ ...base, "x-portal-request": "0" }), "http:", "portal.lan")?.status, 403);
  assert.equal(
    checkRequest(H({ ...base, origin: "http://portal.lan:3000" }), "http:", "portal.lan"), null);
});

test("fail closed: no Origin, Sec-Fetch-Site or UI header is rejected", () => {
  assert.equal(checkRequest(H({ host: "127.0.0.1:3000" }))?.status, 403);
});

test("Sec-Fetch-Site must be same-origin: cross-site, same-site and none (navigation) rejected", () => {
  for (const s of ["cross-site", "same-site", "none"]) {
    assert.equal(checkRequest(H({ ...SAME, "sec-fetch-site": s }))?.status, 403);
    // 即使带了 UI 自定义头也不能压过浏览器给出的 Sec-Fetch-Site
    assert.equal(checkRequest(H({ ...SAME, "sec-fetch-site": s, "x-portal-request": "1" }))?.status, 403);
  }
});

test("CSRF: cross-site text/plain POST (Origin only) rejected", () => {
  const h = H({ host: "127.0.0.1:3000", origin: "https://evil.example.com", "content-type": "text/plain" });
  assert.equal(checkRequest(h)?.status, 403);
});

test("Origin must equal scheme+host; null/garbage/other scheme/port rejected", () => {
  const o = (origin: string, protocol = "http:") =>
    checkRequest(H({ host: "127.0.0.1:3000", origin }), protocol);
  assert.equal(o("http://127.0.0.1:3000"), null);
  assert.equal(o("http://127.0.0.1:4000")?.status, 403);
  assert.equal(o("https://127.0.0.1:3000")?.status, 403); // scheme mismatch
  assert.equal(o("null")?.status, 403);
  assert.equal(o("file://127.0.0.1:3000")?.status, 403);
  assert.equal(o("http://localhost:3000")?.status, 403);
  assert.equal(o("https://127.0.0.1:3000", "https:"), null);
});

test("Origin vs Host default-port normalisation", () => {
  const p = (host: string, origin: string, protocol: string) =>
    checkRequest(H({ host, origin }), protocol);
  assert.equal(p("127.0.0.1:80", "http://127.0.0.1", "http:"), null);
  assert.equal(p("127.0.0.1:443", "https://127.0.0.1", "https:"), null);
  assert.equal(p("127.0.0.1:80", "https://127.0.0.1", "http:")?.status, 403);
});

test("both headers present: both must pass", () => {
  assert.equal(checkRequest(H({ ...SAME, origin: "http://evil.com" }))?.status, 403);
  assert.equal(
    checkRequest(H({ host: "127.0.0.1:3000", "sec-fetch-site": "cross-site", origin: "http://127.0.0.1:3000" }))?.status,
    403,
  );
});

test("script credential counts as same-origin evidence only when checkAuth verified it", () => {
  const h = H({ host: "127.0.0.1:3000", "x-portal-token": "t" });
  assert.equal(checkRequest(h, "http:", undefined, true), null);
  // 头存在但未被校验(例如 cookie 兜底放行时带了无效凭据头)→ 不算证据
  assert.equal(checkRequest(h)?.status, 403);
  assert.equal(checkRequest(H({ host: "127.0.0.1:3000", authorization: "Bearer bad" }))?.status, 403);
  // 已验证的凭据也不能压过浏览器给出的跨站信号
  assert.equal(
    checkRequest(H({ host: "127.0.0.1:3000", "x-portal-token": "t", "sec-fetch-site": "cross-site" }), "http:", undefined, true)?.status,
    403,
  );
});
