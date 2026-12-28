// 端到端:真实 `next dev` → 模拟上游 sandbox-api。断言未认证请求绝不到达上游(含 Host/跨源 cookie 场景),
// 认证请求带 admin Key 转发。运行:npm test(tsx --test)。
import test, { before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import net from "node:net";
import fs from "node:fs";
import path from "node:path";
import { spawn, type ChildProcess } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TOKEN = "0123456789abcdef0123456789abcdef";

const seen: { method?: string; url?: string; auth?: string; body: string }[] = [];
let clusterBody: unknown = { proxy_base: "" };
let upstream: http.Server;
let next: ChildProcess;
let port = 0;

const freePort = () =>
  new Promise<number>((resolve) => {
    const s = net.createServer().listen(0, "127.0.0.1", () => {
      const p = (s.address() as net.AddressInfo).port;
      s.close(() => resolve(p));
    });
  });

interface Resp {
  status: number;
  text: string;
  headers: http.IncomingHttpHeaders;
}
function call(
  method: string,
  urlPath: string,
  headers: Record<string, string> = {},
  body?: string,
): Promise<Resp> {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { host: "127.0.0.1", port, method, path: urlPath, headers: { host: `127.0.0.1:${port}`, ...headers } },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () =>
          resolve({ status: res.statusCode || 0, text: Buffer.concat(chunks).toString(), headers: res.headers }),
        );
      },
    );
    req.on("error", reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

async function startNext(env: Record<string, string>) {
  port = await freePort();
  next = spawn(
    process.execPath,
    [path.join(ROOT, "node_modules/next/dist/bin/next"), "dev", "-H", "127.0.0.1", "-p", String(port)],
    { cwd: ROOT, env: { ...process.env, ...env }, stdio: "ignore" },
  );
  for (let i = 0; i < 150; i++) {
    try {
      await call("GET", "/api/nonexistent");
      return;
    } catch {
      await new Promise((r) => setTimeout(r, 200));
    }
  }
  throw new Error("next dev did not come up");
}

before(async () => {
  upstream = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      seen.push({ method: req.method, url: req.url, auth: req.headers.authorization, body: Buffer.concat(chunks).toString() });
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify(req.url === "/admin/cluster" ? clusterBody : []));
    });
  });
  await new Promise<void>((r) => upstream.listen(0, "127.0.0.1", r));
  const upPort = (upstream.address() as net.AddressInfo).port;
  await startNext({
    SANDBOX_API_URL: `http://127.0.0.1:${upPort}`,
    SANDBOX_API_KEY: "test-admin-key",
    PORTAL_ACCESS_TOKEN: TOKEN,
    PORTAL_ALLOWED_HOSTS: "portal.lan",
    NEXT_TELEMETRY_DISABLED: "1",
  });
});

after(() => {
  next?.kill();
  upstream?.close();
});

const forwarded = () => seen.length;

test("unauthenticated requests are rejected and never reach upstream", async () => {
  const before = forwarded();
  assert.equal((await call("GET", "/api/sandboxes")).status, 401);
  assert.equal((await call("GET", "/api/cluster")).status, 401);
  assert.equal((await call("POST", "/api/sandboxes/abc/exec", { "content-type": "application/json" }, "{}")).status, 401);
  assert.equal((await call("DELETE", "/api/sandboxes/abc")).status, 401);
  assert.equal((await call("GET", `/api/sandboxes?token=${TOKEN}`)).status, 401); // URL 里的凭据无效
  assert.equal((await call("GET", "/api/sandboxes", { "x-portal-token": "wrong" })).status, 401);
  assert.equal((await call("GET", "/")).status, 401);
  assert.equal(forwarded(), before);
});

test("foreign Host is rejected even with valid token (rebinding / shared cookie domain)", async () => {
  const before = forwarded();
  for (const host of ["localhost:" + port, "evil.example.com"]) {
    const r = await call("GET", "/api/sandboxes", { host, "x-portal-token": TOKEN });
    assert.equal(r.status, 403, host);
  }
  assert.equal(forwarded(), before);
});

test("token header / bearer reach upstream with the admin key", async () => {
  for (const h of <Record<string, string>[]>[{ "x-portal-token": TOKEN }, { authorization: `Bearer ${TOKEN}` }]) {
    const before = forwarded();
    const r = await call("GET", "/api/sandboxes", h);
    assert.equal(r.status, 200);
    assert.equal(forwarded(), before + 1);
    assert.equal(seen.at(-1)?.url, "/admin/sandboxes");
    assert.equal(seen.at(-1)?.auth, "Bearer test-admin-key");
  }
});

test("login via POST form sets an HttpOnly session cookie (not the token); cookie works same-origin only", async () => {
  const form = `token=${TOKEN}`;
  const ct = { "content-type": "application/x-www-form-urlencoded" };
  // 跨源登录被拒
  const x = await call("POST", "/login", { ...ct, origin: "http://localhost:18000" }, form);
  assert.equal(x.status, 403);
  assert.equal((await call("POST", "/login", ct, "token=wrong")).status, 401);

  const r = await call("POST", "/login", { ...ct, origin: `http://127.0.0.1:${port}` }, form);
  assert.equal(r.status, 303);
  const setCookie = String(r.headers["set-cookie"]);
  assert.match(setCookie, /HttpOnly/i);
  assert.match(setCookie, /SameSite=strict/i);
  assert.ok(!setCookie.includes(TOKEN), "cookie must not contain the raw token");
  const cookie = setCookie.split(";")[0];

  const before = forwarded();
  // 同源(浏览器 same-origin fetch)可用
  const ok = await call("GET", "/api/sandboxes", { cookie, "sec-fetch-site": "same-origin" });
  assert.equal(ok.status, 200);
  assert.equal(forwarded(), before + 1);
  // 页面可访问
  assert.equal((await call("GET", "/", { cookie })).status, 200);
  // 来自同主机其他端口(如 localhost/127.0.0.1 上的租户预览页)的携 cookie 请求被拒,不到上游
  for (const h of <Record<string, string>[]>[{ "sec-fetch-site": "same-site" }, { origin: "http://127.0.0.1:18000" }]) {
    assert.equal((await call("GET", "/api/sandboxes", { cookie, ...h })).status, 401);
    assert.equal((await call("DELETE", "/api/sandboxes/abc", { cookie, ...h })).status, 401);
  }
  assert.equal(forwarded(), before + 1);
});

test("preview base never shares the portal cookie host (fallback and configured values)", async () => {
  const h = { "x-portal-token": TOKEN };
  const upPort = (upstream.address() as net.AddressInfo).port;
  const base = async () => JSON.parse((await call("GET", "/api/cluster", h)).text).body.proxy_base;
  clusterBody = { proxy_base: "" }; // 回退到 SANDBOX_API_URL=http://127.0.0.1:<port>
  assert.equal(await base(), `http://localhost:${upPort}`);
  clusterBody = { proxy_base: "http://127.0.0.1:18000" };
  assert.equal(await base(), "http://localhost:18000");
  clusterBody = { proxy_base: "http://my-nlb.example.com" };
  assert.equal(await base(), "http://my-nlb.example.com");
});

// ───────── #8:CSRF / DNS rebinding / ID 校验(经 cookie 会话,验证 guarded() 的同源证据与 ID 白名单)─────────

const ID = "abcd1234";
const same = { "sec-fetch-site": "same-origin" };
const jsonCT = { "content-type": "application/json" };

async function sessionCookie(): Promise<string> {
  const r = await call(
    "POST",
    "/login",
    { "content-type": "application/x-www-form-urlencoded", origin: `http://127.0.0.1:${port}` },
    `token=${TOKEN}`,
  );
  assert.equal(r.status, 303);
  return String(r.headers["set-cookie"]).split(";")[0];
}

test("every Route Handler export is wrapped in guarded() (all export forms)", () => {
  const walk = (d: string): string[] =>
    fs.readdirSync(d, { withFileTypes: true }).flatMap((e) =>
      e.isDirectory() ? walk(path.join(d, e.name)) : e.name === "route.ts" ? [path.join(d, e.name)] : [],
    );
  const routes = walk(path.join(ROOT, "app/api"));
  assert.ok(routes.length >= 8);
  const CONFIG = /^(dynamic|dynamicParams|revalidate|fetchCache|runtime|preferredRegion|maxDuration)$/;
  for (const f of routes) {
    const rel = path.relative(ROOT, f);
    const src = fs.readFileSync(f, "utf8");
    const exportLines = src.split("\n").filter((l) => /^\s*export\b/.test(l));
    assert.ok(exportLines.length > 0, rel);
    for (const line of exportLines) {
      const m = line.match(/^export const (\w+)\s*=\s*(.*)$/);
      if (m && CONFIG.test(m[1])) continue;
      assert.ok(
        m && /^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$/.test(m[1]) && /^guarded\s*[<(]/.test(m[2]),
        `${rel}: unguarded export: ${line.trim()}`,
      );
    }
    assert.ok(!/^\s*export\s*(\{|\*|default)/m.test(src), `${rel}: re-export/default not allowed`);
  }
});

test("authenticated session without same-origin evidence / cross-site / navigation / bad Host never reaches upstream", async () => {
  const cookie = await sessionCookie();
  const before = forwarded();
  const create = JSON.stringify({ image: "x" });
  const exec = '{"cmd":"id"}';
  // [名称, 方法, 路径, 头, body, 期望状态集合]
  const cases: Array<[string, string, string, Record<string, string>, string | undefined, number[]]> = [
    ["no evidence GET", "GET", "/api/stats", {}, undefined, [403]],
    ["no evidence download GET", "GET", `/api/sandboxes/${ID}/files?path=/etc/passwd`, {}, undefined, [403]],
    ["cookie + invalid x-portal-token, no other evidence", "GET", `/api/sandboxes/${ID}/files?path=/etc/passwd`, { "x-portal-token": "wrong" }, undefined, [403]],
    ["cookie + invalid Bearer, no other evidence", "POST", `/api/sandboxes/${ID}/exec`, { authorization: "Bearer wrong", ...jsonCT }, '{"cmd":"id"}', [403]],
    ["no evidence POST json", "POST", "/api/sandboxes", jsonCT, create, [403]],
    ["navigation (none) download GET", "GET", `/api/sandboxes/${ID}/files?path=/etc/passwd`, { "sec-fetch-site": "none" }, undefined, [403]],
    ["cross-site download GET", "GET", `/api/sandboxes/${ID}/files?path=/etc/passwd`, { "sec-fetch-site": "cross-site" }, undefined, [401, 403]],
    ["cross-site text/plain create", "POST", "/api/sandboxes",
      { "content-type": "text/plain", origin: "https://evil.example.com", "sec-fetch-site": "cross-site" }, create, [401, 403]],
    ["cross-origin json exec", "POST", `/api/sandboxes/${ID}/exec`, { ...jsonCT, origin: "https://evil.example.com" }, exec, [401, 403]],
    ["cross-site suspend", "POST", `/api/sandboxes/${ID}/suspend`, { "sec-fetch-site": "cross-site" }, undefined, [401, 403]],
    ["rebinding Host GET", "GET", "/api/sandboxes", { ...same, host: "evil.example.com:3000" }, undefined, [403]],
    ["rebinding Host POST", "POST", `/api/sandboxes/${ID}/exec`, { ...same, ...jsonCT, host: "evil.example.com:3000" }, exec, [403]],
    ["unknown custom Host + UI header", "GET", "/api/stats", { host: "other.lan:3000", "x-portal-request": "1" }, undefined, [403]],
    ["origin scheme mismatch", "POST", `/api/sandboxes/${ID}/suspend`, { origin: `https://127.0.0.1:${port}` }, undefined, [401, 403]],
    ["same-origin text/plain create", "POST", "/api/sandboxes", { ...same, "content-type": "text/plain" }, create, [415]],
    ["same-origin text/plain exec", "POST", `/api/sandboxes/${ID}/exec`, { ...same, "content-type": "text/plain" }, exec, [415]],
    ["same-origin invalid JSON exec", "POST", `/api/sandboxes/${ID}/exec`, { ...same, ...jsonCT }, "{not json", [400]],
    ["same-origin non-object JSON create", "POST", "/api/sandboxes", { ...same, ...jsonCT }, "[1]", [400]],
    ["same-origin text/plain upload", "PUT", `/api/sandboxes/${ID}/files?path=/tmp/x`, { ...same, "content-type": "text/plain" }, '{"content_b64":"QQ=="}', [415]],
  ];
  for (const [name, method, p, headers, body, want] of cases) {
    const h: Record<string, string> = { cookie, ...headers };
    if (body !== undefined) h["content-length"] = String(Buffer.byteLength(body));
    const r = await call(method, p, h, body);
    assert.ok(want.includes(r.status), `${name}: got ${r.status} ${r.text}`);
  }
  assert.equal(forwarded(), before, `upstream saw: ${JSON.stringify(seen.slice(before))}`);
});

test("invalid / encoded sandbox IDs are rejected at the BFF and never reach upstream", async () => {
  const cookie = await sessionCookie();
  const before = forwarded();
  const bad = [
    "abc", "ABCD1234", "abcd123", "abcd12345", "abcdefgh", "..", "%2e%2e",
    `${ID}%2Ffiles%3Fpath%3D%2Fetc%2Fpasswd`, // 解码后 abcd1234/files?path=/etc/passwd
    `${ID}%2f..%2f..%2fadmin%2fsandboxes`,
    `${ID}%3Fx%3D1`, `${ID}%20`, `${ID}%00`,
  ];
  for (const id of bad) {
    const reqs: Array<[string, string, string?]> = [
      ["GET", `/api/sandboxes/${id}`],
      ["DELETE", `/api/sandboxes/${id}`],
      ["POST", `/api/sandboxes/${id}/suspend`],
      ["POST", `/api/sandboxes/${id}/resume`],
      ["POST", `/api/sandboxes/${id}/exec`, '{"cmd":"id"}'],
      ["GET", `/api/sandboxes/${id}/files?path=/etc/passwd`],
      ["PUT", `/api/sandboxes/${id}/files?path=/tmp/x`, '{"content_b64":"QQ=="}'],
      ["GET", `/api/events?id=${id}`],
    ];
    for (const [method, p, body] of reqs) {
      const h: Record<string, string> = { cookie, ...same };
      if (body !== undefined) Object.assign(h, jsonCT, { "content-length": String(Buffer.byteLength(body)) });
      const r = await call(method, p, h, body);
      // 400 = BFF 校验拒绝;含编码斜杠/点段的路径 Next 路由层可能直接 404 或 308 归一化,同样不得到达上游
      assert.ok([400, 404, 308].includes(r.status), `${method} ${p}: got ${r.status}`);
    }
    // 明确的非编码非法 ID 必须是 BFF 的 400(而不是碰巧 404)
    if (/^[A-Za-z0-9]+$/.test(id)) {
      assert.equal((await call("GET", `/api/sandboxes/${id}`, { cookie, ...same })).status, 400, id);
    }
  }
  assert.equal(forwarded(), before, `upstream saw: ${JSON.stringify(seen.slice(before))}`);
});

test("/api/events: an empty or invalid id is rejected, omission still works", async () => {
  const cookie = await sessionCookie();
  const before = forwarded();
  for (const q of ["?id=", "?id=&limit=5", "?limit=5&id=", "?id=%20", "?id=zzzz"]) {
    const r = await call("GET", `/api/events${q}`, { cookie, ...same });
    assert.equal(r.status, 400, q);
  }
  assert.equal(forwarded(), before);
  assert.equal((await call("GET", "/api/events?limit=5", { cookie, ...same })).status, 200);
  assert.equal((await call("GET", "/api/events", { cookie, ...same })).status, 200);
  assert.deepEqual(seen.slice(before).map((x) => x.url), ["/admin/events?limit=5", "/admin/events?limit=100"]);
});

test("valid ID requests with same-origin evidence are forwarded with the admin key", async () => {
  const cookie = await sessionCookie();
  const before = forwarded();
  const h = { cookie, ...same };
  assert.equal((await call("POST", `/api/sandboxes/${ID}/suspend`, h)).status, 200);
  assert.equal((await call("POST", `/api/sandboxes/${ID}/resume`, { cookie, origin: `http://127.0.0.1:${port}` })).status, 200);
  assert.equal((await call("DELETE", `/api/sandboxes/${ID}`, h)).status, 200);
  assert.equal((await call("GET", `/api/sandboxes/${ID}/files?path=/tmp/a`, h)).status, 200);
  assert.equal((await call("GET", `/api/events?id=${ID}&limit=5`, h)).status, 200);
  const body = '{"cmd":"id"}';
  const r = await call("POST", `/api/sandboxes/${ID}/exec`,
    { ...h, "content-type": "application/json; charset=utf-8", "content-length": String(body.length) }, body);
  assert.equal(r.status, 200);
  const got = seen.slice(before);
  assert.deepEqual(
    got.map((x) => `${x.method} ${x.url}`),
    [
      `POST /sandboxes/${ID}/suspend`,
      `POST /sandboxes/${ID}/resume`,
      `DELETE /sandboxes/${ID}`,
      `GET /sandboxes/${ID}/files?path=%2Ftmp%2Fa`,
      `GET /admin/events?limit=5&id=${ID}`,
      `POST /sandboxes/${ID}/exec`,
    ],
  );
  assert.ok(got.every((x) => x.auth === "Bearer test-admin-key"));
  assert.equal(got[5].body, body);
});

test("plain-HTTP custom hostname works via the UI header (no Sec-Fetch-Site/Origin)", async () => {
  const cookie = await sessionCookie();
  const host = `portal.lan:${port}`;
  const before = forwarded();
  let r = await call("GET", `/api/sandboxes/${ID}/files?path=/tmp/a`, { host, cookie, "x-portal-request": "1" });
  assert.equal(r.status, 200, r.text);
  r = await call("GET", `/api/sandboxes/${ID}/files?path=/tmp/a`, { host, cookie });
  assert.equal(r.status, 403);
  assert.equal(forwarded(), before + 1);
});

test("near-limit upload (10 MiB raw ≈ 13.3 MiB base64) is forwarded intact", async () => {
  const cookie = await sessionCookie();
  const before = forwarded();
  const b64 = Buffer.alloc(10 * 1024 * 1024, 0x41).toString("base64");
  const body = JSON.stringify({ content_b64: b64 });
  const r = await call(
    "PUT",
    `/api/sandboxes/${ID}/files?path=%2Ftmp%2Fbig`,
    { cookie, ...same, ...jsonCT, "content-length": String(Buffer.byteLength(body)) },
    body,
  );
  assert.equal(r.status, 200, r.text);
  assert.equal(forwarded(), before + 1);
  assert.equal((JSON.parse(seen.at(-1)!.body) as { content_b64: string }).content_b64, b64);
});
