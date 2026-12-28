// 沙盒 ID 格式:sandbox-api 用 uuid4().hex[:8] 生成(8 位小写 hex)。
// BFF 与页面共用,在拼上游 URL / 发起轮询前先校验。
export const SANDBOX_ID_RE = /^[0-9a-f]{8}$/;

export function isSandboxId(id: unknown): id is string {
  return typeof id === "string" && SANDBOX_ID_RE.test(id);
}
