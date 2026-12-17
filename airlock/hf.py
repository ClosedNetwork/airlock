"""Read Hugging Face repositories and sort their files into selectable variants."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from huggingface_hub import HfApi

REPO_RE = re.compile(
    r"^(?:https?://(?:www\.)?huggingface\.co/|hf:)?"
    r"([A-Za-z0-9][\w.-]*)/([\w.-]+?)(?:\.git)?(?:/.*)?$"
)

WEIGHT_EXT = (
    ".safetensors", ".bin", ".pt", ".pth", ".ckpt", ".onnx", ".onnx_data",
    ".msgpack", ".h5", ".npz", ".pkl", ".tflite", ".pte",
)
BIG_FILE = 200 * 10**6  # anything this large that isn't GGUF counts as weights

QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"(?:UD-)?(?:"
    r"IQ[1-4]_(?:XXS|XS|S|M|NL)|IQ[1-4]|"
    r"Q[2-8]_K(?:_(?:XXL|XL|L|M|S))?|Q4_0_[48]_[48]|Q[2-8]_[01]|"
    r"TQ[12]_0|MXFP4(?:_MOE)?|BF16|FP16|F16|FP32|F32"
    r"))(?![A-Za-z0-9])",
    re.IGNORECASE,
)
SPLIT_RE = re.compile(r"-\d{5}-of-\d{5}$")


@dataclass
class RepoFile:
    path: str
    size: int
    sha256: str | None


@dataclass
class Group:
    kind: str
    label: str
    files: list[RepoFile] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)


def parse_repo(text: str) -> str:
    t = text.strip().split("?")[0].split("#")[0].rstrip("/")
    m = REPO_RE.match(t)
    if not m:
        raise ValueError(f"Not a Hugging Face model link or ID: {text!r}")
    org, name = m.groups()
    if org in ("datasets", "spaces", "collections", "papers"):
        raise ValueError("Only model repositories are supported for now.")
    return f"{org}/{name}"


def classify(files: list[RepoFile]) -> tuple[list[RepoFile], list[Group]]:
    """Split files into shared metadata and selectable variants."""
    meta: list[RepoFile] = []
    groups: dict[str, Group] = {}
    for f in files:
        base = f.path.rsplit("/", 1)[-1]
        low = base.lower()
        if low.endswith(".gguf"):
            stem = SPLIT_RE.sub("", base[:-5])
            matches = list(QUANT_RE.finditer(stem))
            quant = matches[-1].group(1).upper() if matches else stem
            if low.startswith("mmproj"):
                kind, label = "mmproj", f"mmproj {quant}"
            else:
                kind, label = "gguf", quant
        elif low.endswith(".safetensors"):
            # Repos often ship the same weights in several formats; keep them separate
            # so picking safetensors doesn't also pull PyTorch .bin and TF .h5 copies.
            kind, label = "original", "Original (safetensors)"
        elif low.endswith(WEIGHT_EXT) or f.size >= BIG_FILE:
            kind, label = "original", "Original (other formats)"
        else:
            meta.append(f)
            continue
        groups.setdefault(label, Group(kind, label)).files.append(f)

    order = {"original": 0, "gguf": 1, "mmproj": 2}
    ordered = sorted(groups.values(), key=lambda g: (order[g.kind], -g.size))
    return meta, ordered


def _sha(sibling) -> str | None:
    lfs = getattr(sibling, "lfs", None)
    if lfs is None:
        return None
    if isinstance(lfs, dict):
        return lfs.get("sha256")
    return getattr(lfs, "sha256", None)


def fetch(repo_id: str, token: str | None) -> dict:
    api = HfApi(token=token)
    info = api.model_info(repo_id, files_metadata=True)
    files = [RepoFile(s.rfilename, s.size or 0, _sha(s)) for s in (info.siblings or [])]
    meta, groups = classify(files)

    card = info.card_data.to_dict() if info.card_data else {}
    tags = list(info.tags or [])
    license_ = card.get("license") or next(
        (t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
    base = card.get("base_model")
    if isinstance(base, list):
        base = ", ".join(base)

    return {
        "repo_id": info.id,
        "revision": info.sha,
        "license": license_,
        "gated": info.gated or None,
        "pipeline_tag": info.pipeline_tag,
        "base_model": base,
        "tags": ",".join(tags),
        "meta": meta,
        "groups": groups,
    }
