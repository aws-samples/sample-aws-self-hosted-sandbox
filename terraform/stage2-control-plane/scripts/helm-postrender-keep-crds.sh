#!/usr/bin/env bash
# Helm post-renderer: add `helm.sh/resource-policy: keep` to every CustomResourceDefinition in the
# rendered manifests, so `helm uninstall` / removing the release never deletes the CRDs (and, with
# them, every custom resource of that kind). Reads the rendered YAML on stdin, writes it to stdout.
# Used by helm_release.karpenter_crd (terraform/stage2-control-plane/karpenter.tf).
set -euo pipefail

awk '
function flush(   n, i, out, in_meta, done, line) {
  if (doc == "") return
  if (doc !~ /(^|\n)kind: CustomResourceDefinition[ \t]*(\n|$)/ || doc ~ /helm\.sh\/resource-policy:/) {
    printf "%s", doc; doc = ""; return
  }
  n = split(doc, lines, "\n")
  out = ""; in_meta = 0; done = 0
  for (i = 1; i <= n; i++) {
    line = lines[i]
    if (i == n && line == "") break
    out = out line "\n"
    if (!done && line ~ /^metadata:[ \t]*$/) { in_meta = 1; continue }
    if (in_meta && !done) {
      if (line ~ /^  annotations:[ \t]*$/) { out = out "    helm.sh/resource-policy: keep\n"; done = 1 }
      else if (line ~ /^[^ \t]/) {
        # metadata ended without annotations: add the block right after "metadata:"
        in_meta = 0
      }
    }
  }
  if (!done) {
    # no annotations key: insert one directly under "metadata:"
    sub(/(^|\n)metadata:[ \t]*\n/, "&  annotations:\n    helm.sh/resource-policy: keep\n", out)
  }
  printf "%s", out; doc = ""
}
/^---[ \t]*$/ { flush(); print; next }
{ doc = doc $0 "\n" }
END { flush() }
'
