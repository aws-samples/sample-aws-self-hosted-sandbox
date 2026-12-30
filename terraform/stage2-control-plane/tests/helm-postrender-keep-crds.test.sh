#!/usr/bin/env bash
# Tests for scripts/helm-postrender-keep-crds.py (run: bash tests/helm-postrender-keep-crds.test.sh).
# Also checks every CRD of the real karpenter-crd chart when `helm` and network access are available
# (SKIP_CHART=1 skips that part). Requires python3 (stdlib only; PyYAML is used for extra checks if present).
set -uo pipefail
cd "$(dirname "$0")/.."
S=scripts/helm-postrender-keep-crds.py
fail() { echo "FAIL: $*" >&2; exit 1; }

crd() { # crd <name> <metadata-body...>  -> one CRD document
  local name=$1; shift
  printf -- '---\napiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata:\n'
  printf '%s\n' "$@"
  printf 'spec:\n  group: example.com\n'
}

check_ok() { # check_ok <label> <input> -> asserts exit 0, every CRD has keep once in metadata.annotations
  local label=$1 input=$2 out
  out=$(python3 "$S" <<<"$input") || fail "$label: renderer failed: $(python3 "$S" <<<"$input" 2>&1 >/dev/null)"
  python3 - "$label" "$out" <<'PY' || fail "$label: wrong result"
import re, sys
label, out = sys.argv[1], sys.argv[2]
for d in [d for d in re.split(r'(?m)^---\s*$', out) if d.strip()]:
    if not re.search(r'(?m)^kind:\s*["\']?CustomResourceDefinition', d):
        continue
    assert d.count('helm.sh/resource-policy: keep') == 1, 'keep count in:\n' + d
    assert len(re.findall(r'(?m)^ +annotations:', d)) == 1, 'duplicate annotations key in:\n' + d
    assert len(re.findall(r'(?m)^metadata:', d)) == 1
    try:
        import yaml
        y = yaml.safe_load(d)
        assert y['metadata']['annotations']['helm.sh/resource-policy'] == 'keep'
    except ImportError:
        pass
PY
}

check_fails() { # check_fails <label> <input> -> asserts non-zero exit and no stdout
  local label=$1 input=$2 out
  out=$(python3 "$S" <<<"$input" 2>/dev/null) && fail "$label: expected failure"
  [ -z "$out" ] || fail "$label: wrote output despite failing"
}

# block annotations / no annotations / inline empty / null / ~ / empty block followed by a key / 4-space block
check_ok "block annotations" "$(crd a '  annotations:' '    controller-gen.kubebuilder.io/version: v0.20.1' '  name: a.example.com')"
check_ok "no annotations"    "$(crd b '  name: b.example.com' '  labels:' '    x: y')"
check_ok "inline empty {}"   "$(crd c '  annotations: {}' '  name: c.example.com')"
check_ok "inline empty { }"  "$(crd c '  annotations: { }   # none' '  name: c.example.com')"
check_ok "annotations null"  "$(crd d '  annotations: null' '  name: d.example.com')"
check_ok "annotations ~"     "$(crd d '  annotations: ~' '  name: d.example.com')"
check_ok "empty block"       "$(crd e '  annotations:' '  name: e.example.com')"
check_ok "4-space indent"    "$(crd f '    annotations:' '        a: b' '    name: f.example.com')"
check_ok "already kept"      "$(crd g '  annotations:' '    helm.sh/resource-policy: keep' '  name: g.example.com')"
check_ok "quoted kind"       "$(printf -- '---\nkind: "CustomResourceDefinition"\nmetadata:\n  name: q.example.com\n')"

# non-CRD documents are left untouched; CRD kind is only recognised at top level
nonCRD=$(printf -- '---\napiVersion: v1\nkind: ConfigMap\nmetadata:\n  annotations:\n    keep: me\n  name: cm\ndata:\n  kind: CustomResourceDefinition\n')
[ "$(python3 "$S" <<<"$nonCRD")" = "$nonCRD" ] || fail "non-CRD document was modified"

# idempotent
in=$(crd h '  annotations: {}' '  name: h.example.com'; crd i '  name: i.example.com')
once=$(python3 "$S" <<<"$in"); twice=$(python3 "$S" <<<"$once")
[ "$once" = "$twice" ] || fail "not idempotent"

# unsupported shapes must fail (no output) instead of emitting a CRD without keep
check_fails "flow metadata"         "$(printf -- '---\nkind: CustomResourceDefinition\nmetadata: {name: x.example.com}\n')"
check_fails "non-empty flow annot." "$(crd j '  annotations: {a: b}' '  name: j.example.com')"
check_fails "scalar annotations"    "$(crd k '  annotations: oops' '  name: k.example.com')"
check_fails "other policy value"    "$(crd l '  annotations:' '    helm.sh/resource-policy: delete' '  name: l.example.com')"
check_fails "CRD without metadata"  "$(printf -- '---\nkind: CustomResourceDefinition\nspec: {}\n')"
check_fails "one bad CRD among good" "$(crd m '  name: m.example.com'; crd n '  annotations: {a: b}' '  name: n.example.com')"

# the real chart: every CRD (incl. capacitybuffers.autoscaling.x-k8s.io) gets the annotation
if [ "${SKIP_CHART:-0}" != 1 ] && command -v helm >/dev/null; then
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  if helm pull oci://public.ecr.aws/karpenter/karpenter-crd --version "${KARPENTER_CRD_VERSION:-1.15.3}" --untar --untardir "$tmp" >/dev/null 2>&1; then
    helm template karpenter-crd "$tmp/karpenter-crd" --namespace karpenter | python3 "$S" >"$tmp/out.yaml" || fail "chart: renderer failed"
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
