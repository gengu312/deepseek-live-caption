#!/usr/bin/env python3
"""Warm local MLX ASR (Cohere Transcribe 2.0 / Nano / Qwen3-ASR) + DeepSeek real-time subtitle worker."""

import array
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import gc
import inspect
import json
import math
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave

SAMPLE_RATE = 16000
CONFIG_PATH = os.path.expanduser("~/.config/deepseek-live-caption/config.json")
ASR_LOCAL_ROOT = os.path.expanduser("~/.local/share/models/asr")

# Built-in ASR engine presets (ordered from fastest lightweight to Chinese/hotword specialist)
ASR_PRESETS = {
    "cohere-2.0-nano": {
        "label": "Cohere 2.0 Nano · 极速轻量 (554MB)",
        "short": "Cohere 2.0 Nano",
        "local_dir": os.path.join(ASR_LOCAL_ROOT, "cohere-transcribe-2.0-nano-8bit"),
        "hf_id": "mlx-community/cohere-transcribe-2.0-nano-8bit",
        "size_hint": "554 MB",
    },
    "cohere-2.0": {
        "label": "Cohere 2.0 (2B) · 英文高精 (2.4GB)",
        "short": "Cohere 2.0 (2B)",
        "local_dir": os.path.join(ASR_LOCAL_ROOT, "cohere-transcribe-2.0-8bit"),
        "hf_id": "mlx-community/cohere-transcribe-2.0-8bit",
        "size_hint": "2.4 GB",
    },
    "qwen3-asr-1.7b": {
        "label": "Qwen3-ASR 1.7B · 中文/方言/热词 (3.8GB)",
        "short": "Qwen3-ASR 1.7B",
        "local_dir": os.path.join(ASR_LOCAL_ROOT, "Qwen3-ASR-1.7B-bf16"),
        "hf_id": "mlx-community/Qwen3-ASR-1.7B-bf16",
        "size_hint": "3.8 GB",
    },
}
AUTO_PREFERENCE_BY_DIR = {
    "en2zh": ("cohere-2.0-nano", "cohere-2.0", "qwen3-asr-1.7b"),
    "zh2en": ("qwen3-asr-1.7b", "cohere-2.0", "cohere-2.0-nano"),
    "auto2zh": ("qwen3-asr-1.7b", "cohere-2.0", "cohere-2.0-nano"),
}
AUTO_PREFERENCE = ("cohere-2.0-nano", "cohere-2.0", "qwen3-asr-1.7b")

# VAD / segmentation parameters tuned for low-latency meeting speech
SPEECH_RMS_THRESHOLD = 0.011
SILENCE_RMS_THRESHOLD = 0.0075
SILENCE_HANGOVER_SEC = 0.70
MIN_SPEECH_SEC = 0.75
MAX_SEGMENT_SEC = 6.5
PRE_ROLL_SEC = 0.25
OVERLAP_TAIL_SEC = 0.30

stdout_lock = threading.Lock()


def emit(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False)
    with stdout_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def list_asr_presets_status() -> list[dict]:
    items = []
    for key in AUTO_PREFERENCE:
        meta = ASR_PRESETS[key]
        items.append(
            {
                "id": key,
                "label": meta["label"],
                "short": meta["short"],
                "size_hint": meta["size_hint"],
                "installed": os.path.isdir(meta["local_dir"]),
            }
        )
    return items


def resolve_asr_target(selected: str, direction: str = "en2zh") -> tuple[str, str, str]:
    """Return (effective_key, model_ref_path_or_hf_id, display_label).

    When selected == 'auto', smart-routes by translation direction:
      - en2zh   -> prefer Cohere 2.0 Nano (fastest English) -> Cohere 2.0 -> Qwen3-ASR 1.7B
      - zh2en   -> prefer Qwen3-ASR 1.7B (best Chinese oral/hotwords) -> Cohere 2.0 -> Nano
      - auto2zh -> prefer Qwen3-ASR 1.7B (best code-switching) -> Cohere 2.0 -> Nano
    """
    env_model = os.environ.get("ASR_MODEL_PATH", "").strip()
    if env_model:
        expanded = os.path.expanduser(env_model)
        return "custom", expanded, os.path.basename(expanded.rstrip("/")) or expanded

    key = (selected or "auto").strip()
    if key == "auto":
        prefs = AUTO_PREFERENCE_BY_DIR.get(direction, AUTO_PREFERENCE)
        for candidate in prefs:
            if os.path.isdir(ASR_PRESETS[candidate]["local_dir"]):
                key = candidate
                break
        else:
            key = "cohere-2.0-nano"

    if key in ASR_PRESETS:
        meta = ASR_PRESETS[key]
        ref = meta["local_dir"] if os.path.isdir(meta["local_dir"]) else meta["hf_id"]
        return key, ref, meta["short"]

    expanded = os.path.expanduser(key)
    label = os.path.basename(expanded.rstrip("/")) or key
    return "custom", expanded, label


def load_config() -> dict:
    defaults = {
        "api_key": "",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com/chat/completions",
        "asr_model": "auto",
        "asr_clean_mode": True,
        "direction": "en2zh",
        "theme": "system",
        "glossary": [],
        "transcript_dir": os.path.expanduser("~/Documents/MeetingTranscripts"),
    }
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            defaults.update(data)
    except Exception:
        pass
    return defaults


def save_config(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def pcm16_rms(raw_bytes: bytes) -> float:
    if len(raw_bytes) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(raw_bytes[: len(raw_bytes) - (len(raw_bytes) % 2)])
    if not samples:
        return 0.0
    acc = sum(s * s for s in samples)
    return math.sqrt(acc / len(samples)) / 32768.0


def write_wav(path: str, pcm_bytes: bytes) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_bytes)


class MeetingWorker:
    def __init__(self) -> None:
        self.cfg = load_config()
        self.cfg_lock = threading.Lock()
        self.model_lock = threading.Lock()
        self.asr_queue: "queue.Queue[bytes | None]" = queue.Queue(maxsize=16)
        self.tx_pool = ThreadPoolExecutor(max_workers=2)
        self.seq = 0
        self.seq_lock = threading.Lock()
        self.context_ring: deque[tuple[str, str]] = deque(maxlen=3)
        self.context_lock = threading.Lock()
        self.transcript_lock = threading.Lock()
        self.transcript_path = self._create_transcript_file()

        self.model = None
        self.active_asr_key = "auto"
        self.model_label = ""
        self.model_caps = {
            "transcript_mode": False,
            "hotwords": False,
            "context": False,
        }
        self.running = True

        self.pre_roll: deque[bytes] = deque(maxlen=max(1, int(PRE_ROLL_SEC / 0.1)))
        self.speech_buf = bytearray()
        self.in_speech = False
        self.silence_sec = 0.0
        self.speech_sec = 0.0

    def _create_transcript_file(self) -> str:
        with self.cfg_lock:
            tdir = os.path.expanduser(self.cfg.get("transcript_dir", "~/Documents/MeetingTranscripts"))
        os.makedirs(tdir, exist_ok=True)
        now = datetime.now()
        fname = now.strftime("%Y-%m-%d_%H-%M-%S_会议逐字稿.md")
        path = os.path.join(tdir, fname)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# 会议实时双语逐字稿（{now.strftime('%Y-%m-%d %H:%M')}）\n\n")
            f.write("> 本地 MLX 语音识别 + DeepSeek 实时翻译自动记录\n\n")
        return path

    def _append_transcript(self, ts: str, original: str, translated: str) -> None:
        with self.transcript_lock:
            try:
                with open(self.transcript_path, "a", encoding="utf-8") as f:
                    f.write(f"- **[{ts}]**\n")
                    f.write(f"  - 原文：{original}\n")
                    if translated:
                        f.write(f"  - 译文：{translated}\n")
                    f.write("\n")
                    f.flush()
            except Exception as e:
                emit({"type": "error", "text": f"逐字稿写入失败：{e}"})

    def _inspect_caps(self, model) -> dict:
        try:
            params = set(inspect.signature(model.generate).parameters.keys())
        except Exception:
            params = set()
        return {
            "transcript_mode": "transcript_mode" in params,
            "hotwords": "hotwords" in params,
            "context": "context" in params,
        }

    def load_asr_model(self, requested_key: str | None = None, direction: str | None = None) -> None:
        with self.cfg_lock:
            sel = requested_key if requested_key is not None else self.cfg.get("asr_model", "auto")
            cur_dir = direction if direction is not None else self.cfg.get("direction", "en2zh")
        eff_key, model_ref, label = resolve_asr_target(sel, cur_dir)
        is_local = os.path.isdir(model_ref)
        loading_hint = (
            f"正在加载本地 {label} GPU 语音模型…"
            if is_local
            else f"正在下载并加载 {label}（首次需联网下载权重）…"
        )
        emit({"type": "asr_loading", "model": label, "asr_key": eff_key, "text": loading_hint})

        t0 = time.time()
        try:
            import mlx.core as mx
            from mlx_audio.stt.utils import load_model

            with self.model_lock:
                if self.model is not None:
                    self.model = None
                    gc.collect()
                    mx.clear_cache()
                loaded = load_model(model_ref)
                self.model = loaded
                self.active_asr_key = eff_key
                self.model_label = label
                self.model_caps = self._inspect_caps(loaded)

            dt = time.time() - t0
            emit(
                {
                    "type": "ready",
                    "model": self.model_label,
                    "asr_key": self.active_asr_key,
                    "load_sec": round(dt, 2),
                    "transcript_file": self.transcript_path,
                    "config_public": self._public_config(),
                }
            )
        except Exception as e:
            emit({"type": "error", "text": f"加载语音模型 {label} 失败：{e}（请确认已升级 mlx-audio >= 0.6.10）"})

    def _public_config(self) -> dict:
        with self.cfg_lock:
            k = self.cfg.get("api_key", "")
            masked = f"{k[:7]}…{k[-4:]}" if len(k) > 12 else ("已配置" if k else "")
            return {
                "has_key": bool(k),
                "key_masked": masked,
                "model": self.cfg.get("model", "deepseek-flash"),
                "asr_model": self.cfg.get("asr_model", "auto"),
                "asr_active": self.active_asr_key,
                "asr_label": self.model_label,
                "asr_clean_mode": bool(self.cfg.get("asr_clean_mode", True)),
                "asr_supports_clean": bool(self.model_caps.get("transcript_mode", False)),
                "asr_supports_hotwords": bool(self.model_caps.get("hotwords", False)),
                "asr_presets": list_asr_presets_status(),
                "direction": self.cfg.get("direction", "en2zh"),
                "theme": self.cfg.get("theme", "system"),
                "glossary": self.cfg.get("glossary", []),
                "transcript_dir": self.cfg.get("transcript_dir", ""),
            }

    def feed_audio(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        chunk_sec = (len(pcm_bytes) / 2) / SAMPLE_RATE
        rms = pcm16_rms(pcm_bytes)

        if not self.in_speech:
            self.pre_roll.append(pcm_bytes)
            if rms >= SPEECH_RMS_THRESHOLD:
                self.in_speech = True
                self.speech_buf = bytearray()
                for pre in self.pre_roll:
                    self.speech_buf.extend(pre)
                self.speech_sec = (len(self.speech_buf) / 2) / SAMPLE_RATE
                self.silence_sec = 0.0
        else:
            self.speech_buf.extend(pcm_bytes)
            self.speech_sec += chunk_sec
            if rms < SILENCE_RMS_THRESHOLD:
                self.silence_sec += chunk_sec
            else:
                self.silence_sec = 0.0

            if self.silence_sec >= SILENCE_HANGOVER_SEC:
                self._commit_segment(keep_tail=False)
            elif self.speech_sec >= MAX_SEGMENT_SEC:
                self._commit_segment(keep_tail=True)

    def flush_audio(self) -> None:
        if self.in_speech and self.speech_sec >= 0.45:
            self._commit_segment(keep_tail=False)
        else:
            self.in_speech = False
            self.speech_buf = bytearray()
            self.speech_sec = 0.0
            self.silence_sec = 0.0

    def _commit_segment(self, keep_tail: bool) -> None:
        effective_sec = self.speech_sec - (self.silence_sec if not keep_tail else 0.0)
        payload = bytes(self.speech_buf)
        if keep_tail:
            tail_bytes = int(OVERLAP_TAIL_SEC * SAMPLE_RATE) * 2
            self.speech_buf = bytearray(payload[-tail_bytes:]) if len(payload) > tail_bytes else bytearray()
            self.speech_sec = (len(self.speech_buf) / 2) / SAMPLE_RATE
            self.silence_sec = 0.0
            self.in_speech = True
        else:
            self.speech_buf = bytearray()
            self.speech_sec = 0.0
            self.silence_sec = 0.0
            self.in_speech = False
            self.pre_roll.clear()

        if effective_sec < MIN_SPEECH_SEC and not keep_tail:
            return
        try:
            self.asr_queue.put_nowait(payload)
        except queue.Full:
            try:
                _ = self.asr_queue.get_nowait()
            except queue.Empty:
                pass
            self.asr_queue.put_nowait(payload)

    def asr_loop(self) -> None:
        while self.running:
            item = self.asr_queue.get()
            if item is None:
                break
            self._process_pcm(item)

    def _build_generate_kwargs(self, direction: str, glossary: list[str], clean_mode: bool, caps: dict) -> dict:
        kwargs = {}
        if direction == "en2zh":
            kwargs["language"] = "en"
        elif direction == "zh2en":
            kwargs["language"] = "zh"
        elif caps.get("transcript_mode"):
            kwargs["language"] = "auto"

        if caps.get("transcript_mode"):
            kwargs["transcript_mode"] = "clean" if clean_mode else "verbatim"
        if glossary:
            if caps.get("hotwords"):
                kwargs["hotwords"] = glossary[:30]
            elif caps.get("context"):
                kwargs["context"] = ", ".join(glossary[:30])
        return kwargs

    def _process_pcm(self, pcm_bytes: bytes) -> None:
        tmp_wav = None
        try:
            with self.cfg_lock:
                direction = self.cfg.get("direction", "en2zh")
                glossary = list(self.cfg.get("glossary", []))
                clean_mode = bool(self.cfg.get("asr_clean_mode", True))

            t0 = time.perf_counter()
            with self.model_lock:
                if self.model is None:
                    return
                caps = dict(self.model_caps)
                kwargs = self._build_generate_kwargs(direction, glossary, clean_mode, caps)

                # Prefer zero-disk in-memory float32 waveform; fall back to temp WAV if needed
                res = None
                try:
                    import numpy as np

                    trimmed = pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)]
                    audio_f32 = np.frombuffer(trimmed, dtype=np.int16).astype(np.float32) / 32768.0
                    res = self.model.generate(audio_f32, **kwargs)
                except Exception:
                    fd, tmp_wav = tempfile.mkstemp(prefix="dslc_", suffix=".wav")
                    os.close(fd)
                    write_wav(tmp_wav, pcm_bytes)
                    res = self.model.generate(tmp_wav, **kwargs)

            asr_ms = int((time.perf_counter() - t0) * 1000)
            text = (getattr(res, "text", None) or str(res)).strip()
            if len(text) < 2 or not any(ch.isalnum() for ch in text):
                return

            with self.seq_lock:
                self.seq += 1
                item_id = self.seq
            ts = datetime.now().strftime("%H:%M:%S")
            emit({"type": "asr", "id": item_id, "ts": ts, "original": text, "asr_ms": asr_ms})
            self.tx_pool.submit(self._translate_item, item_id, ts, text, asr_ms)
        except Exception as e:
            emit({"type": "error", "text": f"本地语音识别异常：{e}"})
        finally:
            if tmp_wav and os.path.exists(tmp_wav):
                try:
                    os.remove(tmp_wav)
                except OSError:
                    pass

    def _translate_item(self, item_id: int, ts: str, original: str, asr_ms: int = 0) -> None:
        with self.cfg_lock:
            api_key = self.cfg.get("api_key", "").strip()
            model = self.cfg.get("model", "deepseek-flash").strip() or "deepseek-flash"
            base_url = self.cfg.get("base_url", "https://api.deepseek.com/chat/completions").strip()
            direction = self.cfg.get("direction", "en2zh")
            glossary = list(self.cfg.get("glossary", []))

        if not api_key:
            emit({"type": "error", "text": "未配置 DeepSeek API Key，请在设置中填写"})
            self._append_transcript(ts, original, "")
            return

        target_desc = "简体中文" if direction in ("en2zh", "auto2zh") else "自然地道的商务英语"
        glossary_hint = f"\n专有名词/术语参考（保留原拼写或准确行业译法）：{', '.join(glossary)}" if glossary else ""

        with self.context_lock:
            recent = list(self.context_ring)
        ctx_block = ""
        if recent:
            lines = [f"- {o} => {t}" for o, t in recent]
            ctx_block = "\n前文参考（仅用于保持上下文和术语一致，不要重复翻译前文）：\n" + "\n".join(lines)

        system_prompt = (
            f"你是专业商务跨国会议实时同声传译。请将用户给出的当前一句会议字幕准确、简洁、自然地翻译为{target_desc}。\n"
            f"规则：只输出译文正文，不要加引号、前缀或解释；保留数字、缩写、公司名与人名；若原句不完整，按字面自然翻译，不要脑补原文未说的事实。{glossary_hint}{ctx_block}"
        )

        payload = {
            "model": model,
            "thinking": {"type": "disabled"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": original},
            ],
            "temperature": 0.1,
            "max_tokens": 600,
            "stream": False,
        }

        t0 = time.time()
        try:
            req = urllib.request.Request(
                base_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
            )
            with urllib.request.urlopen(req, timeout=18) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            translated = body["choices"][0]["message"]["content"].strip()
            latency_ms = int((time.time() - t0) * 1000)
            with self.context_lock:
                self.context_ring.append((original, translated))
            emit(
                {
                    "type": "translation",
                    "id": item_id,
                    "ts": ts,
                    "original": original,
                    "translated": translated,
                    "asr_ms": asr_ms,
                    "latency_ms": latency_ms,
                }
            )
            self._append_transcript(ts, original, translated)
        except urllib.error.HTTPError as e:
            msg = f"DeepSeek HTTP {e.code}"
            if e.code == 401:
                msg = "DeepSeek API Key 无效（401）"
            elif e.code == 402:
                msg = "DeepSeek 账户余额不足（402）"
            elif e.code == 429:
                msg = "DeepSeek 请求限流（429），稍后自动恢复"
            emit({"type": "error", "text": msg})
            self._append_transcript(ts, original, f"[翻译失败: {msg}]")
        except Exception as e:
            emit({"type": "error", "text": f"DeepSeek 翻译请求失败：{e}"})
            self._append_transcript(ts, original, f"[翻译失败: {e}]")

    def run_test_sample(self) -> None:
        """Generate a speech sample via macOS say, run through local ASR + DeepSeek."""
        with self.cfg_lock:
            direction = self.cfg.get("direction", "en2zh")
        emit({"type": "status", "text": f"正在运行端到端模拟测试（本地 {self.model_label} + DeepSeek）…"})
        aiff_path = None
        wav_path = None
        try:
            fd1, aiff_path = tempfile.mkstemp(prefix="dslc_test_", suffix=".aiff")
            os.close(fd1)
            fd2, wav_path = tempfile.mkstemp(prefix="dslc_test_", suffix=".wav")
            os.close(fd2)
            if direction == "zh2en":
                voice = "Tingting"
                sample_text = "今天下午我们重点复盘一下第四季度的生产排期、供应链里程碑和 ERP 集成计划。"
            else:
                voice = "Samantha"
                sample_text = (
                    "Um, hi team, during today's meeting we will review the Q4 production schedule, "
                    "supply chain milestones, and our ERP integration plan."
                )
            subprocess.run(["say", "-v", voice, sample_text, "-o", aiff_path], check=True)
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", aiff_path, "-ar", "16000", "-ac", "1", wav_path],
                check=True,
            )
            with wave.open(wav_path, "rb") as wf:
                pcm = wf.readframes(wf.getnframes())
            self.asr_queue.put(pcm)
        except Exception as e:
            emit({"type": "error", "text": f"模拟测试失败：{e}"})
        finally:
            for p in (aiff_path, wav_path):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def handle_command(self, obj: dict) -> None:
        cmd = obj.get("cmd")
        if cmd == "audio":
            b64 = obj.get("pcm16_b64", "")
            if b64:
                self.feed_audio(base64.b64decode(b64))
        elif cmd == "flush":
            self.flush_audio()
        elif cmd == "test_sample":
            threading.Thread(target=self.run_test_sample, daemon=True).start()
        elif cmd == "new_session":
            self.transcript_path = self._create_transcript_file()
            with self.context_lock:
                self.context_ring.clear()
            emit({"type": "session", "transcript_file": self.transcript_path})
        elif cmd == "set_config":
            patch = obj.get("config", {})
            if isinstance(patch, dict):
                need_reload_asr = False
                new_asr_choice = None
                new_dir_choice = None
                with self.cfg_lock:
                    prev_asr = self.cfg.get("asr_model", "auto")
                    prev_dir = self.cfg.get("direction", "en2zh")
                    for key in (
                        "model",
                        "direction",
                        "theme",
                        "glossary",
                        "base_url",
                        "transcript_dir",
                        "asr_model",
                        "asr_clean_mode",
                    ):
                        if key in patch:
                            self.cfg[key] = patch[key]
                    if "api_key" in patch and str(patch["api_key"]).strip():
                        self.cfg["api_key"] = str(patch["api_key"]).strip()
                    save_config(self.cfg)
                    cur_asr = self.cfg.get("asr_model", "auto")
                    cur_dir = self.cfg.get("direction", "en2zh")
                    if ("asr_model" in patch and cur_asr != prev_asr) or (
                        cur_asr == "auto" and "direction" in patch and cur_dir != prev_dir
                    ):
                        eff_new, _, _ = resolve_asr_target(cur_asr, cur_dir)
                        if eff_new != self.active_asr_key or (cur_asr not in ASR_PRESETS and cur_asr != "auto"):
                            need_reload_asr = True
                            new_asr_choice = cur_asr
                            new_dir_choice = cur_dir
                emit({"type": "config_saved", "config_public": self._public_config()})
                if need_reload_asr:
                    threading.Thread(
                        target=self.load_asr_model,
                        args=(new_asr_choice, new_dir_choice),
                        daemon=True,
                    ).start()
        elif cmd == "quit":
            self.running = False
            self.asr_queue.put(None)

    def run(self) -> None:
        self.load_asr_model()
        asr_thread = threading.Thread(target=self.asr_loop, daemon=True)
        asr_thread.start()
        try:
            for raw in sys.stdin:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                self.handle_command(obj)
                if not self.running:
                    break
        finally:
            self.running = False
            self.asr_queue.put(None)
            self.tx_pool.shutdown(wait=False)


if __name__ == "__main__":
    MeetingWorker().run()
