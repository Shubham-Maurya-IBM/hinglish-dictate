# Hinglish Dictation Pipeline

A fully local, push-to-talk Hinglish dictation system for Linux.
Hold a key → speak → release → transcribed Hinglish appears in whatever window is focused.

**100% local — no cloud, no audio stored to disk, no account required.**

---

## What it does

| Feature | Detail |
|---|---|
| **Input** | Hindi speech (any accent) |
| **Output** | Hinglish in Roman script — e.g. *"Aaj meeting kaafi productive rahi"* |
| **Push-to-talk** | Hold configured key → record; release → transcribe & paste |
| **Paste** | Clipboard + configurable keystroke (Ctrl+Shift+V or Ctrl+V) |
| **Privacy** | Audio lives in RAM only; deleted before inference; no network calls |
| **Cleanup** | Automatic: rule-based for Hinglish, S1-mini LLM for English |

---

## Platform support

| Feature | Linux (Wayland) | macOS 13+ |
|---|---|---|
| Push-to-talk hotkey | evdev (`/dev/input/*`) | skhd (native C daemon) |
| Audio capture | `pw-record` (PipeWire) | `rec` (SoX via Homebrew) |
| Clipboard | `wl-copy` | `pbcopy` (built-in) |
| Auto-paste | `ydotool` Ctrl+Shift+V or Ctrl+V | `osascript` Cmd+V |
| Background service | systemd user service | launchd `~/Library/LaunchAgents/` |
| GPU acceleration | CUDA (NVIDIA) | MPS (Apple Silicon) |
| Visual indicator | GNOME Shell extension | — *(Menu Bar app: future)* |

> **Why not `pynput` on macOS?** `pynput` crashes on macOS 14+ (Sonoma/Sequoia/Tahoe) because it fires Apple TSM calls off the main thread — a known unfixed bug. `skhd` is a native C daemon that avoids this entirely and only requires Accessibility permission (not Input Monitoring).

---

## Quick install

```bash
git clone https://github.com/YOUR_USERNAME/hinglish-dictate
cd hinglish-dictate
chmod +x install.sh
./install.sh
```

`install.sh` auto-detects your OS and runs the right installer:
- **Linux** → installs via `dnf`/`apt`, PipeWire, evdev, ydotool
- **macOS** → installs via Homebrew, sox, skhd, osascript

The installer will:
1. Install system packages
2. Create a Python 3.12 venv and install all Python packages
3. Download the Whisper model (~1.6 GB) and S1-mini cleanup LLM (~462 MB) from HuggingFace
4. **Ask you which key to use** for push-to-talk (default: Right Ctrl on macOS, F10 on Linux)
5. **Ask your paste preference** (auto-paste vs clipboard only)
6. Install and start the background service

> **macOS only — first run:** Log out and back in after granting Accessibility permission for full functionality.

---

## Models used

| Model | Size | Licence | Purpose |
|---|---|---|---|
| [`Oriserve/Whisper-Hindi2Hinglish-Apex`](https://huggingface.co/Oriserve/Whisper-Hindi2Hinglish-Apex) | 1.6 GB | Apache 2.0 | Hindi speech → Hinglish text (Whisper large-v3-turbo fine-tune) |
| [`superwhisper/s1-mini-GGUF`](https://huggingface.co/superwhisper/s1-mini-GGUF) | 462 MB | Apache 2.0 | Transcript cleanup — punctuation, filler removal, tone normalisation |

Both models are downloaded automatically by `install.sh`. No HuggingFace account needed.

---

## Configuration

After install, edit `~/.local/share/hinglish-dictate/config.toml`:

```toml
[hotkey]
key = "KEY_F10"           # KEY_F9, KEY_RIGHTCTRL, KEY_CAPSLOCK, etc.

[paste]
method = "clipboard_paste"    # or "clipboard_only"
paste_keys = "ctrl_shift_v"   # "ctrl_v" for browsers/editors
paste_delay = 0.15            # seconds to wait before paste keystroke

[audio]
min_duration = 0.5            # discard accidental short keypresses

[cleanup]
language = "auto"             # "auto" | "hinglish" | "english" | "off"
```

Apply changes:

```bash
systemctl --user restart hinglish-dictate
```

### Finding your key name

```bash
# List all KEY_* names
python3 -c "from evdev import ecodes; print([k for k in dir(ecodes) if k.startswith('KEY_')])"

# Watch a live keypress (press the key you want, note the name)
sudo evtest /dev/input/event3
```

---

## Usage

| Action | Result |
|---|---|
| **Hold** configured key | Recording starts immediately |
| **Speak** | Audio captured to RAM (never written to disk) |
| **Release** key | Transcription runs (~300 ms), text pastes into active window |
| Text also in clipboard | Paste manually with Ctrl+V anywhere else |

---

## Troubleshooting

### Push-to-talk doesn't respond

```bash
# Check daemon is running
systemctl --user status hinglish-dictate

# Check logs
journalctl --user -u hinglish-dictate.service -f

# Verify user is in input group
groups | grep input

# If not in group:
sudo usermod -aG input $USER
# Then log out and back in
```

### Text doesn't paste

```bash
# Check ydotoold is running
systemctl --user status ydotoold

# Test paste manually
wl-copy "test text"
ydotool key 29:1 42:1 47:1 47:0 42:0 29:0
```

### Wrong paste shortcut (terminals need Ctrl+Shift+V, apps need Ctrl+V)

Edit `~/.local/share/hinglish-dictate/config.toml`:
```toml
[paste]
paste_keys = "ctrl_v"    # for browsers, editors, GTK apps
```

### GNOME pill indicator not showing

Log out and back in once. GNOME Shell extensions require a session restart to activate.

---

## Architecture

```
F10 held down
     │
     ▼
evdev (read /dev/input/*) ──→ start_recording()
                                   │
                              pw-record (PipeWire)
                                   │ audio to RAM temp file
F10 released                       │
     │                             │
     ▼                             ▼
stop_and_transcribe() ◄────── wav bytes in memory
     │                        (temp file deleted)
     ▼
Whisper Apex (GPU, fp16, SDPA)
~300 ms inference
     │
     ▼
cleanup.py
  ├── Hinglish? → rule-based (0 ms)
  └── English?  → S1-mini LLM (CPU, ~350 ms)
     │
     ▼
wl-copy → clipboard
ydotool key → Ctrl+Shift+V paste
```

---

## Files

| File | Purpose |
|---|---|
| `install.sh` | One-command installer |
| `daemon.py` | Main daemon — model loading, PTT, transcription, paste |
| `cleanup.py` | Post-transcription cleanup (Hinglish rules + S1-mini English path) |
| `config.toml.example` | Documented config template (copied to `~/.local/share/hinglish-dictate/config.toml`) |
| `indicator.py` | GTK4 floating pill UI (alternative to GNOME extension) |
| `systemd/hinglish-dictate.service` | Systemd user service for daemon |
| `systemd/ydotoold.service` | Systemd user service for ydotool daemon |
| `gnome-extension/` | GNOME Shell extension — floating pill above all windows |

---

## Security

- **No secrets in code** — all configuration is in `config.toml`, which is excluded from git
- **No network calls at runtime** — models are downloaded once during install; daemon runs fully offline
- **No audio storage** — recordings live only in `/tmp/opencode` (RAM-backed) and are deleted before inference
- Commits are scanned by `detect-secrets` via pre-commit hook — see `.secrets.baseline`

---

## Licence

Apache 2.0 — same as the models used.
