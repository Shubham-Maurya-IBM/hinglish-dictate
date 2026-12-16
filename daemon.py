#!/usr/bin/env python3
"""
Hinglish dictation daemon — v8

Speed    : ~300 ms inference (faster-whisper int8_float16, Apex model on GPU)
RAM      : ~350 MB (CUDA driver + Python only; no CPU weight copy)
VRAM     : ~800 MB (int8_float16 quantization)
Model    : Oriserve/Whisper-Hindi2Hinglish-Apex (CTranslate2 int8_float16)
Cleanup  : Qwen2.5-1.5B-Instruct (GPU, Hinglish-aware) → Cleanup LLM fallback → rule-based
Paragraphs: silence gaps ≥ 1.5s in Whisper word timestamps → automatic \\n\\n breaks
Privacy  : 100% local. Audio in RAM-backed /tmp/opencode, deleted before inference.
Paste    : wl-copy to clipboard + Ctrl+Shift+V to paste in active window.

Push-to-talk: hold the configured hotkey (default Right Ctrl) → recording starts;
release it → transcribe.
  Reads /dev/input directly via evdev — works on Wayland, no GNOME shortcut needed.
  GNOME shortcut still exists as backup (sends RECORD/STOP via socket).

Socket   : /tmp/hinglish-dictate.sock
Commands : RECORD | STOP | CANCEL | STATUS
"""

import os, sys, warnings, logging, socket, threading, subprocess, tempfile, time, signal, gc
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

import soxr, soundfile as sf, numpy as np
from pathlib import Path
from faster_whisper import WhisperModel

# ── config file ───────────────────────────────────────────────────────────────
_CONFIG_FILE = Path(__file__).parent / "config.toml"

def _load_config():
    """Load config.toml; return dict with defaults for any missing keys."""
    cfg = {
        "hotkey":  {"key": "KEY_RIGHTCTRL"},
        "paste":   {"method": "clipboard_paste", "paste_keys": "ctrl_shift_v", "paste_delay": 0.15},
        "audio":   {"sample_rate": 48000, "min_duration": 0.5},
        "stt":     {"language": "hi", "paragraphs": True},
        "model":   {"idle_unload_seconds": 0},
        "cleanup": {"language": "auto", "english_llm": False},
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

# ── command-line overrides ────────────────────────────────────────────────────
# Parsed before anything starts (including the cleanup warm-up thread) so that
# `daemon.py --english`, `--hindi`, etc. take effect for the whole process.
# Resolution order for every option: CLI flag > env var > config.toml > default.
_CLI = {}

def _parse_cli():
    import argparse
    p = argparse.ArgumentParser(
        prog="daemon.py",
        description="Hinglish dictation daemon (hold the PTT key to record).",
        epilog=(
            "Everything below can also be set in config.toml, and the cleanup "
            "options also accept env vars HINGLISH_ENGLISH_LLM / HINGLISH_LANGUAGE."
        ),
    )
    g = p.add_mutually_exclusive_group()
    g.add_argument("--english", dest="english_llm", action="store_true",
                   help="load the English cleanup LLM (Qwen2.5-1.5B, ~1.6 GB RAM)")
    g.add_argument("--hindi", dest="english_llm", action="store_false",
                   help="Hindi-focused: never load the English LLM (default)")
    p.set_defaults(english_llm=None)
    p.add_argument("--cleanup-language", dest="language", metavar="MODE",
                   choices=["auto", "english", "hinglish", "off"],
                   help="cleanup routing: auto (detect), english, hinglish, off")
    p.add_argument("--stt-language", metavar="CODE",
                   help="speech-recognition language code (default: hi)")
    p.add_argument("--idle-unload", metavar="SECONDS", type=float,
                   help="free the Apex model from VRAM after N idle seconds (0 = keep loaded)")
    p.add_argument("--raw", action="store_true",
                   help="disable all post-processing: no rules, no spoken-symbol "
                        "conversion, no paragraph breaks (raw Whisper output)")
    return p.parse_args()

def _apply_cli(args):
    if args.english_llm is not None:
        _CLI["english_llm"] = args.english_llm
        CFG["cleanup"]["english_llm"] = args.english_llm
    if args.language:
        _CLI["language"] = args.language
        CFG["cleanup"]["language"] = args.language
    if args.stt_language:
        CFG["stt"]["language"] = args.stt_language
    if args.idle_unload is not None:
        CFG["model"]["idle_unload_seconds"] = max(0.0, float(args.idle_unload))
    if args.raw:
        CFG["cleanup"]["language"] = "off"
        CFG["stt"]["paragraphs"] = False
        # Picked up by cleanup.py when it is imported later.
        os.environ["HINGLISH_SYMBOLS"] = "0"
        os.environ["HINGLISH_RULES"] = "0"

if __name__ == "__main__":
    _apply_cli(_parse_cli())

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
# STT language: "hi" keeps the Apex model on Hindi/Hinglish (default).
# Set [stt] language or --stt-language to use it for another language.
STT_LANG      = str(CFG.get("stt", {}).get("language", "hi"))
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

# ── model load / idle unload ──────────────────────────────────────────────────
CT2_MODEL_DIR = Path(__file__).parent / "models" / "apex-ct2"
if not CT2_MODEL_DIR.exists():
    raise FileNotFoundError(
        f"Model not found at {CT2_MODEL_DIR}. Run install.sh to download."
    )

_model              = None
_model_lock         = threading.RLock()
_model_last_used    = time.monotonic()
_model_load_seconds = 0.0


def _load_model():
    """Return the resident Apex model, loading it if it was unloaded."""
    global _model, _model_last_used, _model_load_seconds
    with _model_lock:
        if _model is not None:
            return _model
        log.info("Loading Apex model …")
        t0 = time.time()
        _model = WhisperModel(
            str(CT2_MODEL_DIR),
            device="cuda",
            compute_type="int8_float16",
            cpu_threads=4,
            num_workers=1,
        )
        _model_load_seconds = time.time() - t0
        _model_last_used = time.monotonic()
        log.info(f"Apex ready in {_model_load_seconds:.1f}s")
        return _model


def _unload_model(reason: str = "idle"):
    """Drop the model reference so CTranslate2 releases its VRAM."""
    global _model
    with _model_lock:
        if _model is None:
            return False
        _model = None
        gc.collect()
        log.info(f"Apex unloaded ({reason}) — VRAM released")
        return True


def _touch_model():
    """Record that the model was just used, so the reaper can compute idleness."""
    global _model_last_used
    _model_last_used = time.monotonic()


def _idle_unload_seconds() -> float:
    try:
        return max(0.0, float(CFG.get("model", {}).get("idle_unload_seconds", 0) or 0))
    except (TypeError, ValueError):
        return 60.0


def _model_reaper():
    """
    Free the Apex model from VRAM after a period of inactivity, mirroring
    Superwhisper's autoUnloadModels. The next PTT press reloads it in the
    background while the user is still speaking, so the wait is usually hidden.
    """
    idle_s = _idle_unload_seconds()
    if idle_s <= 0:
        log.info("Model idle-unload disabled — Apex stays in VRAM")
        return
    log.info(f"Model idle-unload: freeing Apex after {idle_s:.0f}s of inactivity")
    tick = max(1.0, min(15.0, idle_s / 2))
    while True:
        time.sleep(tick)
        try:
            with state_lock:
                is_idle = (state == "IDLE")
            if not is_idle:
                continue
            with _model_lock:
                if _model is not None and (time.monotonic() - _model_last_used) >= idle_s:
                    _unload_model("idle")
        except Exception as e:
            log.debug(f"Model reaper error: {e}")


# Load once at startup so the first dictation is instant; the reaper frees it
# afterwards, and _load_model() brings it back on the next PTT press.
_load_model()
threading.Thread(target=_model_reaper, daemon=True).start()

# ── hotwords (vocabulary hints) ───────────────────────────────────────────────
_HOTWORDS_FILE = Path(__file__).parent / "hotwords.txt"
_initial_prompt = None   # hotwords as plain string, or None

def _load_hotwords():
    """
    Read hotwords.txt and build an initial_prompt string for faster-whisper.
    Called once at startup and whenever the file changes (auto-reload).
    """
    global _initial_prompt
    if not _HOTWORDS_FILE.exists():
        _initial_prompt = None
        return
    words = []
    with open(_HOTWORDS_FILE) as f:
        for line in f:
            line = line.split("#")[0].strip()
            if line:
                words.append(line)
    if not words:
        _initial_prompt = None
        return
    _initial_prompt = ", ".join(words)
    log.info(f"Hotwords loaded: {len(words)} entries → prompt bias active")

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
    # Forward CLI overrides (None means "use config.toml")
    try:
        _cleanup_mod.configure(english_llm=_CLI.get("english_llm"),
                               language=_CLI.get("language"))
    except Exception as e:
        log.debug(f"Could not apply cleanup overrides: {e}")
    return _cleanup_mod

def run_cleanup(text: str) -> str:
    try:
        return _get_cleanup().clean(text)
    except Exception as e:
        log.warning(f"Cleanup error: {e}")
        return text

def _warmup_cleanup():
    """Pre-load the English cleanup LLM if config enables it."""
    try:
        mod = _get_cleanup()
        llm, mode = mod._load_llm()
        if llm is None:
            log.info("English cleanup LLM: disabled — English uses rules (Hindi unchanged)")
        else:
            log.info("Cleanup LLM pre-warmed")
    except Exception as e:
        log.warning(f"Cleanup LLM warmup failed: {e}")

# Start LLM warmup immediately after Whisper model loads (background thread)
threading.Thread(target=_warmup_cleanup, daemon=True).start()

# ── push-to-talk: configured key via evdev ──────────────────────────────────
try:
    PTT_KEY = _resolve_key(CFG["hotkey"]["key"])
    log.info(f"PTT key: {CFG['hotkey']['key']} (keycode {PTT_KEY})")
except Exception as e:
    PTT_KEY = 97   # fallback to Right Ctrl
    log.warning(f"Could not resolve hotkey ({e}), falling back to KEY_RIGHTCTRL")

def _watch_device(dev, device_path: str):
    """
    Watch an already-open input device for the configured PTT key down/up.
    Does NOT grab exclusively — the key still reaches the compositor normally.
    Returns when the device disappears; the scanner re-arms the new path.
    """
    from evdev import ecodes
    try:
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
    except (OSError, IOError) as e:
        log.debug(f"PTT: {device_path} disconnected ({e})")
    except Exception as e:
        log.warning(f"PTT: watcher for {device_path} error: {e}")
    finally:
        try:
            dev.close()
        except Exception:
            pass


def _ptt_scanner():
    """
    Continuously scan for keyboards with the PTT key and start one watcher per device.
    Re-scans every 5 s so newly connected keyboards (Bluetooth, re-pairing) are picked
    up and dead watchers are re-armed.
    """
    import evdev
    from evdev import ecodes
    watched = {}   # path -> thread

    while True:
        try:
            paths = set(evdev.list_devices())

            # Drop watchers whose device vanished or whose thread already exited
            for p in list(watched):
                if p not in paths or not watched[p].is_alive():
                    watched.pop(p, None)

            for path in paths:
                if path in watched:
                    continue
                dev = None
                try:
                    dev = evdev.InputDevice(path)
                    caps = dev.capabilities()
                    if ecodes.EV_KEY not in caps or PTT_KEY not in caps[ecodes.EV_KEY]:
                        dev.close()
                        continue
                    if any(x in dev.name.lower() for x in ("ydotoold", "virtual")):
                        dev.close()
                        continue
                    t = threading.Thread(target=_watch_device, args=(dev, path), daemon=True)
                    watched[path] = t
                    t.start()
                    dev = None   # ownership passed to the watcher thread
                except Exception as e:
                    log.debug(f"PTT: cannot watch {path}: {e}")
                finally:
                    if dev is not None:
                        try:
                            dev.close()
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
    _kname = CFG["hotkey"]["key"].replace("KEY_", "")
    log.info(f"PTT: scanner started (hold {_kname} to record, release to transcribe)")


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
    # If the model was freed while idle, reload it now — the user is still
    # speaking, so the load overlaps the recording and is usually invisible.
    threading.Thread(target=_load_model, daemon=True).start()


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
        PARA_SILENCE_S = 1.5   # seconds of silence → new paragraph
        actual_dur = len(audio) / SAMPLE_RATE

        t0 = time.perf_counter()
        # Use word timestamps only for long clips (>10s) where paragraph breaks matter.
        # beam_size=5 is required — beam_size=1 (greedy) causes infinite loops with this model.
        paragraphs_on = (bool(CFG.get("stt", {}).get("paragraphs", True))
                         and str(CFG.get("cleanup", {}).get("language", "auto")).lower() != "off")
        use_word_ts = actual_dur > 10.0 and paragraphs_on

        fw_segments, _ = _load_model().transcribe(
            audio,
            language=STT_LANG,
            task="transcribe",
            word_timestamps=use_word_ts,
            initial_prompt=_initial_prompt,
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
        )

        if use_word_ts:
            words = []  # list of (end_time, word_text)
            for seg in fw_segments:
                if seg.words:
                    for w in seg.words:
                        words.append((w.end, w.word.strip()))
                elif seg.text.strip():
                    words.append((seg.end, seg.text.strip()))

            if words:
                parts_p = []
                cur_words = []
                prev_end = None
                for end_t, word in words:
                    if word:
                        if prev_end is not None and (end_t - prev_end) >= PARA_SILENCE_S:
                            if cur_words:
                                parts_p.append(" ".join(cur_words))
                            cur_words = []
                        cur_words.append(word)
                        prev_end = end_t
                if cur_words:
                    parts_p.append(" ".join(cur_words))
                raw = "\n\n".join(p for p in parts_p if p)
            else:
                raw = ""
        else:
            # Fast greedy path — just join segment text
            raw = " ".join(s.text.strip() for s in fw_segments if s.text.strip())

        t_infer = time.perf_counter()
        log.info(f"Raw ({t_infer-t0:.2f}s): {raw!r}")

        # ── Filter silence / noise artefacts ─────────────────────────────────
        # Discard if audio is too short (accidental tap) or Whisper outputs noise tokens
        min_dur = float(CFG["audio"].get("min_duration", 0.5))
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
        _touch_model()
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
    log.info(f"STT language: {STT_LANG} | cleanup: "
             f"{CFG['cleanup'].get('language', 'auto')} | "
             f"English LLM: {'on' if CFG['cleanup'].get('english_llm') else 'off'}")
    start_ptt_watchers()   # hold-to-record via evdev
    run_server()           # socket server (also accepts RECORD/STOP commands)
