"""Offline neural TTS with Kitten TTS 2 Nano (https://github.com/KittenML/KittenTTS).

A 17M-parameter model per language, 9 MB each (Apache-2.0), run with ONNX
Runtime. It borrows two things from the Piper engine: onnxruntime, and
piper-tts' copy of eSpeak NG, which turns text into phonemes. So it is
available wherever Piper is, and needs only the model files on top. Those
are downloaded per language, the first time one of its voices is picked.

Like Piper it speaks in a helper process (see helper_process.py).
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import threading
import unicodedata
import wave

import helper_process
import model_files
from memtrim import trim_heap

DEFAULT_VOICE = "Danny"
SAMPLE_RATE = 24000
LOAD_TIMEOUT = 60.0
SPEAK_TIMEOUT = 60.0

_REPO = "KittenML/kitten-tts-2-nano"
_REVISION = "0843ae614780b04e4260c91b601e374c4b81250d"


def _file(path: str, size: int, sha256: str) -> model_files.ModelFile:
    return model_files.hugging_face(_REPO, _REVISION, path, size, sha256)


_VOCAB = _file("vocab.json", 1313, "f96ba7baac25095152c28d9d23bca33685cd7411aad802f9fb1c9a3d2b06d046")
# language -> (int4 model, voice pack)
_FILES = {
    "en": (
        _file("kitten_tts_2_nano_en_int4.onnx", 8832023, "f6a5c905c0cdc079c224dd569e934dd7aa1a3fd10b045624b34d3128779c21c2"),
        _file("voices_en.npz", 5224846, "8dd673489b0130f23dd32d8c8b7cd49cf454cad029eaa6f0cd8c0f386c374e3e"),
    ),
    "de": (
        _file("kitten_tts_2_nano_de_int4.onnx", 8832665, "74597d6263a5643563fcedbba72b718935524905926cf265d7763746b4799c87"),
        _file("voices_de.npz", 2089942, "6e2d792497a0097ce8deec3ec1ead649653dcaf7c1819faadc2789e89ac31827"),
    ),
    "es": (
        _file("kitten_tts_2_nano_es_int4.onnx", 8832919, "297a4206f32ff99b235916f633cd0b6d9838e0eed2280c2b12b418448c97995c"),
        _file("voices_es.npz", 2089950, "e88542f65387a9b00700ba0b65361ac6329cfc35a97386a6cd232267f8e50052"),
    ),
    "fr": (
        _file("kitten_tts_2_nano_fr_int4.onnx", 8832919, "0220989ea1ce4418ea12215d3ab00c77e7718df723db3671b3bf52ae1d40f332"),
        _file("voices_fr.npz", 1567482, "0ea74dde2948acc3a5e7ebb664a2cbc0e7c6d021ffdaf3edbbb1707a35355c22"),
    ),
    "hi": (
        _file("kitten_tts_2_nano_hi_int4.onnx", 8832665, "f3279d0028314d6e3658b80ebbce1dcf28e1f6618925308a25b75315d8870a08"),
        _file("voices_hi.npz", 2089954, "10a0e6474419bfda843adede81ca3cb22cfd428319a40979ecb26761fb2cce3d"),
    ),
    "it": (
        _file("kitten_tts_2_nano_it_int4.onnx", 8832665, "b37da4a620fbe0fd2ac64537e46fa90ce5af27d838cb37d4438f6b47247bfa56"),
        _file("voices_it.npz", 2089974, "314a0321a0764c0af60b59b71db4b2df276eb0013a797e51a03fabec6fcb9355"),
    ),
    "pt": (
        _file("kitten_tts_2_nano_pt_int4.onnx", 8832665, "5597ba35140af6742793b05be460818bf88782bb6590ed22e7c944b92017436b"),
        _file("voices_pt.npz", 2089960, "080d85a7f4d3b3ab5deb83bd7f4ba3278ef040a0be86b743ca80ad4a9e277807"),
    ),
    "ru": (
        _file("kitten_tts_2_nano_ru_int4.onnx", 8829593, "a699efe6ad0f891e4cb7f79c8c9361dbfac79f8f6fa01748551aa9be46b5c534"),
        _file("voices_ru.npz", 2089956, "833bb1d28a719c0ce4fd969bf1377ea03099fa1e6714949e0df5b0fd5c1bebe7"),
    ),
}
# language -> (locale shown, eSpeak NG voice that writes its phonemes)
_LANGUAGES = {
    "en": ("en-US", "en-us"), "de": ("de-DE", "de"), "es": ("es-ES", "es"), "fr": ("fr-FR", "fr-fr"),
    "hi": ("hi-IN", "hi"), "it": ("it-IT", "it"), "pt": ("pt-BR", "pt-br"), "ru": ("ru-RU", "ru"),
}
# name -> (language, gender, what it sounds like). Names are unique.
_VOICES = {
    "Danny": ("en", "Male", "cheerful podcast host"),
    "Max": ("en", "Male", "energetic sports announcer"),
    "Otis": ("en", "Male", "rumbling blues musician"),
    "Vincent": ("en", "Male", "hushed museum guide"),
    "Edith": ("en", "Female", "elderly grandmother"),
    "Eleanor": ("en", "Female", "somber historian"),
    "Grace": ("en", "Female", "soothing nurse"),
    "Iris": ("en", "Female", "hushed museum guide"),
    "Martha": ("en", "Female", "weathered radio journalist"),
    "Serena": ("en", "Female", "gentle yoga instructor"),
    "Anna": ("de", "Female", "German"), "Mia": ("de", "Female", "German"),
    "Lukas": ("de", "Male", "German"), "Paul": ("de", "Male", "German"),
    "Sofia": ("es", "Female", "Spanish"), "Elena": ("es", "Female", "Spanish"),
    "Pablo": ("es", "Male", "Spanish"), "Mateo": ("es", "Male", "Spanish"),
    "Juliette": ("fr", "Female", "French"), "Gabriel": ("fr", "Male", "French"),
    "Nicolas": ("fr", "Male", "French"),
    "Priya": ("hi", "Female", "Hindi"), "Ananya": ("hi", "Female", "Hindi"),
    "Arjun": ("hi", "Male", "Hindi"), "Vikram": ("hi", "Male", "Hindi"),
    "Francesca": ("it", "Female", "Italian"), "Alessandro": ("it", "Male", "Italian"),
    "Giorgio": ("it", "Male", "Italian"), "Davide": ("it", "Male", "Italian"),
    "Juliana": ("pt", "Female", "Portuguese"), "Larissa": ("pt", "Female", "Portuguese"),
    "Gustavo": ("pt", "Male", "Portuguese"), "Caio": ("pt", "Male", "Portuguese"),
    "Olga": ("ru", "Female", "Russian"), "Tatiana": ("ru", "Female", "Russian"),
    "Sergei": ("ru", "Male", "Russian"), "Alexei": ("ru", "Male", "Russian"),
}


# ------------------------------------------------------------------ app side
def available() -> bool:
    """True when the parts shared with Piper are installed."""
    try:
        return all(importlib.util.find_spec(m) for m in ("piper_tts", "onnxruntime", "numpy"))
    except (ImportError, ValueError):
        return False


def _folder():
    return model_files.models_dir("kitten")


def _language_files(lang: str) -> list[model_files.ModelFile]:
    return [_VOCAB, *_FILES[lang]]


def is_installed(voice: str) -> bool:
    return voice in _VOICES and model_files.installed(_folder(), _language_files(_VOICES[voice][0]))


def list_voices() -> list[dict]:
    """Every voice, the ones that still need a download included."""
    ready = {lang: model_files.installed(_folder(), _language_files(lang)) for lang in _FILES}
    voices = []
    for name, (lang, gender, description) in _VOICES.items():
        note = "" if ready[lang] else ", downloads when picked"
        voices.append({
            "name": name, "gender": gender, "locale": _LANGUAGES[lang][0],
            "label": f"{name} - {description} ({gender}, {_LANGUAGES[lang][0]}{note})",
        })
    return voices


def ensure_voice(voice: str, log=None) -> None:
    lang = _VOICES[voice][0]
    model_files.ensure(_folder(), _language_files(lang), f"Kitten voices ({_LANGUAGES[lang][0]})", log)


def resolve(voice: str | None, preferred: str) -> str | None:
    """An installed voice: ``voice``, else ``preferred``, else any, else None."""
    for name in (voice, preferred, DEFAULT_VOICE, *_VOICES):
        if name and is_installed(name):
            return name
    return None


_worker = helper_process.HelperProcess(
    "Kitten", lambda: helper_process.helper_command("--kitten-worker", __file__)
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
# eSpeak NG's IPA to the symbols the model was trained on. The tables are
# misaki 0.9.4's (Apache-2.0, https://github.com/hexgrad/misaki), which the
# model's own front end uses, longest match first.
_ENGLISH = sorted({
    "ʔˌn\u0329": "ʔn", "ʔn\u0329": "ʔn", "aɪ": "I", "aʊ": "W", "dʒ": "ʤ", "eɪ": "A", "e": "A",
    "tʃ": "ʧ", "ɔɪ": "Y", "əl": "ᵊl", "ʲo": "jo", "ʲə": "jə", "ʲ": "", "ɚ": "əɹ", "r": "ɹ",
    "x": "k", "ç": "k", "ɐ": "ə", "ɬ": "l", "\u0303": "",
}.items(), key=lambda kv: -len(kv[0]))
_ENGLISH_AFTER = (
    ("oʊ", "O"), ("ɜːɹ", "ɜɹ"), ("ɜː", "ɜɹ"), ("ɪə", "iə"), ("ː", ""), ("o", "ɔ"), ("ɾ", "T"),
    ("ʔ", "t"), ("ɹɹ", "ɹ"),
)
_OTHER = (
    ("aɪ", "I"), ("aʊ", "W"), ("dz", "ʣ"), ("dʒ", "ʤ"), ("eɪ", "A"), ("oʊ", "O"), ("əʊ", "Q"),
    ("ss", "S"), ("ts", "ʦ"), ("tʃ", "ʧ"), ("ɔɪ", "Y"), ("-", ""), ("ɭ", "l"), ("ɫ", "l"),
)
_MAX_PHONEMES = 350  # longest input the model saw in training
_END_TOKEN = 10
_GAP_SECONDS = 0.15

_model: dict = {}  # the one language in memory: lang, session, vocab, styles
_model_lock = threading.Lock()


def to_model_phonemes(ipa: str, lang: str) -> str:
    ipa = unicodedata.normalize("NFD", ipa)
    if lang != "en":
        ipa = unicodedata.normalize("NFC", ipa)
        for old, new in _OTHER:
            ipa = ipa.replace(old, new)
        return ipa
    for old, new in _ENGLISH:
        ipa = ipa.replace(old, new)
    ipa = re.sub(r"(\S)\u0329", r"ᵊ\1", ipa).replace("\u0329", "")
    for old, new in _ENGLISH_AFTER:
        ipa = ipa.replace(old, new)
    return ipa


def split_phonemes(sentences: list[str], limit: int = _MAX_PHONEMES) -> list[str]:
    """Join sentences into chunks of at most ``limit``, cutting at spaces if needed."""
    chunks: list[str] = []
    for sentence in sentences:
        sentence = sentence.strip()
        if chunks and sentence and len(chunks[-1]) + 1 + len(sentence) <= limit:
            chunks[-1] += " " + sentence
            continue
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 1, limit)
            cut = cut if cut > 0 else limit
            chunks.append(sentence[:cut])
            sentence = sentence[cut:].strip()
        if sentence:
            chunks.append(sentence)
    return chunks


def _load(voice: str) -> dict:
    """The model of ``voice``'s language; one language stays in memory."""
    lang = _VOICES[voice][0]
    if _model.get("lang") == lang:
        return _model
    import numpy as np
    import onnxruntime
    from piper_tts.phonemize_espeak import EspeakPhonemizer

    from piper_engine import INFERENCE_THREADS

    phonemizer = _model.get("phonemizer") or EspeakPhonemizer()
    _model.clear()
    trim_heap()
    model, styles = _FILES[lang]
    opts = onnxruntime.SessionOptions()
    opts.enable_cpu_mem_arena = False  # see piper_engine._load_lean
    opts.intra_op_num_threads = INFERENCE_THREADS
    opts.inter_op_num_threads = 1
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = onnxruntime.InferenceSession(
        str(_folder() / model.name), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    vocab = json.loads((_folder() / _VOCAB.name).read_text(encoding="utf-8"))
    with np.load(_folder() / styles.name) as pack:
        voices = {key: pack[key] for key in pack.files}
    _model.update(lang=lang, session=session, vocab=vocab, styles=voices, phonemizer=phonemizer)
    return _model


def _speak_chunk(model: dict, voice: str, phonemes: str, first: bool):
    import numpy as np

    vocab = model["vocab"]
    ids = [vocab[c] for c in phonemes if c in vocab]
    if not ids:
        return np.zeros(0, dtype=np.float32)
    tokens = [0, *ids, _END_TOKEN, 0]
    styles = model["styles"][voice.lower()]  # one style row per input length
    style = styles[min(len(tokens) - 1, len(styles) - 1)][None].astype(np.float32)
    samples, durations = model["session"].run(None, {
        "input_ids": np.array([tokens], dtype=np.int64),
        "style": style,
        "speed": np.array([1.0], dtype=np.float32),
    })
    samples = np.clip(samples.ravel().astype(np.float32), -1.0, 1.0)
    # Cut the padding tokens' frames, as the model's own code does.
    per_frame = max(1, round(len(samples) / max(int(durations.sum()), 1)))
    lead = 0 if first else max(0, int(durations[0]) - 1) * per_frame
    trail = max(0, int(durations[-1]) - 1) * per_frame
    if lead + trail + per_frame < len(samples):
        samples = samples[lead:len(samples) - trail]
    return samples


def _synthesize_here(text: str, voice: str) -> bytes:
    import numpy as np

    with _model_lock:
        model = _load(voice)
        lang = model["lang"]
        sentences = [
            to_model_phonemes("".join(s), lang)
            for s in model["phonemizer"].phonemize(_LANGUAGES[lang][1], text)
        ]
        gap = np.zeros(int(_GAP_SECONDS * SAMPLE_RATE), dtype=np.float32)
        parts = []
        for i, chunk in enumerate(split_phonemes(sentences)):
            samples = _speak_chunk(model, voice, chunk, first=i == 0)
            if len(samples):
                parts += [samples, gap]
    if not parts:
        raise RuntimeError("Kitten had nothing to say")
    pcm = (np.concatenate(parts[:-1]) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    trim_heap()
    return buf.getvalue()


def worker_main() -> None:
    helper_process.serve("twitchtts-kitten", _load, _synthesize_here)


if __name__ == "__main__":
    worker_main()
