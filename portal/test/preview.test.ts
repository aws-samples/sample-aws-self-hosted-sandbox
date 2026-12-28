// canonicalPreview:控制面签发的 {url, isolated} 是唯一权威的预览结果(Continuum #7)。
import test from "node:test";
import assert from "node:assert/strict";
import { canonicalPreview } from "../lib/previewBase.ts";

test("isolated absolute url is kept as-is together with the isolated flag", () => {
  const r = canonicalPreview(
    { url: "https://sb1-80.preview.example.net/?token=v1.1.abc", isolated: true },
    "http://127.0.0.1:18000",
  );
  assert.deepEqual(r, { url: "https://sb1-80.preview.example.net/?token=v1.1.abc", isolated: true });
});

test("relative /s/ path gets the (cookie-host normalized) control-plane base, never the portal origin", () => {
  const r = canonicalPreview({ url: "/s/sb1/80/?x=1", isolated: false }, "http://127.0.0.1:18000");
  assert.deepEqual(r, { url: "http://localhost:18000/s/sb1/80/?x=1", isolated: false });
});

test("absolute url on a portal cookie host is rewritten to localhost", () => {
  const r = canonicalPreview({ url: "http://127.0.0.1:18000/s/sb1/80/", isolated: false }, "http://x");
  assert.equal(r.url, "http://localhost:18000/s/sb1/80/");
});

test("isolated defaults to false unless the signed result says true", () => {
  assert.equal(canonicalPreview({ url: "https://a-1.p.net/" }, "http://x").isolated, false);
  assert.equal(canonicalPreview({ url: "https://a-1.p.net/", isolated: "true" }, "http://x").isolated, false);
});

test("missing url is an error", () => {
  assert.throws(() => canonicalPreview({}, "http://x"));
});
