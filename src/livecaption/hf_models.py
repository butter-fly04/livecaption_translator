"""Streaming ASR repos on Hugging Face (file selection taken from sherpa_finder.py).
Listing needs only repo names; file sizes are read when a model is downloaded."""
import os
import re
import urllib.parse

import requests

HF = "https://huggingface.co"
_UA = {"User-Agent": "live-caption (model downloader)"}
if os.environ.get("HF_TOKEN"):      # optional: higher rate limits
    _UA["Authorization"] = "Bearer " + os.environ["HF_TOKEN"]
_DETAILS = {}                       # repo -> (type, MB), kept while the app runs
_SKIP = re.compile(r"non[-_]?streaming|(?:^|[-_/])(rk\d+|qnn|ascend|axera|ax\d+|tts|kws|vad|punct)(?:[-_]|$)")

ROLE_WORDS = ("encoder", "decoder", "joiner")


SKIP_DIRS = {"test_wavs", "test_wav", "test-wavs", "sample_wavs", "samples", "wavs", ".git", "scripts", "export"}


PREC_RE = re.compile(r"[._-]?(?:int8|uint8|fp16|fp32|float16|quantized|quant)", re.I)


def dirname(p):
    return p.rsplit("/", 1)[0] if "/" in p else ""


def basename(p):
    return p.rsplit("/", 1)[-1]


def prec_of(path):
    p = path.lower()
    if re.search(r"int8|quant", p):
        return "int8"
    if re.search(r"fp16|float16", p):
        return "fp16"
    return "fp32"


def split_role(base):
    """'encoder-epoch-99-avg-1.int8.onnx' -> ('encoder', 'epoch-99-avg-1')."""
    stem = base[:-5] if base.endswith(".onnx") else base
    for r in ROLE_WORDS:
        if r in stem:
            return r, PREC_RE.sub("", stem.replace(r, "", 1)).strip("-_. ")
    return (PREC_RE.sub("", stem).strip("-_. ") or "model"), ""


def stem_score(stem):
    e = re.search(r"epoch-?(\d+)", stem)
    a = re.search(r"avg-?(\d+)", stem)
    return (int(e.group(1)) if e else -1, -(int(a.group(1)) if a else 0), -len(stem))


ORDERS = {
    "auto": ("int8", "fp32", "fp16"),
    "int8": ("int8", "fp32", "fp16"),
    "fp32": ("fp32", "fp16", "int8"),
    "fp16": ("fp16", "fp32", "int8"),
}


def select_files(files, precision="auto"):
    """Pick the minimal set of files needed to run an ASR model.
    files: [{"path","size"}]. Returns {"files","size","notes","roles"}."""
    order = ORDERS.get(precision, ORDERS["auto"])
    onnx, toks, notes = [], [], []
    for f in files:
        parts = f["path"].lower().split("/")
        if any(p in SKIP_DIRS for p in parts[:-1]):
            continue
        if parts[-1].endswith("tokens.txt"):
            toks.append(f)
        elif parts[-1].endswith(".onnx"):
            onnx.append(f)

    by_dir = {}
    for f in onnx:
        role, stem = split_role(basename(f["path"]).lower())
        by_dir.setdefault(dirname(f["path"]), {}).setdefault(role, {}).setdefault(stem, {})[prec_of(f["path"])] = f

    chosen, roles = [], set()
    for d, rmap in by_dir.items():
        trio = [r for r in ROLE_WORDS if r in rmap]
        gstem = None
        if trio:
            cnt = {}
            for r in trio:
                for s in rmap[r]:
                    cnt[s] = cnt.get(s, 0) + 1
            gstem = max(cnt, key=lambda s: (cnt[s],) + stem_score(s))
            if len(cnt) > 1:
                notes.append("%d variants in %s - picked '%s'; review via Files" % (len(cnt), d or "/", gstem or "default"))
        for role, smap in rmap.items():
            if role in ROLE_WORDS:
                stem = gstem if gstem in smap else max(smap, key=stem_score)
                roles.add(role)
            else:
                stem = next(iter(smap))
            for p in order:
                if p in smap[stem]:
                    chosen.append(smap[stem][p])
                    break
    if len(by_dir) > 1:
        notes.append("%d model folders in this repo - all included; review via Files" % len(by_dir))

    sel = list(chosen)
    for d in {dirname(c["path"]) for c in chosen}:
        local = [t for t in toks if dirname(t["path"]) == d]
        if len(local) > 1:
            bases = [basename(c["path"]).lower() for c in chosen if dirname(c["path"]) == d]

            def prefix(t):
                return basename(t["path"]).lower()[: -len("tokens.txt")]
            match = [t for t in local if any(b.startswith(prefix(t)) for b in bases)]
            local = sorted(match or local, key=lambda t: -len(prefix(t)))[:1]
        sel.extend(local)
    if toks and not any(basename(s["path"]).lower().endswith("tokens.txt") for s in sel):
        sel.append(sorted(toks, key=lambda t: t["path"].count("/"))[0])
    # external-data companions such as model.onnx.data
    for f in files:
        if any(f["path"].startswith(c["path"] + ".") for c in chosen) and f not in sel:
            sel.append(f)
    sel.sort(key=lambda f: f["path"])
    return {"files": sel, "size": sum(f.get("size") or 0 for f in sel), "notes": notes, "roles": sorted(roles)}


def list_repos(timeout=15, max_pages=10):
    """[(repo id)] of streaming repos that hold .onnx files and tokens.txt."""
    url = HF + "/api/models?search=sherpa-onnx&full=true&limit=100"
    out = []
    for _ in range(max_pages):
        r = requests.get(url, timeout=timeout, headers=_UA)
        r.raise_for_status()
        for item in r.json():
            rid, low = item["id"], item["id"].lower()
            names = [s.get("rfilename", "").lower() for s in item.get("siblings") or []]
            if "streaming" in low and not _SKIP.search(low) \
                    and any(n.endswith("tokens.txt") for n in names) \
                    and any(n.endswith(".onnx") for n in names):
                out.append(rid)
        url = r.links.get("next", {}).get("url")
        if not url:
            break
    return out


def needed_files(repo, timeout=30):
    """(url, relative path, size) for the int8-first minimal file set."""
    url = "%s/api/models/%s/tree/main?recursive=true" % (HF, repo)
    files = []
    while url:
        r = requests.get(url, timeout=timeout, headers=_UA)
        r.raise_for_status()
        files += [{"path": e["path"], "size": e.get("size", 0)} for e in r.json() if e.get("type") == "file"]
        url = r.links.get("next", {}).get("url")
    return [("%s/%s/resolve/main/%s" % (HF, repo, urllib.parse.quote(f["path"])), f["path"], f["size"])
            for f in select_files(files)["files"]]


def details(repo):
    """(model type, download size in MB), read from the repo's file list."""
    if repo not in _DETAILS:
        files = needed_files(repo)
        names = " ".join(rel.rsplit("/", 1)[-1].lower() for _u, rel, _s in files)
        low = repo.lower()
        if all(r in names for r in ROLE_WORDS):
            kind = "transducer"
        elif "paraformer" in low:
            kind = "paraformer"
        elif "ctc" in low:
            kind = "ctc"
        else:
            kind = "other"
        _DETAILS[repo] = (kind, max(1, round(sum(f[2] for f in files) / 1e6)))
    return _DETAILS[repo]
