// 详情页与 BFF 共用的 ID 白名单。页面对非法 ID 不轮询(见 app/sandboxes/[id]/page.tsx validId)。
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { isSandboxId } from "../lib/sandboxId.ts";

test("isSandboxId accepts only 8 lowercase hex chars", () => {
  assert.equal(isSandboxId("abcd1234"), true);
  assert.equal(isSandboxId("00000000"), true);
  for (const bad of ["", "abc", "ABCD1234", "abcd12345", "abcd123g", "abcd1234/files", "abcd1234?x=1",
    "abcd1234\n", "../..", "abcd1234%2Ffiles", undefined, null, 12345678]) {
    assert.equal(isSandboxId(bad), false, String(bad));
  }
});

test("detail page gates polling and actions on isSandboxId", () => {
  const src = fs.readFileSync(new URL("../app/sandboxes/[id]/page.tsx", import.meta.url), "utf8");
  assert.match(src, /const validId = isSandboxId\(id\)/);
  assert.match(src, /refresh = useCallback\(async \(\) => \{\s*if \(!validId\)/);
  assert.match(src, /refresh\(\);\s*if \(!validId\) return;\s*const t = setInterval/);
  assert.match(src, /const act = async[^\n]*\n\s*if \(!validId\) return;/);
});
