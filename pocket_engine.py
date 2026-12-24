"""Offline neural TTS with Pocket TTS (https://github.com/kyutai-labs/pocket-tts).

Kyutai's 100M-parameter model (the April 2026 English one) as ONNX files,
run with the onnxruntime and numpy that Piper brings. Larger than Piper and
Kitten: about 130 MB to download, plus 4 to 8 MB per voice, all fetched
when a voice is first picked. The model weights and most voices are
CC BY 4.0, the rest CC0; voices from recordings licensed for
non-commercial use only are left out.

How it speaks: a language model starts from a voice state (its attention
cache after listening to a recording of that voice), reads the text, and
then produces one 80 ms frame of audio per step until it decides that it is
done. A decoder turns the frames into sound.

Synthesis runs in a helper process (see helper_process.py), so unloading
returns all of its memory.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import threading
import wave

import helper_process
import model_files
from memtrim import trim_heap

DEFAULT_VOICE = "Alba"
LOAD_TIMEOUT = 120.0
SPEAK_TIMEOUT = 90.0

SAMPLE_RATE = 24000
FRAME_RATE = 12.5
# Upstream settings for this model: how much the voice varies from one
# reading to the next, the score that means "done", and the tokens per read.
TEMPERATURE = 0.3
DONE_SCORE = -4.0
MAX_TOKENS = 50

_MODEL_REPO = "KevinAHM/pocket-tts-onnx"
_MODEL_REVISION = "58a6d00cf13d239b6748cb0769f35c580a8f606c"
_VOICE_REPO = "kyutai/pocket-tts-without-voice-cloning"
_VOICE_REVISION = "0fc18535ef60b43603130f82832a2b6dbbe6b04b"
_LANGUAGE = "english_2026-04"


def _model_file(name: str, size: int, sha256: str) -> model_files.ModelFile:
    return model_files.hugging_face(_MODEL_REPO, _MODEL_REVISION, f"onnx/{_LANGUAGE}/{name}", size, sha256)


def _voice_file(name: str, size: int, sha256: str) -> model_files.ModelFile:
    return model_files.hugging_face(
        _VOICE_REPO, _VOICE_REVISION, f"languages/{_LANGUAGE}/embeddings/{name}.safetensors", size, sha256)


_MODEL = {
    "layout": _model_file("bundle.json", 24381, "bab643150f437f37df080a710520ff39ed9ebd9a339f8ebdc739f7eddfc28b3f"),
    "text": _model_file("text_conditioner.onnx", 16388344, "4ecee995fb69f85c7a7493d11f7b5ee15d9950facc7ab3f5c9c49ef1e03847bb"),
    "main": _model_file("flow_lm_main_int8.onnx", 76341079, "f9bd8106b79a0192c1c43399ab938fb24900a95c1c599870d75a884e99000116"),
    "flow": _model_file("flow_lm_flow_int8.onnx", 9962530, "3dd781ee5abee9e195320bf0106bebd6372a852b3b36352524ee78b40554635d"),
    "decoder": _model_file("mimi_decoder_int8.onnx", 22684077, "3630450a3297a101792a6ac66619ebc70ab916b265e6220c2afaef8b1673f925"),
    "tokenizer": model_files.hugging_face(
        _VOICE_REPO, _VOICE_REVISION, f"languages/{_LANGUAGE}/tokenizer.json",
        245020, "f498428e1eafee50492f7be13dc9bfafcfc12e508cd0eb1b01c92ecd5d8c6687"),
}
# name -> (gender, what it sounds like, voice state). The recordings:
# Alba by Alba MacKenna (CC BY 4.0); Bill, Caro, Peter and Stuart from
# LibriVox via voice-zero and Javert and Marius from Unmute's voice
# donations (CC0); the others are VCTK speakers (CC BY 4.0).
_VOICES = {
    "Alba": ("Female", "casual Scottish", _voice_file(
        "alba", 6244152, "1b704240aa9da36ab32ac05c46a8a9172031c82bc07dbab9df834f0063b24985")),
    "Anna": ("Female", "English", _voice_file(
        "anna", 7620408, "92f4b37a71003bedbae4d61521fd0102120b72c779e76d968a366b815a806b48")),
    "Azelma": ("Female", "Canadian", _voice_file(
        "azelma", 7178040, "fc41bb9f6f2c692b17d30cf819f7c3a83dd1d70b1effc6728f77527d69941802")),
    "Caro": ("Female", "audiobook reader", _voice_file(
        "caro_davy", 5064504, "e78ef6120dd1f6f15541effbce5cc89d7daa67ad1ccedde946df11b456f5cf11")),
    "Eponine": ("Female", "Scottish", _voice_file(
        "eponine", 6932280, "a132818b4e12e26338b54f388422d13d33d35c37848e92d0d53930707d57a8bd")),
    "Eve": ("Female", "American", _voice_file(
        "eve", 6145848, "3f4bf7f75c51588dfd8b4f16ba69bdb0edf41f13e33486bcfb653461343b8342")),
    "Fantine": ("Female", "English", _voice_file(
        "fantine", 6440760, "8fcf73ceef62f2bc37a1d5e35b9262f4151984bbd400ff1384a68244e6375a4e")),
    "Jane": ("Female", "American", _voice_file(
        "jane", 7325496, "cfe5171ac25870212b49c935b6048507167e2462e8620a5d74f1113404d0131e")),
    "Mary": ("Female", "American", _voice_file(
        "mary", 5949240, "b9f9110fc47d391d3de0797d47794151c9998fdbed204c1d44f701f675206c61")),
    "Vera": ("Female", "English", _voice_file(
        "vera", 6686520, "38e4a2417edf921447b31cca52cd3d4156bd6125c4f7f56336aa86ff1229e8ae")),
    "Bill": ("Male", "audiobook reader", _voice_file(
        "bill_boerst", 6539064, "8c3ebe6255b731079e91ce89fc2f660003d05ba3617fb999643c7a3b19828ec0")),
    "Charles": ("Male", "English", _voice_file(
        "charles", 6195000, "15a6ff153b201b064a12690c35645e2b2d498ad16bd558d4430471b9484a6691")),
    "George": ("Male", "American", _voice_file(
        "george", 5900088, "8e512e6a701bdb870dcbd5964ed9440b6eba946a2fb65f177e97df5cb44dda90")),
    "Javert": ("Male", "donated voice", _voice_file(
        "javert", 6145848, "729e20a1c9b878805c092732c8a1717abbd5bb1963fee2e193ab47812d728bea")),
    "Marius": ("Male", "donated voice", _voice_file(
        "marius", 6244152, "e919b89ed4f621728f925071b9a26f249dc716fe5b795df4c4e99d2fe1a3d8de")),
    "Michael": ("Male", "American", _voice_file(
        "michael", 7128888, "db5d634880c32f1865d3322471c5ba577dacc34be4b6337e923ef2888c311a4c")),
    "Paul": ("Male", "English", _voice_file(
        "paul", 6833976, "2921c95af310a22a3e1932f43667a7fdcc7cfcb8ad77f47dcc618fd78c01608b")),
    "Peter": ("Male", "audiobook reader", _voice_file(
        "peter_yearsley", 3639088, "f7bd3195f441dc6271ef21d6ac9b39bab0348ba5f125643f5df85dfb306eb065")),
    "Stuart": ("Male", "audiobook reader", _voice_file(
        "stuart_bell", 5064504, "23dcab1ec99aa4553b38423ea2d97c1a602d349f394bed8ad592ca057ad85d8d")),
}


# ------------------------------------------------------------------ app side
def available() -> bool:
    """True when the parts shared with Piper are installed."""
    try:
        return all(importlib.util.find_spec(m) for m in ("onnxruntime", "numpy"))
    except (ImportError, ValueError):
        return False


def _folder():
    return model_files.models_dir("pocket")


def _voice_files(voice: str) -> list[model_files.ModelFile]:
    return [*_MODEL.values(), _VOICES[voice][2]]


def is_installed(voice: str) -> bool:
    return voice in _VOICES and model_files.installed(_folder(), _voice_files(voice))


def list_voices() -> list[dict]:
    """Every voice, the ones that still need a download included."""
    voices = []
    for name, (gender, description, _file) in _VOICES.items():
        note = "" if is_installed(name) else ", downloads when picked"
        voices.append({
            "name": name, "gender": gender, "locale": "en-US",
            "label": f"{name} - {description} ({gender}, English{note})",
        })
    return voices


def ensure_voice(voice: str, log=None) -> None:
    model_files.ensure(_folder(), _voice_files(voice), f"Pocket voice {voice}", log)


def resolve(voice: str | None, preferred: str) -> str | None:
    """An installed voice: ``voice``, else ``preferred``, else any, else None."""
    for name in (voice, preferred, DEFAULT_VOICE, *_VOICES):
        if name and is_installed(name):
            return name
    return None


_worker = helper_process.HelperProcess(
    "Pocket", lambda: helper_process.helper_command("--pocket-worker", __file__)
)


def loaded_voices() -> list[str]:
    return [_worker.voice] if _worker.alive() and _worker.voice else []


def unload_all() -> None:
    _worker.stop()


def preload(voice: str) -> None:
    _worker.call({"op": "load", "voice": voice}, LOAD_TIMEOUT)


def synthesize(text: str, voice: str) -> bytes:
    """Speak ``text`` with an installed voice and return WAV bytes."""
    return _worker.call({"op": "speak", "voice": voice, "text": text}, SPEAK_TIMEOUT)


# --------------------------------------------------------------- helper side
_CURLY_QUOTES = str.maketrans("\u2018\u2019", "''")


def prepare_text(text: str) -> str:
    """Written the way the model was trained: one line, a capital, an end mark."""
    text = " ".join(text.translate(_CURLY_QUOTES).split())
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text + "." if text[-1].isalnum() else text


class Tokenizer:
    """The model's SentencePiece unigram vocabulary, without the library.

    Each word is cut into the pieces whose scores add up highest; characters
    outside the vocabulary become their UTF-8 bytes.
    """

    def __init__(self, vocabulary: list) -> None:
        self.pieces = {piece: (i, score) for i, (piece, score) in enumerate(vocabulary)}
        self.longest = max(map(len, self.pieces))
        self.unknown_score = min(score for _piece, score in vocabulary) - 10.0

    def encode(self, text: str) -> list[int]:
        return [token for word in text.split() for token in self._word("\u2581" + word)]

    def _word(self, word: str) -> list[int]:
        # best[n]: (score, start, tokens) of the best cut of the first n characters.
        best: list[tuple[float, int, list[int]]] = [(0.0, 0, [])]
        for end in range(1, len(word) + 1):
            options = []
            for start in range(max(0, end - self.longest), end):
                piece = self.pieces.get(word[start:end])
                if piece:
                    options.append((best[start][0] + piece[1], start, [piece[0]]))
            if not options:
                raw = [self.pieces[f"<0x{b:02X}>"][0] for b in word[end - 1].encode("utf-8", "replace")]
                options.append((best[end - 1][0] + self.unknown_score, end - 1, raw))
            best.append(max(options))
        tokens: list[int] = []
        end = len(word)
        while end:
            _score, start, piece_tokens = best[end]
            tokens[:0] = piece_tokens
            end = start
        return tokens


def split_text(text: str, count) -> list[str]:
    """Parts of at most MAX_TOKENS tokens, cut at sentence ends when possible.

    ``count(text)`` is the number of tokens. A longer read drifts and may
    skip words.
    """
    def cut(part: str, patterns: tuple[str, ...]) -> list[str]:
        if count(part) <= MAX_TOKENS or not patterns:
            return [part]
        return [piece for p in re.split(patterns[0], part) if p for piece in cut(p, patterns[1:])]

    parts: list[str] = []
    for piece in cut(text, (r"(?<=[.!?])\s+", r"(?<=[,;:])\s+", r"\s+")):
        if parts and count(parts[-1] + " " + piece) <= MAX_TOKENS:
            parts[-1] += " " + piece
        else:
            parts.append(piece)
    return parts


def read_voice_state(data: bytes) -> dict:
    """The arrays in a .safetensors file, by name."""
    import numpy as np

    header_size = int.from_bytes(data[:8], "little")
    header = json.loads(data[8:8 + header_size])
    header.pop("__metadata__", None)
    body = memoryview(data)[8 + header_size:]
    types = {"F32": np.float32, "I64": np.int64}
    return {
        name: np.frombuffer(body[slice(*entry["data_offsets"])], types[entry["dtype"]]).reshape(entry["shape"])
        for name, entry in header.items()
    }


def _empty_state(layout: list[dict]) -> dict:
    import numpy as np

    fills = {"nan": np.nan, "ones": 1}
    return {
        e["input_name"]: np.full(e["shape"], fills.get(e["fill"], 0), dtype=e["dtype"])
        for e in layout
    }


class _Model:
    def __init__(self) -> None:
        import numpy as np
        import onnxruntime as ort

        from piper_engine import INFERENCE_THREADS

        paths = {key: _folder() / f.name for key, f in _MODEL.items()}
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = INFERENCE_THREADS
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        for key in ("text", "main", "flow", "decoder"):
            setattr(self, key, ort.InferenceSession(str(paths[key]), opts, providers=["CPUExecutionProvider"]))
        layout = json.loads(paths["layout"].read_text(encoding="utf-8"))
        self.main_layout = layout["flow_lm_state_manifest"]
        self.decoder_layout = layout["mimi_state_manifest"]
        vocabulary = json.loads(paths["tokenizer"].read_text(encoding="utf-8"))["model"]["vocab"]
        self.tokenizer = Tokenizer(vocabulary)
        self.random = np.random.default_rng()
        self.voices: dict[str, dict] = {}

    def voice(self, name: str) -> dict:
        """The language model's state after hearing ``name``."""
        if name not in self.voices:
            saved = read_voice_state((_folder() / _VOICES[name][2].name).read_bytes())
            state = _empty_state(self.main_layout)
            for entry in self.main_layout:
                module, target = entry["module"], state[entry["input_name"]]
                if entry["key"] == "cache":
                    cache = saved[f"{module}/cache"]
                    target[:, :, :cache.shape[2]] = cache
                elif entry["key"] == "step":
                    target[:] = saved[f"{module}/offset"]
            self.voices = {name: state}  # one at a time: a state is 48 MB
        return self.voices[name]

    def _step(self, state: dict, sequence, text) -> tuple[list, dict]:
        out = self.main.run(None, {"sequence": sequence, "text_embeddings": text, **state})
        return out, {e["input_name"]: out[2 + e["index"]] for e in self.main_layout}

    def frames(self, tokens: list[int], voice: str, words: int):
        """Yield the audio frames for one part of the text."""
        import numpy as np

        embedded = self.text.run(None, {"token_ids": np.array([tokens], dtype=np.int64)})[0]
        embedded = embedded.reshape(1, len(tokens), -1)
        no_frame = np.zeros((1, 0, 32), dtype=np.float32)
        no_text = np.zeros((1, 0, embedded.shape[2]), dtype=np.float32)
        _out, state = self._step(self.voice(voice), no_frame, embedded)
        frame = np.full((1, 1, 32), np.nan, dtype=np.float32)
        start, end = np.zeros((1, 1), dtype=np.float32), np.ones((1, 1), dtype=np.float32)
        # Let the last sound ring out, longer after a short message.
        left = None
        tail = 5 if words <= 4 else 3
        for _ in range(int((len(tokens) / 3 + 2) * FRAME_RATE)):
            out, state = self._step(state, frame, no_text)
            if left is None and out[1].item() > DONE_SCORE:
                left = tail
            if left is not None:
                if left == 0:
                    return
                left -= 1
            noise = self.random.normal(0.0, TEMPERATURE ** 0.5, (1, 32)).astype(np.float32)
            flow = self.flow.run(None, {"c": out[0], "s": start, "t": end, "x": noise})[0]
            frame = (noise + flow).reshape(1, 1, 32)
            yield frame

    def speak(self, text: str, voice: str):
        """``text`` as float samples."""
        import numpy as np

        audio = []
        for part in split_text(prepare_text(text), lambda t: len(self.tokenizer.encode(t))):
            part = prepare_text(part)
            frames = list(self.frames(self.tokenizer.encode(part), voice, len(part.split())))
            state = _empty_state(self.decoder_layout)
            for i in range(0, len(frames), 12):
                out = self.decoder.run(None, {"latent": np.concatenate(frames[i:i + 12], axis=1), **state})
                audio.append(out[0].reshape(-1))
                state = {e["input_name"]: out[1 + e["index"]] for e in self.decoder_layout}
        if not audio:
            raise RuntimeError("Pocket TTS produced no audio")
        return np.concatenate(audio)


_model: _Model | None = None
_model_lock = threading.Lock()


def _load(voice: str) -> _Model:
    global _model
    if _model is None:
        _model = _Model()
    _model.voice(voice)
    return _model


def _synthesize_here(text: str, voice: str) -> bytes:
    with _model_lock:
        samples = _load(voice).speak(text, voice)
    pcm = (samples.clip(-1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm.tobytes())
    trim_heap()
    return buf.getvalue()


def worker_main() -> None:
    helper_process.serve("twitchtts-pocket", _load, _synthesize_here)


if __name__ == "__main__":
    worker_main()
