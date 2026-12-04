# Hinglish Dictation Pipeline

A fully local, push-to-talk Hinglish dictation system for Linux and macOS.
Hold a key → speak → release → transcribed Hinglish appears in whatever window is focused.

**100% local — no cloud, no audio stored to disk, no account required.**

---

## What it does

| Feature | Detail |
|---|---|
| **Input** | Hindi speech (any accent) |
| **Output** | Hinglish in Roman script — e.g. *"Aaj meeting kaafi productive rahi"* |
| **Push-to-talk** | Hold configured key → record; release → transcribe & paste |
| **Media pause** | Active music/video pauses on key press, resumes after paste |
| **Paste** | Clipboard + configurable keystroke (Ctrl+V or Ctrl+Shift+V) |
| **Privacy** | Audio lives in RAM only; deleted before inference; no network calls |
| **Cleanup** | Hinglish → rule-based (0 ms); English → Qwen2.5-1.5B on GPU (~50 ms) |
| **Self-correction** | "no no I mean…" → keeps only the final corrected version |
| **Paragraphs** | Silence gaps ≥ 1.5s → automatic paragraph breaks |
| **Vocabulary hints** | Edit `hotwords.txt` to fix mis-heard proper nouns; reloads in 5s |

---

## Platform support

| Feature | Linux (Wayland) | macOS 13+ |
|---|---|---|
| Push-to-talk hotkey | evdev (`/dev/input/*`) | skhd (native C daemon) |
| Audio capture | `pw-record` (PipeWire) | `rec` (SoX via Homebrew) |
| Clipboard | `wl-copy` | `pbcopy` (built-in) |
| Auto-paste | `ydotool` Ctrl+V | `osascript` Cmd+V |
| Media pause/resume | MPRIS via `gdbus` (Brave, Spotify, VLC…) | — *(future)* |
| Background service | systemd user service | launchd `~/Library/LaunchAgents/` |
| GPU acceleration | CUDA (NVIDIA) | MPS (Apple Silicon) |
| Visual indicator | GNOME Shell extension | — *(future)* |

> **Why not `pynput` on macOS?** `pynput` crashes on macOS 14+ (Sonoma/Sequoia/Tahoe) because it fires Apple TSM calls off the main thread — a known unfixed bug. `skhd` is a native C daemon that avoids this entirely and only requires Accessibility permission (not Input Monitoring).

---

## Quick install

```bash
git clone https://github.com/Shubham-Maurya-IBM/hinglish-dictate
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
3. Download the Whisper model from HuggingFace (and *optionally* the English cleanup LLM — see below)
4. **Ask you which key to use** for push-to-talk (F10 default — leaves F9 free for Superwhisper)
5. **Ask your paste preference** (Ctrl+V for most apps; Ctrl+Shift+V for terminals)
6. Create `hotwords.txt` with example vocabulary hints
7. Install and start the background service

> **macOS only — first run:** Log out and back in after granting Accessibility permission for full functionality.

---

## Models used

| Model | Size | Licence | Purpose |
|---|---|---|---|
| [`Oriserve/Whisper-Hindi2Hinglish-Apex`](https://huggingface.co/Oriserve/Whisper-Hindi2Hinglish-Apex) | 777 MB (ct2-int8) | Apache 2.0 | Hindi speech → Hinglish text (Whisper large-v3-turbo fine-tune) |
| [`bartowski/Qwen2.5-1.5B-Instruct-GGUF`](https://huggingface.co/bartowski/Qwen2.5-1.5B-Instruct-GGUF) | 941 MB | Apache 2.0 | **Optional** English cleanup — grammar, self-correction, paragraphs (~1.6 GB RAM). Not needed if another app handles English |

The Whisper model is always installed. The Qwen cleanup LLM is **optional**: the
installer asks whether you want English post-processing. Say **no** if you dictate
English with another app (e.g. Superwhisper) — the tool then stays Hindi/Hinglish
only, uses ~2.1 GB less RAM, and never loads a second model.

Measured footprint:

| Setup | VRAM | RAM |
|---|---|---|
| Hindi-only (default) | ~1.15 GB | ~0.37 GB |
| Hindi + English LLM | ~1.15 GB | ~2.5 GB |

Hindi cleanup is always rule-based (0 ms, no model). The LLM is only ever used
for pure-English text.

---

## Configuration

After install, edit `~/.local/share/hinglish-dictate/config.toml`:

```toml
[hotkey]
key = "KEY_F10"           # KEY_F9, KEY_RIGHTCTRL, KEY_CAPSLOCK, etc.

[paste]
method = "clipboard_paste"    # or "clipboard_only"
paste_keys = "ctrl_v"         # "ctrl_shift_v" for terminals (Kitty, GNOME Terminal)
paste_delay = 0.15            # seconds to wait before paste keystroke

[cleanup]
language = "auto"             # auto | english | hinglish | off
english_llm = false           # true = load Qwen2.5-1.5B for English (+1.6 GB RAM)

[audio]
min_duration = 0.5            # discard accidental short keypresses

[cleanup]
language = "auto"             # "auto" | "hinglish" | "english" | "off"
```

Apply changes:

```bash
systemctl --user restart hinglish-dictate
```

### Vocabulary hints (hotwords.txt)

Edit `~/.local/share/hinglish-dictate/hotwords.txt` to fix proper nouns that Whisper mishears. The file reloads automatically — no restart needed:

```
# People's names
Nawazish
Shubham

# Tools / products / brands
Bob
IBM
OpenCode
```

### Finding your key name

```bash
# Watch a live keypress (press the key you want, note the name)
sudo evtest /dev/input/event3
```

---

## Usage

| Action | Result |
|---|---|
| **Hold** configured key | Media pauses; recording starts immediately |
| **Speak** | Audio captured to RAM (never written to disk) |
| **Release** key | Transcription runs; text pastes into active window; media resumes |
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

# Verify YDOTOOL_SOCKET is set
echo $YDOTOOL_SOCKET   # should be /run/user/1000/.ydotool_socket

# Test paste manually
wl-copy "test text"
ydotool key 29:1 47:1 47:0 29:0   # Ctrl+V
```

### Wrong paste shortcut

- **Slack, browsers, editors, GTK apps** → `paste_keys = "ctrl_v"`
- **Terminals (Kitty, GNOME Terminal, Alacritty)** → `paste_keys = "ctrl_shift_v"`

Edit `~/.local/share/hinglish-dictate/config.toml` and restart the service.

### Media doesn't pause/resume

Requires a MPRIS-compatible player (Brave, Chrome, Spotify, VLC, Rhythmbox, etc.).
Uses `gdbus` — no extra install needed. Check if your player appears:

```bash
dbus-send --print-reply --session \
  --dest=org.freedesktop.DBus /org/freedesktop/DBus \
  org.freedesktop.DBus.ListNames 2>/dev/null \
  | grep mpris
```

### GNOME pill indicator not showing

Log out and back in once. GNOME Shell extensions require a session restart to activate.

---

## Architecture

```
F10 held down
     │
     ▼
evdev (read /dev/input/*)  ──→  media pause (gdbus MPRIS)
                           ──→  start_recording()
                                     │
                                pw-record (PipeWire)
                                     │ audio to RAM temp file
F10 released                          │
     │                               │
     ▼                               ▼
stop_and_transcribe() ◄────── wav bytes in memory
     │                        (temp file deleted)
     ▼
Whisper Apex (GPU, fp16, SDPA) + word timestamps
~500 ms inference
     │
     ├── silence gaps ≥ 1.5s → paragraph breaks
     ▼
cleanup.py
  ├── Hinglish? → rule-based (0 ms)
  └── English?  → Qwen2.5-1.5B (GPU, ~50 ms)
                    ├── self-correction removal
                    ├── grammar fixes
                    └── paragraph formatting
     │
     ▼
wl-copy → clipboard
ydotool key → Ctrl+V paste
     │
     ▼
media resume (gdbus MPRIS)
```

---

## Files

| File | Purpose |
|---|---|
| `install.sh` | One-command installer (Linux) |
| `mac_install.sh` | One-command installer (macOS) |
| `daemon.py` | Main daemon — model loading, PTT, transcription, media pause, paste |
| `cleanup.py` | Post-transcription cleanup (Hinglish rules + Qwen2.5-1.5B English path) |
| `config.toml.example` | Documented config template |
| `hotwords.txt.example` | Vocabulary hints template |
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
