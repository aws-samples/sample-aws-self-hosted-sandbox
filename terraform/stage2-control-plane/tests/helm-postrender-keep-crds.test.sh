#!/usr/bin/env bash
# Tests for scripts/helm-postrender-keep-crds.sh (run: bash tests/helm-postrender-keep-crds.test.sh).
# Also checks every CRD in the real karpenter-crd chart when `helm` and network access are available
# (set SKIP_CHART=1 to skip that part).
set -euo pipefail
cd "$(dirname "$0")/.."
S=scripts/helm-postrender-keep-crds.sh
fail() { echo "FAIL: $*" >&2; exit 1; }

# 1) CRD with an annotations block, CRD without one, a non-CRD document, and an already-kept CRD
out=$(bash "$S" <<'YAML'
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  annotations:
    controller-gen.kubebuilder.io/version: v0.20.1
  name: a.example.com
spec:
  group: example.com
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: b.example.com
  labels:
    x: y
spec:
  group: example.com
---
apiVersion: v1
kind: ConfigMap
metadata:
  annotations:
    keep: me
  name: not-a-crd
data:
  k: v
---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  annotations:
    helm.sh/resource-policy: keep
  name: c.example.com
spec:
  group: example.com
YAML
)
[ "$(grep -c 'helm.sh/resource-policy: keep' <<<"$out")" = 3 ] || fail "expected exactly 3 keep annotations (a, b, c)"
python3 - "$out" <<'PY' || fail "annotation not attached to the right documents"
import sys
docs=[d for d in sys.argv[1].split('\n---\n') if d.strip()]
by={}
for d in docs:
    name=[l.split(': ',1)[1] for l in d.splitlines() if l.startswith('  name: ')][0]
    by[name]=d
assert 'helm.sh/resource-policy: keep' in by['a.example.com']
assert 'helm.sh/resource-policy: keep' in by['b.example.com']
assert by['b.example.com'].count('annotations:')==1 and 'labels:' in by['b.example.com']
assert 'helm.sh/resource-policy' not in by['not-a-crd'], 'ConfigMap must not be annotated'
assert by['c.example.com'].count('helm.sh/resource-policy')==1
PY

# 2) idempotent
twice=$(bash "$S" <<<"$out")
[ "$twice" = "$out" ] || fail "post-renderer is not idempotent"

# 3) the real chart: every CRD (incl. capacitybuffers.autoscaling.x-k8s.io) gets the annotation
if [ "${SKIP_CHART:-0}" != 1 ] && command -v helm >/dev/null; then
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  if helm pull oci://public.ecr.aws/karpenter/karpenter-crd --version "${KARPENTER_CRD_VERSION:-1.15.3}" --untar --untardir "$tmp" >/dev/null 2>&1; then
    helm template karpenter-crd "$tmp/karpenter-crd" --namespace karpenter | bash "$S" >"$tmp/out.yaml"
    crds=$(grep -c '^kind: CustomResourceDefinition' "$tmp/out.yaml")
    kept=$(grep -c 'helm.sh/resource-policy: keep' "$tmp/out.yaml")
    [ "$crds" -ge 1 ] && [ "$crds" = "$kept" ] || fail "chart: $crds CRDs but $kept keep annotations"
    grep -q 'name: capacitybuffers.autoscaling.x-k8s.io' "$tmp/out.yaml" || fail "capacitybuffers CRD missing from chart output"
    echo "chart: $crds/$crds CRDs annotated"
  else
    echo "skip chart check (cannot pull chart)"
  fi
fi
echo "OK"
