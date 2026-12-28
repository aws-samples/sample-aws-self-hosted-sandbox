// 运行:npm test(node --test;直接跑 .ts 需 Node 22.18+)
import test from "node:test";
import assert from "node:assert/strict";
import { checkAuth, safeEqual } from "../lib/portalAuth.ts";

const TOKEN = "0123456789abcdef0123456789abcdef";

test("fail-closed when PORTAL_ACCESS_TOKEN unset, empty or too short", () => {
  for (const t of [undefined, "", "   ", "short"]) {
    const r = checkAuth({ cookie: t, header: t, authorization: `Bearer ${t}` }, t);
    assert.equal(r.ok, false);
    assert.equal(!r.ok && r.status, 503);
  }
});

test("no credentials / wrong credentials -> 401", () => {
  assert.deepEqual(checkAuth({}, TOKEN), {
    ok: false,
    status: 401,
    error: "unauthorized: missing or invalid portal token",
  });
  for (const c of [
    { cookie: "wrong" },
    { header: TOKEN + "x" },
    { authorization: "Bearer nope" },
    { authorization: TOKEN }, // 缺 Bearer 前缀
    { query: "wrong" },
  ]) {
    const r = checkAuth(c, TOKEN);
    assert.equal(!r.ok && r.status, 401);
  }
});

test("valid cookie / header / bearer pass", () => {
  assert.deepEqual(checkAuth({ cookie: TOKEN }, TOKEN), { ok: true });
  assert.deepEqual(checkAuth({ header: TOKEN }, TOKEN), { ok: true });
  assert.deepEqual(checkAuth({ authorization: `Bearer ${TOKEN}` }, TOKEN), { ok: true });
});

test("valid query token flags viaQuery", () => {
  assert.deepEqual(checkAuth({ query: TOKEN }, TOKEN), { ok: true, viaQuery: true });
});

test("safeEqual", () => {
  assert.equal(safeEqual("a", "a"), true);
  assert.equal(safeEqual("a", "b"), false);
  assert.equal(safeEqual("a", "ab"), false);
  assert.equal(safeEqual("", ""), true);
});
