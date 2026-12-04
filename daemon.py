#!/usr/bin/env python3
"""
Hinglish dictation daemon — v7

Speed    : ~300 ms inference (transformers fp16 + SDPA, Apex model on GPU)
Model    : Oriserve/Whisper-Hindi2Hinglish-Apex (1.5 GB fp16 on GPU)
Cleanup  : Qwen2.5-1.5B-Instruct (GPU, Hinglish-aware) → S1-mini fallback → rule-based
Paragraphs: silence gaps ≥ 1.5s in Whisper timestamps → automatic \\n\\n breaks
Privacy  : 100% local. Audio in RAM-backed /tmp/opencode, deleted before inference.
Paste    : wl-copy to clipboard + Ctrl+Shift+V to paste in active window.

Push-to-talk: hold F10 → recording starts; release F10 → transcribe.
  Reads /dev/input directly via evdev — works on Wayland, no GNOME shortcut needed.
  GNOME shortcut still exists as backup (sends RECORD/STOP via socket).

Socket   : /tmp/hinglish-dictate.sock
Commands : RECORD | STOP | CANCEL | STATUS
"""

import os, sys, warnings, logging, socket, threading, subprocess, tempfile, time, signal
os.environ["TRANSFORMERS_VERBOSITY"] = "error"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["KERNELS_VERBOSITY"] = "0"            # silence kernels-community noise
warnings.filterwarnings("ignore")
logging.getLogger("transformers").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("httpcore").setLevel(logging.ERROR)
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)

# ── ydotool socket: ensure daemon can find ydotoold regardless of how it was started ──
# ydotoold puts its socket at $XDG_RUNTIME_DIR/.ydotool_socket (e.g. /run/user/1000/)
# but ydotool defaults to /tmp/.ydotool_socket. Set env if not already set.
if not os.environ.get("YDOTOOL_SOCKET"):
    _xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    _candidate = os.path.join(_xdg_runtime, ".ydotool_socket")
    if os.path.exists(_candidate):
        os.environ["YDOTOOL_SOCKET"] = _candidate
logging.getLogger("kernels").setLevel(logging.ERROR)

import soxr, soundfile as sf, numpy as np, torch
from pathlib import Path
from transformers import WhisperProcessor, WhisperForConditionalGeneration

# ── config file ───────────────────────────────────────────────────────────────
_CONFIG_FILE = Path(__file__).parent / "config.toml"

def _load_config():
    """Load config.toml; return dict with defaults for any missing keys."""
    cfg = {
        "hotkey":  {"key": "KEY_F10"},
        "paste":   {"method": "clipboard_paste", "paste_keys": "ctrl_shift_v", "paste_delay": 0.15},
        "audio":   {"sample_rate": 48000, "min_duration": 0.5},
        "cleanup": {"language": "auto"},
    }
    if not _CONFIG_FILE.exists():
        return cfg
    try:
        import tomllib                              # Python 3.11+
    except ImportError:
        try:
            import tomli as tomllib                # pip install tomli (3.10 and below)
        except ImportError:
            tomllib = None
    if tomllib is None:
        # Minimal TOML parser for the simple key=value pairs we use
        import re
        section = None
        with open(_CONFIG_FILE) as f:
            for line in f:
                line = line.split("#")[0].strip()
                if not line:
                    continue
                m = re.match(r'^\[(\w+)\]$', line)
                if m:
                    section = m.group(1)
                    continue
                m = re.match(r'^(\w+)\s*=\s*(.+)$', line)
                if m and section:
                    key, val = m.group(1), m.group(2).strip().strip('"').strip("'")
                    try:
                        val = float(val) if '.' in val else int(val)
                    except ValueError:
                        pass
                    cfg.setdefault(section, {})[key] = val
        return cfg
    with open(_CONFIG_FILE, "rb") as f:
        user = tomllib.load(f)
    # Merge user values over defaults
    for section, values in user.items():
        cfg.setdefault(section, {}).update(values)
    return cfg

CFG = _load_config()

# Resolve hotkey: accept "KEY_F10" name or plain integer
def _resolve_key(key_spec) -> int:
    if isinstance(key_spec, int):
        return key_spec
    from evdev import ecodes
    code = ecodes.ecodes.get(str(key_spec).upper())
    if code is None:
        raise ValueError(f"Unknown key name: {key_spec!r}. Use a KEY_* name from evdev.")
    return code

# Resolve paste key sequences: list of [keycode, ...] chords to press in order
_PASTE_SEQUENCES = {
    "ctrl_shift_v": [[29, 42, 47]],   # Ctrl+Shift+V  — terminals
    "ctrl_v":       [[29, 47]],        # Ctrl+V         — browsers, editors, GTK
    "both":         [[29, 42, 47], [29, 47]],  # both (may double-paste in terminal)
}

# ── static config ─────────────────────────────────────────────────────────────
MODEL_DIR     = Path(__file__).parent / "models" / "apex"
DAEMON_SOCKET = "/tmp/hinglish-dictate.sock"
LOG_FILE      = Path(__file__).parent / "daemon.log"
SAMPLE_RATE   = 16000
LANG          = "en"
TASK          = "transcribe"
DBUS_PATH     = "/com/hinglish/Dictation"
DBUS_IFACE    = "com.hinglish.Dictation"

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("hinglish")

# ── state ─────────────────────────────────────────────────────────────────────
state_lock     = threading.Lock()
state          = "IDLE"
rec_proc       = None
rec_path       = None
rec_start_time = None          # wall-clock time recording began

def emit_state(new_state: str):
    try:
        subprocess.Popen(
            ["dbus-send","--session","--type=signal",
             DBUS_PATH, f"{DBUS_IFACE}.StateChanged", f"string:{new_state}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except Exception as e:
        log.debug(f"dbus-send: {e}")

# ── model load ────────────────────────────────────────────────────────────────
log.info("Loading Apex model …")
t0 = time.time()
proc_  = WhisperProcessor.from_pretrained(MODEL_DIR)
model_ = WhisperForConditionalGeneration.from_pretrained(
    MODEL_DIR, dtype=torch.float16, device_map="cuda",
    attn_implementation="sdpa",
)
model_.eval()
# Fix generation_config to avoid per-call deprecation overhead
model_.generation_config.max_length = None
_suppress        = model_.generation_config.suppress_tokens
_begin_suppress  = model_.generation_config.begin_suppress_tokens
log.info(f"Apex ready in {time.time()-t0:.1f}s  ({torch.cuda.memory_allocated()/1024**3:.2f} GB VRAM)")

# ── hotwords (vocabulary hints) ───────────────────────────────────────────────
_HOTWORDS_FILE = Path(__file__).parent / "hotwords.txt"
_prompt_ids    = None   # pre-encoded prompt tensor, or None if no hotwords

def _load_hotwords():
    """
    Read hotwords.txt, encode as a Whisper prompt, and cache as a GPU tensor.
    Called once at startup and whenever the file changes (auto-reload).
    Returns the prompt token tensor or None if file missing / empty.
    """
    global _prompt_ids
    if not _HOTWORDS_FILE.exists():
        _prompt_ids = None
        return
    words = []
    with open(_HOTWORDS_FILE) as f:
        for line in f:
            line = line.split("#")[0].strip()
            if line:
                words.append(line)
    if not words:
        _prompt_ids = None
        return
    prompt_text = ", ".join(words)
    try:
        ids = proc_.get_prompt_ids(prompt_text, return_tensors="pt")
        _prompt_ids = ids.to("cuda")
        log.info(f"Hotwords loaded: {len(words)} entries ({ids.shape[0]} tokens) → prompt bias active")
    except Exception as e:
        log.warning(f"Hotwords: could not encode ({e}), running without prompt bias")
        _prompt_ids = None

_load_hotwords()

# Watch hotwords file for changes and auto-reload (no daemon restart needed)
def _watch_hotwords():
    last_mtime = _HOTWORDS_FILE.stat().st_mtime if _HOTWORDS_FILE.exists() else 0
    while True:
        time.sleep(5)
        try:
            mtime = _HOTWORDS_FILE.stat().st_mtime if _HOTWORDS_FILE.exists() else 0
            if mtime != last_mtime:
                last_mtime = mtime
                _load_hotwords()
        except Exception:
            pass

threading.Thread(target=_watch_hotwords, daemon=True).start()

# ── cleanup module ────────────────────────────────────────────────────────────
import importlib.util, sys as _sys
_cleanup_mod = None

def _get_cleanup():
    global _cleanup_mod
    if _cleanup_mod is not None:
        return _cleanup_mod
    spec = importlib.util.spec_from_file_location(
        "cleanup", Path(__file__).parent / "cleanup.py"
    )
    _cleanup_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(_cleanup_mod)
    return _cleanup_mod

def run_cleanup(text: str) -> str:
    try:
        return _get_cleanup().clean(text)
    except Exception as e:
        log.warning(f"Cleanup error: {e}")
        return text

def _warmup_cleanup():
    """Pre-load S1 Mini LLM in background so first real call is instant."""
    try:
        mod = _get_cleanup()
        mod._load_llm()
        log.info("S1 Mini pre-warmed")
    except Exception as e:
        log.warning(f"S1 Mini warmup failed: {e}")

# Start LLM warmup immediately after Whisper model loads (background thread)
threading.Thread(target=_warmup_cleanup, daemon=True).start()

# ── push-to-talk: F10 (or configured key) via evdev ──────────────────────────
try:
    PTT_KEY = _resolve_key(CFG["hotkey"]["key"])
    log.info(f"PTT key: {CFG['hotkey']['key']} (keycode {PTT_KEY})")
except Exception as e:
    PTT_KEY = 68   # fallback to F10
    log.warning(f"Could not resolve hotkey ({e}), falling back to KEY_F10")

def _watch_keyboard(device_path: str):
    """
    Watch one keyboard device for F10 down/up.
    Does NOT grab exclusively — F10 still reaches compositor normally.
    Auto-retries on disconnect (Bluetooth keyboards come and go).
    """
    import evdev
    from evdev import ecodes
    while True:
        try:
            dev = evdev.InputDevice(device_path)
            log.info(f"PTT: watching {device_path} ({dev.name})")
            for event in dev.read_loop():
                if event.type != ecodes.EV_KEY:
                    continue
                if event.code != PTT_KEY:
                    continue
                if event.value == 1:       # key-down → start recording
                    threading.Thread(target=start_recording, daemon=True).start()
                elif event.value == 0:     # key-up → stop and transcribe
                    threading.Thread(target=stop_and_transcribe, daemon=True).start()
                # value == 2 is key-repeat — ignore
        except PermissionError:
            log.warning(f"PTT: no permission for {device_path} — user must be in 'input' group")
            return   # permanent error, don't retry
        except FileNotFoundError:
            # Device removed (Bluetooth disconnect) — wait and retry
            log.debug(f"PTT: {device_path} not found, waiting for reconnect …")
            time.sleep(2)
        except OSError as e:
            # e.g. Errno 19 (No such device) on disconnect
            log.debug(f"PTT: {device_path} disconnected ({e}), retrying in 2s …")
            time.sleep(2)
        except Exception as e:
            log.warning(f"PTT: watcher for {device_path} error: {e}, retrying in 5s …")
            time.sleep(5)

def _ptt_scanner():
    """
    Continuously scan for keyboards with F10 and start a watcher thread for each.
    Re-scans every 5 s so newly connected keyboards (Bluetooth) are picked up.
    """
    import evdev
    from evdev import ecodes
    watched = set()
    while True:
        try:
            for path in evdev.list_devices():
                if path in watched:
                    continue
                try:
                    dev = evdev.InputDevice(path)
                    caps = dev.capabilities()
                    if ecodes.EV_KEY not in caps or PTT_KEY not in caps[ecodes.EV_KEY]:
                        continue
                    if any(x in dev.name.lower() for x in ("ydotoold", "virtual")):
                        continue
                    watched.add(path)
                    t = threading.Thread(target=_watch_keyboard, args=(path,), daemon=True)
                    t.start()
                except Exception:
                    pass
        except Exception as e:
            log.debug(f"PTT scanner error: {e}")
        time.sleep(5)

def start_ptt_watchers():
    """Start the PTT keyboard scanner in a background thread."""
    try:
        import evdev  # noqa — just check it's importable
    except ImportError:
        log.warning("PTT: evdev not available — push-to-talk disabled")
        return
    threading.Thread(target=_ptt_scanner, daemon=True).start()
    log.info("PTT: scanner started (hold F10 to record, release to transcribe)")


def _get_mpris_players() -> list:
    """Return list of active MPRIS player bus names."""
    try:
        out = subprocess.check_output(
            ["dbus-send", "--print-reply", "--session",
             "--dest=org.freedesktop.DBus", "/org/freedesktop/DBus",
             "org.freedesktop.DBus.ListNames"],
            stderr=subprocess.DEVNULL, timeout=1
        ).decode()
        return [w.strip().strip('"')
                for w in out.split()
                if w.strip('"').startswith("org.mpris.MediaPlayer2.")]
    except Exception:
        return []


def _mpris_send(player: str, method: str):
    # gdbus call works reliably with Brave/Chromium (dbus-send silently no-ops)
    subprocess.run(
        ["gdbus", "call", "--session",
         "--dest", player,
         "--object-path", "/org/mpris/MediaPlayer2",
         "--method", f"org.mpris.MediaPlayer2.Player.{method}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2
    )


def _media_pause():
    """Pause all active MPRIS media players (Brave, Spotify, etc.)."""
    for player in _get_mpris_players():
        _mpris_send(player, "Pause")


def _media_resume():
    """Resume all MPRIS media players paused by _media_pause()."""
    for player in _get_mpris_players():
        _mpris_send(player, "Play")


def start_recording():
    global state, rec_proc, rec_path, rec_start_time
    with state_lock:
        if state != "IDLE":
            return
        tmpdir = "/tmp/opencode" if os.path.isdir("/tmp/opencode") else "/tmp"
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="hinglish-",
                                    dir=tmpdir)
        os.close(fd)
        rec_path       = path
        rec_start_time = time.monotonic()
        rec_proc = subprocess.Popen(
            ["pw-record", "--rate=48000", "--channels=1", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        state = "RECORDING"
        log.info(f"Recording → {path}")
    _media_pause()          # pause media so mic doesn't pick up speakers
    emit_state("RECORDING")


def stop_and_transcribe():
    global state, rec_proc, rec_path, rec_start_time
    with state_lock:
        if state != "RECORDING":
            return
        rec_proc.terminate()
        rec_proc.wait(timeout=5)
        rec_proc = None
        path = rec_path
        rec_path = None
        state = "TRANSCRIBING"

    emit_state("TRANSCRIBING")
    log.info("Transcribing …")

    try:
        # ── Read audio into RAM then delete immediately ───────────────────────
        audio, sr = sf.read(path)
        try:
            os.unlink(path)
        except OSError:
            pass
        path = None

        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if sr != SAMPLE_RATE:
            audio = soxr.resample(audio.astype(np.float32), sr, SAMPLE_RATE)

        # ── Transcribe locally on GPU ─────────────────────────────────────────
        # Whisper's context window is 448 tokens total (max_target_positions).
        # prompt_ids consume some of that budget, so cap max_new_tokens accordingly.
        WHISPER_MAX_TOKENS = 448
        RESERVED_FOR_SPECIAL = 4   # language/task/timestamp tokens
        prompt_len = int(_prompt_ids.shape[0]) if _prompt_ids is not None else 0
        _max_new_tokens = WHISPER_MAX_TOKENS - prompt_len - RESERVED_FOR_SPECIAL

        CHUNK_S      = 28
        CHUNK_SAMP   = CHUNK_S * SAMPLE_RATE
        OVERLAP_S    = 1
        OVERLAP_SAMP = OVERLAP_S * SAMPLE_RATE

        # Silence gap → paragraph break detection.
        # With return_timestamps="word", model_.generate() returns token IDs that
        # include special timestamp tokens (e.g. <|0.00|>). We decode with
        # skip_special_tokens=False, extract (text, end_time) pairs, then insert
        # \n\n wherever consecutive words have a gap ≥ PARA_SILENCE_S.
        PARA_SILENCE_S = 1.5   # seconds of silence → new paragraph

        def _decode_with_paragraphs(out_ids, chunk_offset_s: float = 0.0) -> tuple:
            """Return (text_with_paragraphs, last_end_time).

            Parses timestamp tokens from Whisper output to find silence gaps.
            Falls back to plain text if no timestamps are found.
            """
            import re as _re
            tokens = proc_.batch_decode(out_ids, skip_special_tokens=False)[0]
            # Extract (<|T.TT|> word) pairs — Whisper emits end-timestamps
            ts_pattern = _re.compile(r'<\|(\d+\.\d+)\|>(.*?)(?=<\||\Z)', _re.DOTALL)
            matches = ts_pattern.findall(tokens)

            if not matches:
                # No timestamps — just strip specials and return plain text
                plain = proc_.batch_decode(out_ids, skip_special_tokens=True)[0].strip()
                return plain, None

            segments = []          # list of (end_time_abs, word_text)
            for ts_str, word in matches:
                t_abs = float(ts_str) + chunk_offset_s
                word  = word.strip()
                if word:
                    segments.append((t_abs, word))

            if not segments:
                plain = proc_.batch_decode(out_ids, skip_special_tokens=True)[0].strip()
                return plain, None

            # Build paragraph-broken text
            parts_p  = []
            cur_words = []
            prev_end  = None
            for end_t, word in segments:
                if prev_end is not None and (end_t - prev_end) >= PARA_SILENCE_S:
                    if cur_words:
                        parts_p.append(" ".join(cur_words))
                    cur_words = []
                cur_words.append(word)
                prev_end = end_t
            if cur_words:
                parts_p.append(" ".join(cur_words))

            last_t = segments[-1][0]
            return "\n\n".join(p for p in parts_p if p), last_t

        t0 = time.perf_counter()
        if len(audio) <= CHUNK_SAMP + OVERLAP_SAMP:
            # Short clip — single inference with timestamps
            feats = proc_(audio, sampling_rate=SAMPLE_RATE,
                          return_tensors="pt").input_features.to("cuda", torch.float16)
            with torch.no_grad():
                out = model_.generate(
                    feats, language=LANG, task=TASK,
                    max_new_tokens=_max_new_tokens,
                    suppress_tokens=_suppress,
                    begin_suppress_tokens=_begin_suppress,
                    prompt_ids=_prompt_ids,
                    return_timestamps=True,
                )
            raw, _ = _decode_with_paragraphs(out)
        else:
            # Long clip — chunk, detect paragraph breaks across chunks
            parts = []
            pos   = 0
            chunk_idx = 0
            while pos < len(audio):
                chunk        = audio[pos : pos + CHUNK_SAMP]
                chunk_offset = pos / SAMPLE_RATE   # absolute seconds offset
                feats = proc_(chunk, sampling_rate=SAMPLE_RATE,
                              return_tensors="pt").input_features.to("cuda", torch.float16)
                with torch.no_grad():
                    out = model_.generate(
                        feats, language=LANG, task=TASK,
                        max_new_tokens=_max_new_tokens,
                        suppress_tokens=_suppress,
                        begin_suppress_tokens=_begin_suppress,
                        prompt_ids=_prompt_ids,
                        return_timestamps=True,
                    )
                chunk_text, _ = _decode_with_paragraphs(out, chunk_offset)
                if chunk_text:
                    parts.append(chunk_text)
                pos += CHUNK_SAMP - OVERLAP_SAMP
                chunk_idx += 1

            # Join chunks: within-chunk paragraph breaks preserved;
            # between chunks join with space (overlap handles boundary words)
            raw = " ".join(p for p in parts if p)
            # Normalise any triple+ newlines that could appear at chunk seams
            import re as _re2
            raw = _re2.sub(r'\n{3,}', '\n\n', raw)

        t_infer = time.perf_counter()
        log.info(f"Raw ({t_infer-t0:.2f}s): {raw!r}")

        # ── Filter silence / noise artefacts ─────────────────────────────────
        # Discard if audio is too short (accidental tap) or Whisper outputs noise tokens
        min_dur = float(CFG["audio"].get("min_duration", 0.5))
        actual_dur = len(audio) / SAMPLE_RATE
        SILENCE_TOKENS = {"nan", ".", "..", "...", "uh", "um", "hmm", ""}
        raw_stripped = raw.strip().lower().strip(".")
        if actual_dur < min_dur:
            log.info(f"Nothing heard (too short: {actual_dur:.2f}s < {min_dur}s)")
            with state_lock:
                state = "IDLE"
            emit_state("IDLE")
            return
        if raw_stripped in SILENCE_TOKENS or not raw_stripped:
            log.info("Nothing heard (silence)")
            with state_lock:
                state = "IDLE"
            emit_state("IDLE")
            return

        # ── Cleanup: punctuation, tone, filler removal ────────────────────────
        t1 = time.perf_counter()
        text = run_cleanup(raw) if raw else raw
        t_clean = time.perf_counter()
        if text != raw:
            log.info(f"Cleaned ({t_clean-t1:.2f}s): {text!r}")

        if text:
            # 1. Always copy to clipboard
            subprocess.run(["wl-copy", "--", text],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            paste_method = CFG["paste"]["method"]
            if paste_method == "clipboard_only":
                log.debug("paste: clipboard only (no keystroke)")
            else:
                # Send paste keystroke(s) after a short focus-recovery delay
                delay = float(CFG["paste"].get("paste_delay", 0.15))
                time.sleep(delay)
                paste_key_name = CFG["paste"].get("paste_keys", "ctrl_shift_v")
                sequences = _PASTE_SEQUENCES.get(paste_key_name, _PASTE_SEQUENCES["ctrl_shift_v"])
                for chord in sequences:
                    args = []
                    for key in chord:
                        args.append(f"{key}:1")   # key down
                    for key in reversed(chord):
                        args.append(f"{key}:0")   # key up
                    subprocess.run(["ydotool", "key", "--key-delay=50"] + args,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    time.sleep(0.05)              # small gap between chords
            _media_resume()   # resume media that was paused on PTT press
        else:
            log.info("Nothing heard")
            _media_resume()   # resume even if nothing was transcribed

    except Exception:
        log.exception("Transcription error")
        _media_resume()   # always resume on error
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
        with state_lock:
            state = "IDLE"
        emit_state("IDLE")


def cancel_recording():
    global state, rec_proc, rec_path
    with state_lock:
        if state != "RECORDING":
            return
        rec_proc.terminate()
        rec_proc.wait(timeout=5)
        rec_proc = None
        path = rec_path
        rec_path = None
        state = "IDLE"
    try:
        os.unlink(path)
    except OSError:
        pass
    _media_resume()   # resume on cancel
    emit_state("IDLE")
    log.info("Cancelled")


# ── socket server ─────────────────────────────────────────────────────────────
def handle_client(conn):
    with conn:
        try:
            data = conn.recv(32).decode().strip().upper()
        except Exception:
            return
        if not data:
            return
        log.info(f"CMD: {data}")
        try:
            if data == "RECORD":
                threading.Thread(target=start_recording, daemon=True).start()
                conn.sendall(b"OK\n")
            elif data == "STOP":
                threading.Thread(target=stop_and_transcribe, daemon=True).start()
                conn.sendall(b"OK\n")
            elif data == "CANCEL":
                threading.Thread(target=cancel_recording, daemon=True).start()
                conn.sendall(b"OK\n")
            elif data == "STATUS":
                with state_lock:
                    s = state
                conn.sendall((s + "\n").encode())
            else:
                conn.sendall(b"UNKNOWN\n")
        except BrokenPipeError:
            pass


def run_server():
    try:
        os.unlink(DAEMON_SOCKET)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(DAEMON_SOCKET)
    srv.listen(5)
    log.info(f"Listening on {DAEMON_SOCKET}")
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle_client, args=(conn,), daemon=True).start()


# ── main ──────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT,  lambda *_: sys.exit(0))
    start_ptt_watchers()   # F10 hold-to-record via evdev
    run_server()           # socket server (also accepts RECORD/STOP commands)
