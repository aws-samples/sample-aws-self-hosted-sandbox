#!/usr/bin/env bash
# Renders the real karpenter-crd chart with the values Terraform passes (karpenter.tf) and parses the
# result with a YAML parser: every CustomResourceDefinition must carry helm.sh/resource-policy: keep.
# Needs helm + network access (OCI pull) and PyYAML (a temporary venv is created if it is missing).
#   bash tests/karpenter-crd-keep.test.sh        # KARPENTER_CRD_VERSION=1.15.3 by default
set -euo pipefail
cd "$(dirname "$0")/.."
VER=${KARPENTER_CRD_VERSION:-1.15.3}
fail() { echo "FAIL: $*" >&2; exit 1; }
command -v helm >/dev/null || fail "helm is required"

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
py=python3
if ! python3 -c 'import yaml' 2>/dev/null; then
  python3 -m venv "$tmp/venv" >/dev/null && "$tmp/venv/bin/pip" -q install pyyaml >/dev/null 2>&1 \
    || fail "PyYAML is required (pip install pyyaml)"
  py="$tmp/venv/bin/python3"
fi
helm pull oci://public.ecr.aws/karpenter/karpenter-crd --version "$VER" --untar --untardir "$tmp" >/dev/null \
  || fail "cannot pull karpenter-crd $VER"

# same values as helm_release.karpenter_crd in karpenter.tf (asserted by the terraform test crd_release_keeps_crds)
cat >"$tmp/values.yaml" <<'YAML'
additionalAnnotations:
  helm.sh/resource-policy: keep
YAML

check() { # check <file> <expect-keep: yes|no>
  "$py" - "$1" "$2" <<'PY'
import sys, yaml
path, expect = sys.argv[1], sys.argv[2] == "yes"
crds = [d for d in yaml.safe_load_all(open(path)) if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition"]
assert crds, "no CRDs rendered"
names = sorted(d["metadata"]["name"] for d in crds)
for d in crds:
    keep = (d["metadata"].get("annotations") or {}).get("helm.sh/resource-policy") == "keep"
    assert keep == expect, "%s: keep=%s, expected %s" % (d["metadata"]["name"], keep, expect)
for must in ("nodepools.karpenter.sh", "nodeclaims.karpenter.sh", "ec2nodeclasses.karpenter.k8s.aws"):
    assert must in names, "missing CRD " + must
print("%d CRDs, keep=%s: %s" % (len(crds), expect, ", ".join(names)))
PY
}

helm template karpenter-crd "$tmp/karpenter-crd" --namespace karpenter -f "$tmp/values.yaml" >"$tmp/with.yaml"
check "$tmp/with.yaml" yes || fail "a CRD is rendered without helm.sh/resource-policy: keep"
# negative control: without the values the annotation is absent, so the check above is meaningful
helm template karpenter-crd "$tmp/karpenter-crd" --namespace karpenter >"$tmp/without.yaml"
check "$tmp/without.yaml" no || fail "negative control failed"
echo OK
