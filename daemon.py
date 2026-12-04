#!/usr/bin/env python3
"""
Hinglish dictation daemon — v7

Speed    : ~300 ms inference (fp16 + SDPA on CUDA/MPS, Apex model)
Model    : Oriserve/Whisper-Hindi2Hinglish-Apex (1.5 GB fp16 on GPU)
Cleanup  : S1-mini GGUF → punctuation, tone, filler removal (rule-based fallback)
Privacy  : 100% local. Audio in RAM temp file, deleted before inference. No network.

Linux  — push-to-talk via evdev (/dev/input/*); paste via wl-copy + ydotool
macOS  — push-to-talk via pynput (Quartz); paste via pbcopy + osascript Cmd+V

Socket   : /tmp/hinglish-dictate.sock
Commands : RECORD | STOP | CANCEL | STATUS
"""

import os, sys, platform, warnings, logging, socket, threading, subprocess, tempfile, time, signal

IS_MACOS = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
os.environ["TRANSFORMERS_VERBOSITY"] = "error"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["KERNELS_VERBOSITY"] = "0"            # silence kernels-community noise
warnings.filterwarnings("ignore")
logging.getLogger("transformers").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.ERROR)
logging.getLogger("httpcore").setLevel(logging.ERROR)
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
logging.getLogger("kernels").setLevel(logging.ERROR)

import soxr, soundfile as sf, numpy as np, torch
from pathlib import Path
from transformers import WhisperProcessor, WhisperForConditionalGeneration

# ── config file ───────────────────────────────────────────────────────────────
_CONFIG_FILE = Path(__file__).parent / "config.toml"

def _load_config():
    """Load config.toml; return dict with defaults for any missing keys."""
    # macOS uses different defaults: pynput key names and Cmd+V paste
    _default_key   = "f10"          if IS_MACOS else "KEY_F10"
    _default_paste = "cmd_v"        if IS_MACOS else "ctrl_shift_v"
    cfg = {
        "hotkey":  {"key": _default_key},
        "paste":   {"method": "clipboard_paste", "paste_keys": _default_paste, "paste_delay": 0.15},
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

# Resolve hotkey:
#   Linux — accepts "KEY_F10" evdev name or plain integer keycode
#   macOS  — accepts pynput key name: "f10", "ctrl_r", "caps_lock", etc.
def _resolve_key(key_spec):
    """Return the platform-appropriate hotkey identifier from config."""
    if IS_MACOS:
        # Return raw string; pynput resolves it at listener creation time
        return str(key_spec)
    # Linux: resolve evdev keycode
    if isinstance(key_spec, int):
        return key_spec
    from evdev import ecodes
    code = ecodes.ecodes.get(str(key_spec).upper())
    if code is None:
        raise ValueError(f"Unknown key name: {key_spec!r}. Use a KEY_* name from evdev.")
    return code

# Resolve paste key sequences for Linux (ydotool keycodes).
# macOS always uses osascript Cmd+V — not in this table.
_PASTE_SEQUENCES = {
    "ctrl_shift_v": [[29, 42, 47]],         # Ctrl+Shift+V  — Linux terminals
    "ctrl_v":       [[29, 47]],             # Ctrl+V         — Linux browsers/editors
    "both":         [[29, 42, 47], [29, 47]], # both          — Linux (may double-paste)
    "cmd_v":        [],                     # macOS: handled via osascript, not ydotool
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

# ── GPU device selection ──────────────────────────────────────────────────────
if torch.cuda.is_available():
    _DEVICE     = "cuda"
    _DTYPE      = torch.float16
    _ATTN_IMPL  = "sdpa"
elif IS_MACOS and torch.backends.mps.is_available():
    _DEVICE     = "mps"
    _DTYPE      = torch.float16   # MPS supports fp16 on macOS 13+
    _ATTN_IMPL  = "eager"         # sdpa not fully supported on MPS yet
else:
    _DEVICE     = "cpu"
    _DTYPE      = torch.float32   # fp16 on CPU causes numerical issues
    _ATTN_IMPL  = "eager"

# ── model load ────────────────────────────────────────────────────────────────
log.info("Loading Apex model …")
t0 = time.time()
proc_  = WhisperProcessor.from_pretrained(MODEL_DIR)
model_ = WhisperForConditionalGeneration.from_pretrained(
    MODEL_DIR, torch_dtype=_DTYPE, device_map=_DEVICE,
    attn_implementation=_ATTN_IMPL,
)
model_.eval()
# Fix generation_config to avoid per-call deprecation overhead
model_.generation_config.max_length = None
_suppress        = model_.generation_config.suppress_tokens
_begin_suppress  = model_.generation_config.begin_suppress_tokens
if _DEVICE == "cuda":
    _vram = f"{torch.cuda.memory_allocated()/1024**3:.2f} GB VRAM"
elif _DEVICE == "mps":
    _vram = "Apple Silicon MPS"
else:
    _vram = "CPU"
log.info(f"Apex ready in {time.time()-t0:.1f}s  ({_vram})")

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

# ── push-to-talk: platform-aware hotkey backend ───────────────────────────────
PTT_KEY = _resolve_key(CFG["hotkey"]["key"])
log.info(f"PTT key: {CFG['hotkey']['key']}")

# ──── macOS: skhd daemon drives start/stop via socket commands ────────────────
# pynput is NOT used: it crashes on macOS 14+ (Sonoma/Sequoia/Tahoe) due to
# a TSM threading bug (TSM calls must happen on the main thread; pynput fires
# them from a background CGEventTap thread). skhd is a native C daemon that
# avoids this entirely. It calls hinglish-toggle on key-down/up.
#
# The skhd config (~/.config/skhd/skhdrc) is written by mac_install.sh:
#   rctrl : echo RECORD | socat -t1 - UNIX-CONNECT:/tmp/hinglish-dictate.sock
#   rctrl ~: echo STOP   | socat -t1 - UNIX-CONNECT:/tmp/hinglish-dictate.sock
#
# So on macOS the daemon itself needs NO hotkey code — skhd sends socket
# commands, and start_recording() / stop_and_transcribe() handle the rest.

# ──── Linux: evdev reads /dev/input directly ──────────────────────────────────
def _watch_keyboard(device_path: str):
    """
    Watch one keyboard device for PTT key down/up (Linux only).
    Does NOT grab exclusively — key still reaches compositor normally.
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
            log.debug(f"PTT: {device_path} not found, waiting for reconnect …")
            time.sleep(2)
        except OSError as e:
            log.debug(f"PTT: {device_path} disconnected ({e}), retrying in 2s …")
            time.sleep(2)
        except Exception as e:
            log.warning(f"PTT: watcher for {device_path} error: {e}, retrying in 5s …")
            time.sleep(5)

def _ptt_scanner():
    """
    Continuously scan for keyboards with the PTT key and start a watcher thread.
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
    """Start the PTT backend appropriate for this platform."""
    if IS_MACOS:
        # skhd drives PTT on macOS via socket commands — nothing to do here
        log.info("PTT: macOS mode — skhd sends RECORD/STOP via socket (see ~/.config/skhd/skhdrc)")
        return
    # Linux: evdev
    try:
        import evdev  # noqa
    except ImportError:
        log.warning("PTT: evdev not available — push-to-talk disabled (use socket commands)")
        return
    threading.Thread(target=_ptt_scanner, daemon=True).start()
    log.info(f"PTT: evdev scanner started (hold {CFG['hotkey']['key']} to record)")


def start_recording():
    global state, rec_proc, rec_path, rec_start_time
    with state_lock:
        if state != "IDLE":
            return
        tmpdir = "/tmp/opencode" if os.path.isdir("/tmp/opencode") else "/tmp"
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="hinglish-", dir=tmpdir)
        os.close(fd)
        rec_path       = path
        rec_start_time = time.monotonic()

        if IS_MACOS:
            # sox `rec` — ships with `brew install sox`
            # -q = quiet (suppress progress meter), -b 16 = 16-bit PCM
            rec_cmd = ["rec", "-q", "-r", "48000", "-b", "16", "-c", "1", path]
        else:
            # PipeWire recorder (Linux)
            rec_cmd = ["pw-record", "--rate=48000", "--channels=1", path]

        rec_proc = subprocess.Popen(
            rec_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        state = "RECORDING"
        log.info(f"Recording → {path}")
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
        # Whisper's context window is 30 s. For longer recordings chunk it.
        CHUNK_S     = 28          # seconds per chunk (leave headroom)
        CHUNK_SAMP  = CHUNK_S * SAMPLE_RATE
        OVERLAP_S   = 1           # 1-second overlap to avoid cutting mid-word
        OVERLAP_SAMP = OVERLAP_S * SAMPLE_RATE

        t0 = time.perf_counter()
        if len(audio) <= CHUNK_SAMP + OVERLAP_SAMP:
            # Short clip — single inference
            feats = proc_(audio, sampling_rate=SAMPLE_RATE,
                          return_tensors="pt").input_features.to(_DEVICE, _DTYPE)
            with torch.no_grad():
                out = model_.generate(
                    feats, language=LANG, task=TASK,
                    max_new_tokens=444,
                    suppress_tokens=_suppress,
                    begin_suppress_tokens=_begin_suppress,
                )
            raw = proc_.batch_decode(out, skip_special_tokens=True)[0].strip()
        else:
            # Long clip — chunk and concatenate
            parts = []
            pos   = 0
            while pos < len(audio):
                chunk = audio[pos : pos + CHUNK_SAMP]
                feats = proc_(chunk, sampling_rate=SAMPLE_RATE,
                              return_tensors="pt").input_features.to(_DEVICE, _DTYPE)
                with torch.no_grad():
                    out = model_.generate(
                        feats, language=LANG, task=TASK,
                        max_new_tokens=444,
                        suppress_tokens=_suppress,
                        begin_suppress_tokens=_begin_suppress,
                    )
                parts.append(proc_.batch_decode(out, skip_special_tokens=True)[0].strip())
                pos += CHUNK_SAMP - OVERLAP_SAMP
            raw = " ".join(p for p in parts if p)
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
            # ── 1. Copy to clipboard ──────────────────────────────────────────
            if IS_MACOS:
                subprocess.run(["pbcopy"], input=text.encode(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.run(["wl-copy", "--", text],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # ── 2. Auto-paste ─────────────────────────────────────────────────
            paste_method = CFG["paste"]["method"]
            if paste_method == "clipboard_only":
                log.debug("paste: clipboard only (no keystroke)")
            else:
                delay = float(CFG["paste"].get("paste_delay", 0.15))
                time.sleep(delay)
                paste_key_name = CFG["paste"].get("paste_keys", "ctrl_shift_v")

                if IS_MACOS:
                    # osascript Cmd+V — works across all macOS apps
                    # Requires Accessibility permission for the terminal/calling process
                    subprocess.run(
                        ["osascript", "-e",
                         'tell application "System Events" to keystroke "v" using command down'],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                    )
                else:
                    # Linux: ydotool key chords
                    sequences = _PASTE_SEQUENCES.get(paste_key_name,
                                                     _PASTE_SEQUENCES["ctrl_shift_v"])
                    for chord in sequences:
                        args = []
                        for key in chord:
                            args.append(f"{key}:1")   # key down
                        for key in reversed(chord):
                            args.append(f"{key}:0")   # key up
                        subprocess.run(["ydotool", "key", "--key-delay=50"] + args,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        time.sleep(0.05)              # small gap between chords
        else:
            log.info("Nothing heard")

    except Exception:
        log.exception("Transcription error")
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
    start_ptt_watchers()   # Linux: evdev scanner | macOS: logs skhd reminder
    run_server()           # socket server (also accepts RECORD/STOP commands)
