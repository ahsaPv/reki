"""Feature algorithms; imported only inside the worker."""
import os
import json
import numpy as np
from .audio import RATE, SAMPLES, Unusable, Cancelled, model_window, valid
from .weights import CLAP, model_dir


def normalize(a):
    a = np.asarray(a, dtype=np.float32)
    norm = np.linalg.norm(a.astype(np.float64), axis=-1, keepdims=True)
    if not np.isfinite(a).all() or not np.isfinite(norm).all() or np.any(norm <= 0):
        raise Unusable("Non-finite or zero vector")
    return (a/norm).astype(np.float32)


def summary(windows, predictor, unit=False, cancelled=lambda:False):
    positions, vectors, rejected = [], [], []
    for pos, audio in windows:
        if cancelled():
            raise Cancelled()
        if not valid(audio):
            rejected.append({"start": pos, "reason": "silent_or_invalid"})
            continue
        try:
            vec = np.asarray(predictor(audio), dtype=np.float32).reshape(-1)
            if not vec.size or not np.isfinite(vec).all():
                raise Unusable("Invalid prediction")
            vectors.append(normalize(vec) if unit else vec)
            positions.append(pos)
        except Unusable:
            rejected.append({"start": pos, "reason": "no_valid_prediction"})
    if not vectors:
        raise Unusable("No valid windows")
    a = np.stack(vectors)
    mean = a.mean(axis=0)
    return {"rejected": rejected}, {"positions": positions, "windows": a,
                                      "mean": normalize(mean) if unit else mean}


class Clap:
    def __init__(self, device, directory, cancelled=lambda:False):
        os.environ.setdefault("HF_HOME", str(directory / "hf"))
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        import torch
        import laion_clap
        self.torch = torch
        self.batch = 4
        self.cancelled = cancelled
        self.warning = None
        torch.set_num_threads(2)
        def load(dev):
            self.device = dev
            self.model = laion_clap.CLAP_Module(enable_fusion=False, device=dev,
                                                amodel="HTSAT-tiny", tmodel="roberta")
            self.model.load_ckpt(ckpt=str(directory / CLAP), verbose=False)
            self.model.model.eval()
            self.predict([np.linspace(-0.1, 0.1, SAMPLES, dtype=np.float32)])
        if device == "cpu":
            load("cpu")
        else:
            try:
                if not torch.cuda.is_available():
                    raise RuntimeError("CUDA unavailable")
                load("cuda")
            except Exception:
                if device == "cuda":
                    raise RuntimeError("CUDA CLAP inference failed; check PyTorch GPU architecture and VRAM")
                self.model = None
                torch.cuda.empty_cache()
                self.warning = "CUDA inference unavailable; using CPU"
                load("cpu")

    def predict(self, audios):
        with self.torch.inference_mode():
            return np.asarray(self.model.get_audio_embedding_from_data(
                x=np.stack(audios), use_tensor=False))

    def extract(self, windows, central):
        rows = [(p, model_window(a)) for p, a in windows if valid(a)]
        if not rows:
            raise Unusable("No valid windows")
        rejected = [{"start": p, "reason": "silent_or_invalid"} for p, a in windows if not valid(a)]
        positions, results = [], []
        i = 0
        while i < len(rows):
            if self.cancelled():
                raise Cancelled()
            batch = rows[i:i+self.batch]
            try:
                out = self.predict([a for _, a in batch])
                if out.ndim != 2 or len(out) != len(batch):
                    raise RuntimeError("Unexpected CLAP output shape")
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower() and self.batch > 1:
                    self.batch = max(1, self.batch//2)
                    if self.device == "cuda":
                        self.torch.cuda.empty_cache()
                    continue
                if len(batch)>1:
                    # Isolate a failing item without shifting subsequent positions.
                    self.batch = 1
                    continue
                rejected.append({'start':batch[0][0], 'reason':'inference_failed'})
                i += 1
                continue
            for (p, _), v in zip(batch, out):
                try:
                    results.append(normalize(v))
                    positions.append(p)
                except Unusable:
                    rejected.append({"start": p, "reason": "invalid_vector"})
            i += len(batch)
        if not results:
            raise Unusable("No valid vectors")
        return {"rejected": rejected}, {"positions": positions, "windows": np.stack(results),
                                        "mean": normalize(np.mean(results, axis=0))}


def acoustic(windows, audio):
    import librosa as lr
    if not valid(audio):
        raise Unusable("Silent or invalid central segment")
    y = lr.resample(audio, orig_sr=RATE, target_sr=22050)
    sr, hop = 22050, 512
    if len(y)<2048:
        raise Unusable("Central segment too short for acoustic analysis")
    rms = lr.feature.rms(y=y, frame_length=2048, hop_length=hop, center=False)[0]
    db = 20*np.log10(np.maximum(rms, 1e-8))
    onset = lr.onset.onset_strength(y=y, sr=sr, hop_length=hop)
    tempo, beats = lr.beat.beat_track(onset_envelope=onset, sr=sr, hop_length=hop)
    tempo = float(np.asarray(tempo).reshape(-1)[0])
    intervals = np.diff(beats)
    confidence = float(np.clip(1-np.std(intervals)/max(1,np.mean(intervals)),0,1)) if len(intervals)>=4 else 0.
    if len(y)/sr < 8 or float(np.max(onset)) < 0.1 or not np.isfinite(tempo) or confidence < .65 or tempo <= 0:
        tempo = None
        confidence = 0.
    attacks = lr.onset.onset_detect(onset_envelope=onset, sr=sr, hop_length=hop)
    chroma = lr.feature.chroma_stft(y=y, sr=sr).mean(axis=1)
    profiles = ([6.35,2.23,3.48,2.33,4.38,4.09,2.52,5.19,2.39,3.66,2.29,2.88],
                [6.33,2.68,3.52,5.38,2.60,3.53,2.54,4.75,3.98,2.69,3.34,3.17])
    scores = []
    for mode, profile in zip(("major","minor"), profiles):
        for key in range(12):
            corr = np.corrcoef(chroma, np.roll(profile,key))[0,1] if np.std(chroma)>1e-8 else 0.
            scores.append((float(corr), key, mode))
    scores.sort(reverse=True)
    gap = scores[0][0]-scores[1][0]
    key = scores[0][1] if gap >= .08 and scores[0][0] >= .5 else None
    return {"bpm": tempo, "tempo_confidence": confidence, "rms_dbfs_median": float(np.median(db)),
            "rms_dbfs_iqr": float(np.percentile(db,75)-np.percentile(db,25)),
            "attacks_per_second": len(attacks)/(len(y)/sr), "key": key,
            "mode": scores[0][2] if key is not None else None, "key_gap": gap,
            "key_correlation": scores[0][0]}, {"chroma": chroma}


def mel(audio):
    import librosa as lr
    y = lr.resample(audio, orig_sr=RATE, target_sr=16000)
    if len(y) < 512:
        raise Unusable("Audio too short for mel")
    m = lr.feature.melspectrogram(y=y, sr=16000, n_fft=512, hop_length=256,
                                 n_mels=96, power=2, htk=False, norm="slaney",
                                 center=False, window="hann")
    return np.log10(1+10000*m).T.astype(np.float32)


def patches(m, length, hop):
    return [m[i:i+length] for i in range(0, len(m)-length+1, hop)]


class Onnx:
    def __init__(self, directory, name, purpose, width, tail):
        import onnxruntime as ort
        meta = json.loads((directory/(name+".json")).read_text(encoding="utf-8"))
        self.classes = meta.get("classes", [])
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(directory/(name+".onnx")), sess_options=opts,
                                           providers=["CPUExecutionProvider"])
        inputs = self.session.get_inputs()
        if len(inputs)!=1 or inputs[0].type!="tensor(float)":
            raise ValueError("Unexpected ONNX input")
        self.input = inputs[0]
        shape = self.input.shape
        self.tail = tuple(tail)
        self.batched = len(shape)==len(tail)+1
        if tuple(shape[-len(tail):]) != self.tail or len(shape) not in (len(tail),len(tail)+1):
            raise ValueError("Unexpected ONNX input shape")
        outputs = [o for o in meta["schema"]["outputs"] if o.get("output_purpose")==purpose
                   and o["shape"][-1]==width]
        if len(outputs)!=1:
            raise ValueError("Unexpected ONNX metadata output")
        actual = [o for o in self.session.get_outputs() if o.shape[-1]==width and o.type=="tensor(float)"]
        named = [o for o in actual if o.name.removesuffix(":0")==outputs[0]["name"].removesuffix(":0")]
        if len(named)==1:
            actual = named
        if len(actual)!=1:
            raise ValueError("Ambiguous ONNX output")
        self.output = actual[0].name
        self.width = width

    def predict(self, items):
        all_out = []
        batch = self.input.shape[0] if self.batched else 1
        batch = batch if isinstance(batch,int) else 16
        for i in range(0,len(items),batch):
            subset = items[i:i+batch]
            x = np.asarray(subset,dtype=np.float32)
            if self.batched and isinstance(self.input.shape[0],int) and len(x)<batch:
                x = np.concatenate([x, np.repeat(x[-1:],batch-len(x),axis=0)])
            out = self.session.run([self.output],{self.input.name:x if self.batched else x[0]})[0]
            out = np.asarray(out).reshape(-1,self.width)
            if len(out)!=len(x) or not np.isfinite(out).all():
                raise Unusable("Invalid ONNX prediction")
            all_out.extend(out[:len(subset)])
        return np.asarray(all_out,dtype=np.float32)


class Style:
    def __init__(self,directory,cancelled=lambda:False):
        self.cancelled = cancelled
        self.model = Onnx(directory,"discogs-effnet-bsdynamic-1","predictions",400,(128,96))
        if len(self.model.classes)!=400:
            raise ValueError("Expected 400 Discogs classes")

    def extract(self,windows,central):
        def predict(a):
            p = patches(mel(a),128,62)
            if not p:
                raise Unusable("No complete EffNet patch")
            return self.model.predict(p).mean(axis=0)
        meta, arrays = summary(windows,predict,cancelled=self.cancelled)
        meta["classes"] = self.model.classes
        return meta, arrays


class Mood:
    def __init__(self,directory,cancelled=lambda:False):
        self.cancelled = cancelled
        self.model = Onnx(directory,"msd-musicnn-1","embeddings",200,(187,96))
        self.head = Onnx(directory,"deam-msd-musicnn-2","predictions",2,(200,))
        if self.head.classes != ["valence","arousal"]:
            raise ValueError("Unexpected DEAM class order")

    def extract(self,windows,central):
        def predict(a):
            p = patches(mel(a),187,93)
            if not p:
                raise Unusable("No complete MusiCNN patch")
            return self.head.predict(self.model.predict(p)).mean(axis=0)
        meta, arrays = summary(windows,predict,cancelled=self.cancelled)
        meta["classes"] = self.head.classes
        arrays["normalized_windows"] = np.clip((arrays["windows"]-1)/8,0,1)
        arrays["normalized_mean"] = np.clip((arrays["mean"]-1)/8,0,1)
        return meta, arrays
