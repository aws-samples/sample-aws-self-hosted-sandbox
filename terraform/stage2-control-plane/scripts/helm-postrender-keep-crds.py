#!/usr/bin/env python3
"""Helm post-renderer: add `helm.sh/resource-policy: keep` to every CustomResourceDefinition.

Reads the rendered manifests on stdin and writes them to stdout. With the annotation, `helm uninstall`
(and removing the release from Terraform) leaves the CRDs, and therefore all custom resources of those
kinds, in the cluster. Used by helm_release.karpenter_crd (terraform/stage2-control-plane/karpenter.tf).

Only the Python standard library is used (line based, no YAML dependency). Rather than risk emitting a CRD
without the annotation it exits non-zero, and prints the reason to stderr, whenever it cannot place the
annotation with certainty (for example a flow-style `metadata: {...}` or `annotations: {a: b}`). When PyYAML
happens to be installed the result is additionally parsed and every CRD is checked again.
"""
import re
import sys

KEY = "helm.sh/resource-policy"
LINE = "{}: keep"
CRD_KIND = re.compile(r"""^kind:\s*["']?CustomResourceDefinition["']?\s*(#.*)?$""")
EMPTY_VALUE = re.compile(r"^(\{\s*\}|null|~)?\s*(#.*)?$")


class Unsupported(Exception):
    pass


def split_documents(text):
    docs, cur = [], []
    for line in text.splitlines():
        if re.match(r"^---\s*(#.*)?$", line):
            docs.append(cur)
            cur = []
            docs.append(None)  # separator marker
            continue
        cur.append(line)
    docs.append(cur)
    return docs


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def is_crd(lines):
    return any(CRD_KIND.match(line) for line in lines)


def annotate(lines):
    """Return the CRD document lines with the keep annotation under metadata.annotations."""
    meta = [i for i, l in enumerate(lines) if re.match(r"^metadata:\s*(#.*)?$", l)]
    if len(meta) != 1:
        raise Unsupported("expected exactly one block-style top-level 'metadata:' (found %d)" % len(meta))
    m = meta[0]
    # metadata block = following lines that are blank or indented
    end = m + 1
    while end < len(lines) and (lines[end].strip() == "" or lines[end].startswith(" ")):
        end += 1
    children = [i for i in range(m + 1, end) if lines[i].strip() and not lines[i].lstrip().startswith("#")]
    if not children:
        raise Unsupported("empty metadata block")
    ind = min(indent_of(lines[i]) for i in children)
    key_re = re.compile(r"^ {%d}annotations:(.*)$" % ind)
    ann = [i for i in children if indent_of(lines[i]) == ind and key_re.match(lines[i])]
    if len(ann) > 1:
        raise Unsupported("duplicate metadata.annotations")
    pad = " " * ind
    if not ann:
        # no annotations key: add one directly under "metadata:"
        return lines[: m + 1] + [pad + "annotations:", pad + "  " + LINE.format(KEY)] + lines[m + 1 :]
    a = ann[0]
    rest = key_re.match(lines[a]).group(1)
    rest = rest.strip()
    if EMPTY_VALUE.match(rest):
        # `annotations:` followed by an indented block, or an empty/null value
        block = [i for i in range(a + 1, end) if lines[i].strip() and not lines[i].lstrip().startswith("#")]
        block = [i for i in block if indent_of(lines[i]) > ind]
        # only the lines up to the next key at metadata level belong to the block
        nxt = [i for i in children if i > a and indent_of(lines[i]) <= ind]
        stop = nxt[0] if nxt else end
        block = [i for i in block if i < stop]
        if rest and not rest.startswith("#") and block:
            raise Unsupported("annotations has an inline empty/null value and a block")
        if block:
            cind = min(indent_of(lines[i]) for i in block)
            existing = [i for i in block if indent_of(lines[i]) == cind and lines[i].lstrip().startswith(KEY + ":")]
            if existing:
                if re.match(r"^\s*%s:\s*keep\s*(#.*)?$" % re.escape(KEY), lines[existing[0]]):
                    return lines
                raise Unsupported("%s is already set to a value other than keep" % KEY)
            return lines[: a + 1] + [" " * cind + LINE.format(KEY)] + lines[a + 1 :]
        # empty value: turn it into a block mapping
        return lines[:a] + [pad + "annotations:", pad + "  " + LINE.format(KEY)] + lines[a + 1 :]
    raise Unsupported("metadata.annotations is a non-empty flow mapping or scalar: %r" % rest.strip())


def has_keep(lines):
    """Independent re-check: the annotation sits in metadata.annotations of the document."""
    meta = [i for i, l in enumerate(lines) if re.match(r"^metadata:\s*(#.*)?$", l)]
    if len(meta) != 1:
        return False
    i = meta[0] + 1
    in_ann, ann_ind = False, None
    while i < len(lines) and (lines[i].strip() == "" or lines[i].startswith(" ")):
        l = lines[i]
        if l.strip() and not l.lstrip().startswith("#"):
            if re.match(r"^\s*annotations:\s*(#.*)?$", l):
                in_ann, ann_ind = True, indent_of(l)
            elif in_ann and indent_of(l) > ann_ind:
                if re.match(r"^\s*%s:\s*keep\s*(#.*)?$" % re.escape(KEY), l):
                    return True
            elif in_ann:
                in_ann = False
        i += 1
    return False


def main():
    text = sys.stdin.read()
    out = []
    seen_crd = 0
    for doc in split_documents(text):
        if doc is None:
            out.append(None)
            continue
        if is_crd(doc):
            seen_crd += 1
            try:
                doc = annotate(doc)
            except Unsupported as e:
                sys.stderr.write("helm-postrender-keep-crds: cannot annotate a CustomResourceDefinition: %s\n" % e)
                return 1
            if not has_keep(doc):
                sys.stderr.write("helm-postrender-keep-crds: annotation check failed after rewriting a CRD\n")
                return 1
        out.append(doc)
    flat = []
    for doc in out:
        flat.extend(["---"] if doc is None else doc)
    rendered = "\n".join(flat) + ("\n" if text.endswith("\n") else "")
    try:
        import yaml  # optional extra validation
    except ImportError:
        yaml = None
    if yaml is not None:
        for d in yaml.safe_load_all(rendered):
            if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition":
                if ((d.get("metadata") or {}).get("annotations") or {}).get(KEY) != "keep":
                    sys.stderr.write("helm-postrender-keep-crds: a CRD is still missing %s: keep\n" % KEY)
                    return 1
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
