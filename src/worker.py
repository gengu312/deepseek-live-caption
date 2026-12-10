#!/usr/bin/env python3
"""Warm local Qwen3-ASR-1.7B + DeepSeek real-time meeting subtitle & transcript worker."""

import array
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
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
DEFAULT_LOCAL_MODEL_DIR = os.path.expanduser("~/.local/share/models/asr/Qwen3-ASR-1.7B-bf16")
DEFAULT_HF_MODEL_ID = "mlx-community/Qwen3-ASR-1.7B-bf16"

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


def resolve_model_path() -> str:
    env_model = os.environ.get("ASR_MODEL_PATH", "").strip()
    if env_model:
        return os.path.expanduser(env_model)
    if os.path.isdir(DEFAULT_LOCAL_MODEL_DIR):
        return DEFAULT_LOCAL_MODEL_DIR
    return DEFAULT_HF_MODEL_ID


def load_config() -> dict:
    defaults = {
        "api_key": "",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com/chat/completions",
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
        self.asr_queue: "queue.Queue[bytes | None]" = queue.Queue(maxsize=16)
        self.tx_pool = ThreadPoolExecutor(max_workers=2)
        self.seq = 0
        self.seq_lock = threading.Lock()
        self.context_ring: deque[tuple[str, str]] = deque(maxlen=3)
        self.context_lock = threading.Lock()
        self.transcript_lock = threading.Lock()
        self.transcript_path = self._create_transcript_file()
        self.model = None
        self.model_label = os.path.basename(resolve_model_path().rstrip("/"))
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
            f.write("> 本地 Qwen3-ASR 语音识别 + DeepSeek 实时翻译自动记录\n\n")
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

    def load_asr_model(self) -> None:
        model_ref = resolve_model_path()
        self.model_label = os.path.basename(model_ref.rstrip("/"))
        emit({"type": "status", "text": f"正在加载本地 {self.model_label} GPU 语音模型…"})
        t0 = time.time()
        from mlx_audio.stt.utils import load_model

        self.model = load_model(model_ref)
        dt = time.time() - t0
        emit(
            {
                "type": "ready",
                "model": self.model_label,
                "load_sec": round(dt, 2),
                "transcript_file": self.transcript_path,
                "config_public": self._public_config(),
            }
        )

    def _public_config(self) -> dict:
        with self.cfg_lock:
            k = self.cfg.get("api_key", "")
            masked = f"{k[:7]}…{k[-4:]}" if len(k) > 12 else ("已配置" if k else "")
            return {
                "has_key": bool(k),
                "key_masked": masked,
                "model": self.cfg.get("model", "deepseek-flash"),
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

    def _process_pcm(self, pcm_bytes: bytes) -> None:
        if self.model is None:
            return
        tmp_wav = None
        try:
            fd, tmp_wav = tempfile.mkstemp(prefix="dslc_", suffix=".wav")
            os.close(fd)
            write_wav(tmp_wav, pcm_bytes)
            with self.cfg_lock:
                direction = self.cfg.get("direction", "en2zh")
                glossary = list(self.cfg.get("glossary", []))
            asr_lang = "en" if direction == "en2zh" else ("zh" if direction == "zh2en" else None)
            kwargs = {}
            if asr_lang:
                kwargs["language"] = asr_lang
            if glossary:
                kwargs["context"] = ", ".join(glossary[:30])
            try:
                res = self.model.generate(tmp_wav, **kwargs)
            except TypeError:
                kwargs.pop("context", None)
                res = self.model.generate(tmp_wav, **kwargs)

            text = (getattr(res, "text", None) or str(res)).strip()
            if len(text) < 2 or not any(ch.isalnum() for ch in text):
                return

            with self.seq_lock:
                self.seq += 1
                item_id = self.seq
            ts = datetime.now().strftime("%H:%M:%S")
            emit({"type": "asr", "id": item_id, "ts": ts, "original": text})
            self.tx_pool.submit(self._translate_item, item_id, ts, text)
        except Exception as e:
            emit({"type": "error", "text": f"本地语音识别异常：{e}"})
        finally:
            if tmp_wav and os.path.exists(tmp_wav):
                try:
                    os.remove(tmp_wav)
                except OSError:
                    pass

    def _translate_item(self, item_id: int, ts: str, original: str) -> None:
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
        """Generate an English speech sample via macOS say, run through local ASR + DeepSeek."""
        emit({"type": "status", "text": f"正在运行端到端模拟测试（本地 {self.model_label} + DeepSeek）…"})
        aiff_path = None
        wav_path = None
        try:
            fd1, aiff_path = tempfile.mkstemp(prefix="dslc_test_", suffix=".aiff")
            os.close(fd1)
            fd2, wav_path = tempfile.mkstemp(prefix="dslc_test_", suffix=".wav")
            os.close(fd2)
            sample_text = (
                "Hi team, during today's meeting we will review the Q4 production schedule, "
                "supply chain milestones, and our ERP integration plan."
            )
            subprocess.run(["say", "-v", "Samantha", sample_text, "-o", aiff_path], check=True)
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
                with self.cfg_lock:
                    for key in ("model", "direction", "theme", "glossary", "base_url", "transcript_dir"):
                        if key in patch:
                            self.cfg[key] = patch[key]
                    if "api_key" in patch and str(patch["api_key"]).strip():
                        self.cfg["api_key"] = str(patch["api_key"]).strip()
                    save_config(self.cfg)
                emit({"type": "config_saved", "config_public": self._public_config()})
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
