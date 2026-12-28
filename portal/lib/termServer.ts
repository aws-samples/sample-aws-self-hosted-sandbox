// 交互式 Web Terminal —— 在沙盒 guest 内起一个"PTY over WebSocket"服务,自带 xterm.js 页面。
//
// 设计:不改 node-agent、不重建 rootfs。guest 的 python3 自带 pty + 完整 stdlib,足以实现一个
// 极简 WebSocket 服务(握手 + 帧编解码)驱动一个 bash PTY。浏览器经端口暴露反代
// (/s/{id}/{port}/,已支持 WebSocket 透传)连上它,即得一个真实交互式终端。
//
// 页面 /  → xterm.js 终端;WS /ws → 后端 PTY。控制面/node-agent 只做字节透传,
// 由这个 guest 服务自己做 WS 帧解析。
//
// 鉴权(PTY 是 root shell,/s/ 反代本身不按租户隔离,不能把它当作访问控制):
//   1. 每次启动由 Portal 生成一次性随机 secret(经已鉴权的 exec 通道经环境变量传入 guest),
//      WS 握手完成后必须先收到一帧等于该 secret 的消息才会 fork PTY(常量时间比较,10s 超时);
//      secret 只放在页面 URL 的 #fragment 里(不会发给反代/服务端日志),页面 JS 读取后立即从地址栏清除。
//   2. WS 握手必须带 Origin 且等于启动时传入的预览 origin(防跨站 WebSocket 劫持)。
//   3. 缺 secret / 缺 origin 时服务拒绝启动;监听地址默认 127.0.0.1,仅在经 /s/ 反代访问时
//      由 Portal 显式传 0.0.0.0(反代从宿主机经 guest IP 连入,loopback 不可达)。

const TERM_PY = String.raw`
import os, pty, select, socket, struct, base64, hashlib, hmac, threading, sys, time

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 7682
ALLOWED_ORIGIN = (sys.argv[2] if len(sys.argv) > 2 else "").strip().lower()
BIND = sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1"
SECRET = os.environ.pop("TERM_SECRET", "").encode()  # pop:不让 bash 子进程继承
LAUNCH_ID = os.environ.pop("TERM_LAUNCH_ID", "")  # 启动器据此确认"就绪的是本次启动的进程"
AUTH_TIMEOUT_S = float(os.environ.pop("TERM_AUTH_TIMEOUT_S", "10"))
TTL_S = int(os.environ.pop("TERM_TTL_S", "120"))  # secret 有效期:超时未被使用 → 进程退出
_used = False  # secret 单次有效:一旦有连接认证成功即作废
_lock = threading.Lock()
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"  # WebSocket 握手魔术串

HTML = ("""<!doctype html><html><head><meta charset=utf-8><title>sandbox terminal</title>
<link rel=stylesheet href=https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.min.css>
<script src=https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.min.js></script>
<style>html,body{margin:0;height:100%;background:#0b0d10}#t{height:100%;padding:6px}</style>
</head><body><div id=t></div><script>
function boot(){
  if(typeof Terminal==='undefined'){return setTimeout(boot,50);}  // 等 CDN 就绪
  var term=new Terminal({fontSize:13,theme:{background:'#0b0d10'},cursorBlink:true});
  term.open(document.getElementById('t'));
  var proto=location.protocol==='https:'?'wss':'ws';
  var base=location.pathname.replace(/[/]$/,'');
  var ws=new WebSocket(proto+'://'+location.host+base+'/ws'+location.search);
  ws.binaryType='arraybuffer';
  ws.onmessage=function(e){term.write(new Uint8Array(e.data))};
  term.onData(function(d){ws.send(d)});
  var k=location.hash.slice(1);  // secret 只在 #fragment,发送后立即从地址栏清除
  history.replaceState(null,'',location.pathname+location.search);
  ws.onopen=function(){ws.send(k);term.focus()};
  ws.onclose=function(){term.write('\\r\\n[connection closed]\\r\\n')};
}
boot();  // 立即启动(脚本在 body 末尾,DOM 已就绪;Terminal 未定义则轮询等待)
</script></body></html>""").encode("utf-8")


def ws_accept(key):
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def ws_send(conn, data):
    # server->client 二进制帧(不 mask),支持 <126 / 16bit / 64bit 长度
    n = len(data)
    if n < 126:
        hdr = struct.pack("!BB", 0x82, n)
    elif n < 65536:
        hdr = struct.pack("!BBH", 0x82, 126, n)
    else:
        hdr = struct.pack("!BBQ", 0x82, 127, n)
    conn.sendall(hdr + data)


def ws_recv_frames(conn, buf):
    # 解析 client->server 帧(必 mask),返回 (payloads, remaining_buf, closed)
    out = []
    while True:
        if len(buf) < 2:
            return out, buf, False
        b0, b1 = buf[0], buf[1]
        opcode = b0 & 0x0F
        masked = b1 & 0x80
        ln = b1 & 0x7F
        idx = 2
        if ln == 126:
            if len(buf) < 4: return out, buf, False
            ln = struct.unpack("!H", buf[2:4])[0]; idx = 4
        elif ln == 127:
            if len(buf) < 10: return out, buf, False
            ln = struct.unpack("!Q", buf[2:10])[0]; idx = 10
        need = idx + (4 if masked else 0) + ln
        if len(buf) < need:
            return out, buf, False
        mask = buf[idx:idx+4] if masked else b"\x00\x00\x00\x00"
        idx += 4 if masked else 0
        payload = bytearray(buf[idx:idx+ln])
        for i in range(ln):
            payload[i] ^= mask[i % 4]
        buf = buf[need:]
        if opcode == 0x8:  # close
            return out, buf, True
        if opcode in (0x1, 0x2, 0x0):
            out.append(bytes(payload))


def handle(conn):
    global _used
    req = b""
    hdr_deadline = time.time() + AUTH_TIMEOUT_S  # 读请求头的绝对时限(非空闲超时),防慢速发送
    try:
        while b"\r\n\r\n" not in req:
            left = hdr_deadline - time.time()
            if left <= 0: conn.close(); return
            conn.settimeout(left)
            c = conn.recv(4096)
            if not c: conn.close(); return
            req += c
            if len(req) > 16384: conn.close(); return
    except OSError:
        conn.close(); return
    head = req.split(b"\r\n\r\n", 1)[0].decode(errors="replace")
    lines = head.split("\r\n")
    path = lines[0].split(" ")[1] if lines else "/"
    headers = {}
    for l in lines[1:]:
        if ":" in l:
            k, v = l.split(":", 1); headers[k.strip().lower()] = v.strip()

    if headers.get("upgrade", "").lower() != "websocket":
        # 普通 HTTP → 返回 xterm 页面
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                     b"Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n"
                     b"X-Frame-Options: DENY\r\nContent-Security-Policy: frame-ancestors 'none'\r\n"
                     b"Content-Length: " + str(len(HTML)).encode() + b"\r\n\r\n" + HTML)
        conn.close(); return

    # WebSocket 握手:先校验 Origin(浏览器必带),不匹配直接 403
    if _used or headers.get("origin", "").strip().lower() != ALLOWED_ORIGIN:
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        conn.close(); return
    key = headers.get("sec-websocket-key", "")
    resp = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Accept: " + ws_accept(key) + "\r\n\r\n")
    conn.sendall(resp.encode())

    # 首帧必须是 secret,通过后才 fork PTY
    buf = b""
    pending = []
    deadline = time.time() + AUTH_TIMEOUT_S  # 总时限,防慢速发送长期占线程
    try:
        while not pending:
            left = deadline - time.time()
            if left <= 0: conn.close(); return
            conn.settimeout(left)
            d = conn.recv(4096)
            if not d: conn.close(); return
            buf += d
            if len(buf) > 4096: conn.close(); return
            frames, buf, closed = ws_recv_frames(conn, buf)
            if closed: conn.close(); return
            pending = frames
    except OSError:
        conn.close(); return
    if not hmac.compare_digest(pending[0], SECRET):
        conn.close(); return
    with _lock:  # 单次使用:认证成功即作废,重放/并发的第二个连接被拒
        if _used: conn.close(); return
        _used = True
    pending = pending[1:]

    # 起 PTY 跑 bash(secret 已作废:此后任何异常都必须让进程退出,不能带着端口残留)
    try:
        pid, master = pty.fork()
    except Exception:
        os._exit(1)
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execv("/bin/bash", ["/bin/bash"])
        os._exit(1)

    try:
        conn.setblocking(False)
        for f in pending:
            os.write(master, f)
        while True:
            r, _, _ = select.select([conn, master], [], [], 60)
            if conn in r:
                try:
                    d = conn.recv(65536)
                except BlockingIOError:
                    d = b""
                if d == b"":
                    # 可能是非阻塞暂时无数据;用 exception 区分不便,这里靠对端关闭时 recv 返回 b""
                    try:
                        peek = conn.recv(1, socket.MSG_PEEK)
                        if peek == b"": break
                    except BlockingIOError:
                        pass
                else:
                    buf += d
                    frames, buf, closed = ws_recv_frames(conn, buf)
                    for f in frames:
                        os.write(master, f)
                    if closed: break
            if master in r:
                try:
                    out = os.read(master, 65536)
                except OSError:
                    break
                if not out: break
                ws_send(conn, out)
    finally:
        try: os.close(master)
        except OSError: pass
        try: os.kill(pid, 9)
        except OSError: pass
        conn.close()
        os._exit(0)  # 会话结束即退出服务;再次使用需 Portal 重新启动(新 secret)


def main():
    if len(SECRET) < 32 or not ALLOWED_ORIGIN:
        sys.exit("term-server: TERM_SECRET (>=32 chars) and allowed origin (argv[2]) are required")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((BIND, PORT))
    s.listen(8)
    print("term-server on", BIND, PORT, "ready", LAUNCH_ID, flush=True)

    def _expire():
        with _lock:
            if not _used:
                os._exit(0)
    t = threading.Timer(TTL_S, _expire)
    t.daemon = True
    t.start()
    while True:
        try:
            conn, _ = s.accept()
        except Exception:
            continue
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


main()
`.trim();

/** 生成一次性终端 secret(256 bit,64 位 hex)。用 hex 而非 base64url:浏览器端 Buffer polyfill 不支持后者。 */
export function newTermSecret(): string {
  const raw = globalThis.crypto.getRandomValues(new Uint8Array(32));
  return Array.from(raw, (b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * 返回在 guest 内写入 term-server.py 并后台启动的 shell 命令(端口默认 TERMINAL_PORT)。
 * secret 经环境变量传入(不落盘、不进 argv);allowedOrigin 为浏览器打开终端页面的 origin
 * (如 http://nlb:8000),WS 握手 Origin 必须与之完全一致。重复启动会先结束旧进程,
 * 保证新 secret 生效。服务经 /s/ 反代访问,故显式绑 0.0.0.0(反代经 guest IP 连入)。
 * secret 单次有效、120s 内未使用即退出;会话结束服务即退出。命令会等待服务真正监听:
 * 绑定失败(端口占用等)时打印日志并以非零退出,不会假报成功。脚本先写临时文件再 mv 原子安装,
 * 安装失败立即非零退出;就绪判定要求日志里出现本次 launchId,旧脚本/旧进程无法满足。
 */
export function termServerCommand(secret: string, allowedOrigin: string, port = TERMINAL_PORT): string {
  if (!/^[A-Za-z0-9_-]{32,}$/.test(secret)) throw new Error("invalid terminal secret");
  if (!/^https?:\/\/[A-Za-z0-9.\-:[\]]+$/.test(allowedOrigin)) throw new Error("invalid terminal origin");
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("invalid terminal port");
  const b64 = Buffer.from(TERM_PY, "utf-8").toString("base64");
  const py = "/usr/local/bin/python3";
  const launchId = newTermSecret().slice(0, 16);  // 本次启动标识:就绪行必须带它,旧脚本/旧进程无法冒充
  const tmp = `/tmp/.term-server.${launchId}.py`;
  const log = `/tmp/term-${port}.log`;
  // 先结束旧 term-server(含旧版无鉴权进程):按 cmdline 以解释器路径开头精确匹配,不会误杀本 shell。
  const killOld =
    `for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null | grep -q '^${py} /tmp/term-server.py' && kill \${p#/proc/}; done 2>/dev/null; sleep 0.3; `;
  return (
    // 原子安装:先写本次专用临时文件再 mv;任何一步失败即中止,绝不回退去跑旧脚本
    // umask 只作用于安装子 shell,不泄漏给 term-server 及其 PTY 里的用户 shell
    `{ (umask 077; echo ${b64} | base64 -d > ${tmp}) && mv -f ${tmp} /tmp/term-server.py; } || ` +
    `{ rm -f ${tmp}; echo "terminal server install failed"; exit 1; }; ` +
    killOld +
    `rm -f ${log}; ` +
    `(TERM_SECRET=${secret} TERM_LAUNCH_ID=${launchId} setsid ${py} /tmp/term-server.py ${port} ${allowedOrigin} 0.0.0.0 ` +
    `>${log} 2>&1 &) ; ` +
    `for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do ` +
    `grep -q 'ready ${launchId}' ${log} 2>/dev/null && break; sleep 0.25; done; ` +
    `if grep -q 'ready ${launchId}' ${log} 2>/dev/null; then echo "terminal server on :${port}"; ` +
    `else echo "terminal server failed to start:"; cat ${log}; exit 1; fi`
  );
}

/**
 * 终端端口。注意不是 7681:旧版(无鉴权)终端服务监听 7681,可能仍在已部署/已恢复的 guest 内运行;
 * 控制面网关默认拒绝代理 7681(PROXY_DENY_PORTS),新版换端口让二者不冲突。
 */
export const TERMINAL_PORT = 7682;

/**
 * 终端 secret 与 PTY 流量都在该 origin 上传输,非本机回环必须 HTTPS/WSS。
 * 明文 HTTP 仅在回环(port-forward)放行;确需明文(自担风险)设 NEXT_PUBLIC_TERMINAL_ALLOW_PLAINTEXT=1。
 */
/**
 * 终端页目前与所有租户的预览页共用 /s/ 同一 origin:同源的预览页面(service worker、同源脚本)
 * 可读取终端页 URL 中的一次性 secret。在提供独立终端 origin(Continuum #7)前默认禁用终端;
 * 运维方确认风险后显式设 NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN=1 开启。
 * 返回 null 表示允许启动,否则返回给用户看的原因。
 */
export function terminalLaunchBlockReason(
  origin: string,
  opts: { isolatedOrigin?: boolean; allowSharedOrigin?: boolean; allowPlaintext?: boolean } = {},
): string | null {
  // isolatedOrigin(Continuum #7):控制面 /admin/cluster 的 preview_isolated。
  // false = 预览页被网关 CSP sandbox 成 opaque origin,浏览器 WS 握手 Origin 为 "null",
  // 终端的 Origin 校验必然失败 → 直接给出原因(allowSharedOrigin 也救不了)。
  if (opts.isolatedOrigin === false) {
    return (
      "终端需要独立预览 origin:当前预览页被网关 CSP sandbox(opaque origin),终端的 Origin 校验无法通过。" +
      "请在控制面设 PREVIEW_DOMAIN 与 PREVIEW_DOMAIN_IS_PUBLIC_SUFFIX=1(见 docs/deploy.md)。"
    );
  }
  if (!opts.isolatedOrigin && !opts.allowSharedOrigin) {
    return (
      "终端默认禁用:终端页与租户预览共用同一 origin(/s/),同源预览页面(如 service worker)可窃取终端凭证。" +
      "提供独立终端 origin 前,运维方确认风险后可在 Portal 环境设 NEXT_PUBLIC_TERMINAL_ALLOW_SHARED_ORIGIN=1 开启。"
    );
  }
  if (!terminalOriginAllowed(origin, opts.allowPlaintext)) {
    return "终端需要 HTTPS(预览入口为明文 HTTP 且非本机回环);请在控制面设 PROXY_BASE_URL=https://…,或经 localhost port-forward 访问。";
  }
  return null;
}

export function terminalOriginAllowed(origin: string, allowPlaintext = false): boolean {
  let u: URL;
  try {
    u = new URL(origin);
  } catch {
    return false;
  }
  if (u.protocol === "https:") return true;
  if (u.protocol !== "http:") return false;
  if (["localhost", "127.0.0.1", "[::1]"].includes(u.hostname)) return true;
  return allowPlaintext;
}
