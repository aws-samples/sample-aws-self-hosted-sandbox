// 端到端:真实 `next dev` → 模拟上游 sandbox-api。断言未认证请求绝不到达上游(含 Host/跨源 cookie 场景),
// 认证请求带 admin Key 转发。运行:npm test(tsx --test)。
import test, { before, after } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import net from "node:net";
import path from "node:path";
import { spawn, type ChildProcess } from "node:child_process";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TOKEN = "0123456789abcdef0123456789abcdef";

const seen: { url?: string; auth?: string }[] = [];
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
    seen.push({ url: req.url, auth: req.headers.authorization });
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify(req.url === "/admin/cluster" ? clusterBody : []));
  });
  await new Promise<void>((r) => upstream.listen(0, "127.0.0.1", r));
  const upPort = (upstream.address() as net.AddressInfo).port;
  await startNext({
    SANDBOX_API_URL: `http://127.0.0.1:${upPort}`,
    SANDBOX_API_KEY: "test-admin-key",
    PORTAL_ACCESS_TOKEN: TOKEN,
    PORTAL_ALLOWED_HOSTS: "",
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
