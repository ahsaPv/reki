"""Explicit, local model preparation. No implicit downloads from jobs."""
import hashlib
import importlib.metadata
import json
import os
import tempfile
import urllib.request
from pathlib import Path

from .store import GROUPS, digest
from app.config import settings

BASE = "https://essentia.upf.edu/models/"
MODELS = {
    "discogs-effnet-bsdynamic-1": BASE+"feature-extractors/discogs-effnet/",
    "msd-musicnn-1": BASE+"feature-extractors/musicnn/",
    "deam-msd-musicnn-2": BASE+"classification-heads/deam/",
}
CLAP = "630k-audioset-best.pt"
FILES = {
    "clap": [CLAP],
    "acoustic": [],
    "style": ["discogs-effnet-bsdynamic-1.onnx", "discogs-effnet-bsdynamic-1.json"],
    "mood": [name+ext for name in ("msd-musicnn-1", "deam-msd-musicnn-2") for ext in (".onnx", ".json")],
}
DEPS = {"clap": ["numpy", "torch", "laion-clap", "transformers", "torchlibrosa"], "acoustic": ["numpy", "librosa"],
        "style": ["numpy", "librosa", "onnxruntime"], "mood": ["numpy", "librosa", "onnxruntime"]}
PREPROCESS = {"clap": "htsat-tiny-roberta-nofusion-48k-cycle-v1",
              "acoustic": "central60-rms-onset-ks-v1",
              "style": "16k-slaney-512-256-96-log10-effnet128-62-v1",
              "mood": "16k-slaney-512-256-96-log10-musicnn187-93-deam2-v1"}


def model_dir(cfg=settings):
    return cfg.data_dir / "radio_models"


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024*1024), b""):
            h.update(chunk)
    return h.hexdigest()


def receipt(path):
    return path.with_name(path.name+".sha256.json")


def describe(group, windows, directory=None, verify=False):
    directory = Path(directory or model_dir())
    hashes, missing, deps = {}, [], {}
    for dep in DEPS[group]:
        try:
            deps[dep] = importlib.metadata.version(dep)
        except importlib.metadata.PackageNotFoundError:
            missing.append(dep)
    for name in FILES[group]:
        path = directory / name
        try:
            info = json.loads(receipt(path).read_text(encoding="utf-8"))
            stat = path.stat()
            if stat.st_size != info["size"] or stat.st_mtime_ns != info["mtime_ns"]:
                raise ValueError("File changed")
            if verify and sha(path) != info["sha256"]:
                raise ValueError("Checksum mismatch")
            hashes[name] = info["sha256"]
        except (OSError, ValueError, KeyError):
            missing.append(name)
    version = digest([group, PREPROCESS[group], windows, hashes, deps])
    return {"version": version, "ready": not missing, "missing": missing, "weights": hashes,
            "dependencies": deps, "instruction": "python -m app.radio prepare --groups "+group}


def prepare(groups, download=False, directory=None):
    directory = Path(directory or model_dir())
    directory.mkdir(parents=True, exist_ok=True)
    for name in sorted({f for g in groups for f in FILES[g]}):
        path = directory / name
        url = ("https://huggingface.co/lukewys/laion_clap/resolve/main/"+CLAP if name == CLAP
               else MODELS[path.stem]+name)
        temp = None
        try:
            if not path.exists():
                if not download:
                    raise RuntimeError(f"Place {name} in radio_models or use --download")
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
                    temp = Path(out.name)
                    with urllib.request.urlopen(url, timeout=60) as response:
                        while chunk := response.read(1024*1024):
                            out.write(chunk)
                candidate = temp
            else:
                candidate = path
            if name.endswith(".json"):
                meta = json.loads(candidate.read_text(encoding="utf-8"))
                if not meta.get("schema"):
                    raise ValueError("Invalid metadata")
            elif name.endswith(".onnx"):
                import onnxruntime as ort
                ort.InferenceSession(str(candidate), providers=["CPUExecutionProvider"])
            elif candidate.stat().st_size < 100_000_000:
                raise ValueError("Invalid CLAP checkpoint size")
            checksum = sha(candidate)
            if temp is not None:
                os.replace(temp, path)
            stat = path.stat()
            info = {"sha256": checksum, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "source": url}
            tmp = receipt(path).with_suffix(".tmp")
            tmp.write_text(json.dumps(info), encoding="utf-8")
            os.replace(tmp, receipt(path))
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    if "clap" in groups:
        # LAION's audio wrapper still initializes three tokenizers and a
        # RoBERTa text branch. Do this explicitly, not during the HTTP job.
        os.environ.setdefault("HF_HOME", str(directory / "hf"))
        from transformers import BertTokenizer, RobertaTokenizer, BartTokenizer, RobertaModel
        try:
            BertTokenizer.from_pretrained("bert-base-uncased", local_files_only=not download)
            RobertaTokenizer.from_pretrained("roberta-base", local_files_only=not download)
            BartTokenizer.from_pretrained("facebook/bart-base", local_files_only=not download)
            RobertaModel.from_pretrained("roberta-base", local_files_only=not download)
        except Exception as exc:
            raise RuntimeError("CLAP bootstrap cache incomplete; run prepare --groups clap --download or supply a populated HF_HOME") from exc
