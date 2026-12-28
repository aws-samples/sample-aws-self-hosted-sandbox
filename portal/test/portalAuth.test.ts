// 纯函数单测。运行:npm test(tsx --test,Node 20+ 可用)。token 一律显式传入,不读环境变量。
import test from "node:test";
import assert from "node:assert/strict";
import { previewBase } from "../lib/previewBase.ts";
import { checkAuth, hostAllowed, login, safeEqual, sessionValue, COOKIE_NAME } from "../lib/portalAuth.ts";

const TOKEN = "0123456789abcdef0123456789abcdef";
const H = (o: Record<string, string>) => new Headers({ host: "127.0.0.1:3000", ...o });
const status = (r: { ok: boolean; status?: number }) => (r.ok ? 200 : r.status);

test("fail-closed when token unset, empty or too short", async () => {
  for (const t of [undefined, "", "   ", "short"]) {
    assert.equal(status(await checkAuth(H({ "x-portal-token": String(t) }), t)), 503);
  }
});

test("Host must be the dedicated loopback name (localhost shares cookies with previews)", async () => {
  for (const host of ["localhost:3000", "evil.example.com", "127.0.0.1.evil.com", ""]) {
    assert.equal(status(await checkAuth(H({ host, "x-portal-token": TOKEN }), TOKEN)), 403, host);
  }
  assert.equal(status(await checkAuth(H({ "x-portal-token": TOKEN }), TOKEN)), 200);
  assert.equal(status(await checkAuth(H({ host: "[::1]:3000", "x-portal-token": TOKEN }), TOKEN)), 200);
  assert.equal(hostAllowed("portal.lan:3000", "portal.lan"), true);
});

test("no / wrong credentials -> 401", async () => {
  assert.equal(status(await checkAuth(H({}), TOKEN)), 401);
  for (const h of <Record<string, string>[]>[
    { "x-portal-token": "wrong" },
    { "x-portal-token": TOKEN + "x" },
    { authorization: "Bearer nope" },
    { authorization: TOKEN },
    { cookie: `${COOKIE_NAME}=wrong` },
    { cookie: `${COOKIE_NAME}=${TOKEN}` }, // 原始 token 不是合法会话值
  ]) {
    assert.equal(status(await checkAuth(H(h), TOKEN)), 401, JSON.stringify(h));
  }
});

test("header / bearer / session cookie pass", async () => {
  const session = await sessionValue(TOKEN);
  assert.notEqual(session, TOKEN);
  assert.equal(status(await checkAuth(H({ "x-portal-token": TOKEN }), TOKEN)), 200);
  assert.equal(status(await checkAuth(H({ authorization: `Bearer ${TOKEN}` }), TOKEN)), 200);
  assert.equal(status(await checkAuth(H({ cookie: `a=b; ${COOKIE_NAME}=${session}` }), TOKEN)), 200);
});

test("session cookie only valid in same-origin context", async () => {
  const cookie = `${COOKIE_NAME}=${await sessionValue(TOKEN)}`;
  const ok: Record<string, string>[] = [{}, { "sec-fetch-site": "same-origin" }, { origin: "http://127.0.0.1:3000" }];
  for (const h of ok) assert.equal(status(await checkAuth(H({ cookie, ...h }), TOKEN)), 200);
  const bad: Record<string, string>[] = [
    { "sec-fetch-site": "same-site" }, // 同主机不同端口(如 localhost 预览页)
    { "sec-fetch-site": "cross-site" },
    { origin: "http://127.0.0.1:18000" },
    { origin: "http://localhost:18000" },
    { origin: "null" },
  ];
  for (const h of bad) assert.equal(status(await checkAuth(H({ cookie, ...h }), TOKEN)), 401, JSON.stringify(h));
});

test("login", async () => {
  assert.equal((await login(TOKEN, TOKEN)).ok, true);
  assert.equal(status(await login("wrong", TOKEN)), 401);
  assert.equal(status(await login(null, TOKEN)), 401);
  assert.equal(status(await login(TOKEN, "short")), 503);
});

test("safeEqual", () => {
  assert.equal(safeEqual("a", "a"), true);
  assert.equal(safeEqual("a", "b"), false);
  assert.equal(safeEqual("a", "ab"), false);
});

test("session expiry is enforced server-side; forged exp rejected", async () => {
  const t0 = Date.parse("2026-01-01T00:00:00Z");
  const cookie = `${COOKIE_NAME}=${await sessionValue(TOKEN, t0)}`;
  assert.equal(status(await checkAuth(H({ cookie }), TOKEN, undefined, t0 + 3600_000)), 200);
  assert.equal(status(await checkAuth(H({ cookie }), TOKEN, undefined, t0 + 9 * 3600_000)), 401);
  // 把 exp 改大(保留原 MAC)必须失败
  const [exp, mac] = (await sessionValue(TOKEN, t0)).split(".");
  const forged = `${COOKIE_NAME}=${Number(exp) + 10 * 3600}.${mac}`;
  assert.equal(status(await checkAuth(H({ cookie: forged }), TOKEN, undefined, t0 + 9 * 3600_000)), 401);
  // token 轮换后旧会话失效
  assert.equal(status(await checkAuth(H({ cookie }), TOKEN + "rotated", undefined, t0 + 1000)), 401);
});

test("previewBase: preview host must differ from the portal cookie host", () => {
  assert.equal(previewBase("http://127.0.0.1:18000"), "http://localhost:18000");
  assert.equal(previewBase("http://127.0.0.1:18000/"), "http://localhost:18000");
  assert.equal(previewBase("http://[::1]:18000"), "http://localhost:18000");
  assert.equal(previewBase("http://localhost:18000"), "http://localhost:18000");
  assert.equal(previewBase("http://my-nlb.elb.amazonaws.com"), "http://my-nlb.elb.amazonaws.com");
  assert.equal(previewBase("http://portal.lan:18000", "portal.lan"), "http://localhost:18000");
  assert.equal(previewBase("not a url"), "not a url");
});

test("checkAuth reports which credential admitted the request", async () => {
  const cookie = `${COOKIE_NAME}=${await sessionValue(TOKEN)}`;
  const via = async (h: Record<string, string>) => {
    const r = await checkAuth(H(h), TOKEN);
    return r.ok ? r.via : r.status;
  };
  assert.equal(await via({ "x-portal-token": TOKEN }), "credential");
  assert.equal(await via({ authorization: `Bearer ${TOKEN}` }), "credential");
  assert.equal(await via({ cookie }), "session");
  // 有效 cookie + 无效凭据头:靠 cookie 放行,不是 credential
  assert.equal(await via({ cookie, "x-portal-token": "wrong" }), "session");
  assert.equal(await via({ cookie, authorization: "Bearer wrong" }), "session");
});
