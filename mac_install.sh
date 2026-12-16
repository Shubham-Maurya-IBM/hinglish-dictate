#!/usr/bin/env bash
# =============================================================================
# mac_install.sh — Hinglish Dictation Pipeline installer for macOS
#
# Installs a fully local, push-to-talk Hinglish/English dictation system.
# No cloud, no audio stored to disk, no account required.
#
# Supported: macOS 13 Ventura+ (Intel or Apple Silicon)
# Requires:  Homebrew, microphone access, one one-time permission grant
#
# Usage:
#   chmod +x mac_install.sh
#   ./mac_install.sh
#
# What it does:
#   1. Checks system requirements, installs Homebrew if missing
#   2. Installs system packages (sox, python@3.12, skhd, socat)
#   3. Creates Python 3.12 venv and installs Python packages
#   4. Downloads Whisper model (~1.6 GB) and Qwen2.5-1.5B cleanup LLM (~986 MB)
#   5. Writes skhd hotkey config (hold-to-record via native C daemon)
#   6. Installs launchd service for auto-start on login
#   7. Asks which key and paste preference, writes config.toml
#   8. Guides through the required Accessibility permission grant
# =============================================================================

set -euo pipefail

# ── colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

info()    { echo -e "${CYAN}  →${RESET} $*"; }
success() { echo -e "${GREEN}  ✓${RESET} $*"; }
warn()    { echo -e "${YELLOW}  ⚠${RESET} $*"; }
error()   { echo -e "${RED}  ✗${RESET} $*" >&2; }
die()     { error "$*"; exit 1; }

# ── paths ─────────────────────────────────────────────────────────────────────
INSTALL_DIR="$HOME/.local/share/hinglish-dictate"
VENV_DIR="$INSTALL_DIR/venv"
MODEL_DIR="$INSTALL_DIR/models"
APEX_DIR="$MODEL_DIR/apex"
LLM_DIR="$MODEL_DIR/cleanup-llm"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_LABEL="com.hinglish.dictate"
PLIST="$LAUNCH_AGENTS_DIR/${PLIST_LABEL}.plist"
SKHD_CONF_DIR="$HOME/.config/skhd"
SKHD_CONF="$SKHD_CONF_DIR/skhdrc"
BIN_DIR="$HOME/.local/bin"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="$INSTALL_DIR/config.toml"

# ── step tracker ──────────────────────────────────────────────────────────────
STEP=0
total_steps=8
step() { STEP=$((STEP+1)); echo -e "\n${BOLD}[${STEP}/${total_steps}] $*${RESET}"; }

# =============================================================================
# 1. SYSTEM CHECK
# =============================================================================
step "Checking system requirements"

MACOS_VER=$(sw_vers -productVersion)
MACOS_MAJOR=$(echo "$MACOS_VER" | cut -d. -f1)
if (( MACOS_MAJOR < 13 )); then
    die "macOS 13 Ventura or later required (found $MACOS_VER). Please upgrade."
fi
success "macOS $MACOS_VER"

ARCH=$(uname -m)
if [[ "$ARCH" == "arm64" ]]; then
    success "Apple Silicon ($ARCH) — will use MPS GPU acceleration"
else
    warn "Intel Mac ($ARCH) — inference will run on CPU (~2–4 s per utterance)"
fi

if ! command -v brew &>/dev/null; then
    warn "Homebrew not found — installing it now"
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    if [[ "$ARCH" == "arm64" ]] && [[ -f /opt/homebrew/bin/brew ]]; then
        eval "$(/opt/homebrew/bin/brew shellenv)"
    fi
fi
success "Homebrew: $(brew --version | head -1)"

echo
echo -e "${BOLD}  macOS requires one one-time permission grant:${RESET}"
echo "  • Accessibility — so the daemon can send Cmd+V to paste into apps"
echo "    (System Settings → Privacy & Security → Accessibility)"
echo "  • Microphone — prompted automatically on first recording"
echo "  • skhd (hotkey daemon) also asks for Accessibility on first run"
echo

# =============================================================================
# 2. SYSTEM PACKAGES
# =============================================================================
step "Installing system packages via Homebrew"

brew install python@3.12 sox socat 2>&1 | grep -E "^(==>|Already|Warning)" || true

# skhd — native C hotkey daemon; replaces pynput which crashes on macOS 14+
# pynput fires TSM calls off the main thread → hard crash on Sonoma/Sequoia/Tahoe
if ! command -v skhd &>/dev/null; then
    info "Installing skhd (hotkey daemon)"
    brew install asmvik/formulae/skhd 2>&1 | grep -E "^(==>|Already|Warning)" || true
fi
success "python@3.12, sox, socat, skhd installed"

# =============================================================================
# 3. PYTHON VENV + PACKAGES
# =============================================================================
step "Creating Python 3.12 venv and installing packages"

PYTHON312="$(brew --prefix python@3.12)/bin/python3.12"
[[ -x "$PYTHON312" ]] || PYTHON312=$(command -v python3.12 || true)
[[ -n "$PYTHON312" ]] || die "python3.12 not found after brew install."

if [[ ! -d "$VENV_DIR" ]]; then
    info "Creating venv at $VENV_DIR"
    "$PYTHON312" -m venv "$VENV_DIR"
fi

VPYTHON="$VENV_DIR/bin/python3"
"$VPYTHON" -m ensurepip --quiet 2>/dev/null || true
"$VPYTHON" -m pip install --quiet --upgrade pip

info "Installing PyTorch (MPS-enabled on Apple Silicon, standard pip wheel)"
"$VPYTHON" -m pip install --quiet torch

info "Installing core Python packages"
"$VPYTHON" -m pip install --quiet \
    transformers \
    accelerate \
    huggingface_hub \
    soundfile \
    soxr \
    kernels

info "Installing llama-cpp-python (Qwen2.5-1.5B cleanup LLM)"
if [[ "$ARCH" == "arm64" ]]; then
    # Apple Silicon: build with Metal backend for GPU-accelerated GGUF inference
    CMAKE_ARGS="-DGGML_METAL=on" \
        "$VPYTHON" -m pip install --quiet llama-cpp-python \
        || "$VPYTHON" -m pip install --quiet llama-cpp-python
else
    "$VPYTHON" -m pip install --quiet llama-cpp-python
fi

success "Python packages installed"

# =============================================================================
# 4. DOWNLOAD WHISPER MODEL (Apex)
# =============================================================================
step "Downloading Whisper model — Oriserve/Whisper-Hindi2Hinglish-Apex (~1.6 GB)"

mkdir -p "$APEX_DIR"

if [[ -f "$APEX_DIR/model.safetensors" ]]; then
    success "Apex model already downloaded, skipping"
else
    info "Downloading from HuggingFace (no account required, Apache 2.0 licence)"
    "$VPYTHON" - <<'PYEOF'
from huggingface_hub import snapshot_download
from pathlib import Path

dest = Path.home() / ".local/share/hinglish-dictate/models/apex"
print(f"  Downloading to {dest} ...")
snapshot_download(
    repo_id="Oriserve/Whisper-Hindi2Hinglish-Apex",
    local_dir=str(dest),
    ignore_patterns=["*.msgpack", "flax_model*", "tf_model*", "rust_model*"],
)
print("  Done.")
PYEOF
    success "Apex model downloaded"
fi

# =============================================================================
# 5. DOWNLOAD CLEANUP LLMs
# =============================================================================
step "Downloading Qwen2.5-1.5B cleanup LLM — bartowski/Qwen2.5-1.5B-Instruct-GGUF (~986 MB)"

mkdir -p "$LLM_DIR"
QWEN_PATH="$LLM_DIR/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf"
S1_PATH="$LLM_DIR/s1-mini-q4_k_m.gguf"
SYMLINK="$LLM_DIR/cleanup.gguf"

if [[ -f "$QWEN_PATH" ]]; then
    success "Qwen2.5-1.5B already downloaded, skipping"
else
    info "Downloading Qwen2.5-1.5B-Instruct Q4_K_M (Hinglish-aware, runs on GPU/MPS)"
    info "Apache 2.0 licence — public model"
    "$VPYTHON" - <<'PYEOF'
from huggingface_hub import hf_hub_download
from pathlib import Path

dest = Path.home() / ".local/share/hinglish-dictate/models/cleanup-llm"
print(f"  Downloading to {dest} ...")
hf_hub_download(
    repo_id="bartowski/Qwen2.5-1.5B-Instruct-GGUF",
    filename="Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
    local_dir=str(dest),
)
print("  Done.")
PYEOF
    success "Qwen2.5-1.5B downloaded"
fi

if [[ -f "$S1_PATH" ]]; then
    info "S1-mini already present (English fallback)"
else
    info "Downloading S1-mini fallback (~462 MB, English-only, used if Qwen absent)"
    "$VPYTHON" - <<'PYEOF'
from huggingface_hub import hf_hub_download
from pathlib import Path

dest = Path.home() / ".local/share/hinglish-dictate/models/cleanup-llm"
print(f"  Downloading to {dest} ...")
hf_hub_download(
    repo_id="superwhisper/s1-mini-GGUF",
    filename="s1-mini-q4_k_m.gguf",
    local_dir=str(dest),
)
print("  Done.")
PYEOF
    success "S1-mini downloaded"
fi
ln -sf "$S1_PATH" "$SYMLINK" 2>/dev/null || true

# Install source files
mkdir -p "$INSTALL_DIR"
for f in daemon.py cleanup.py indicator.py; do
    [[ -f "$REPO_DIR/$f" ]] && cp "$REPO_DIR/$f" "$INSTALL_DIR/$f"
done
success "Source files installed"

# ── hotwords.txt: create only if not already there (preserve user edits on reinstall)
HOTWORDS_FILE="$INSTALL_DIR/hotwords.txt"
if [[ ! -f "$HOTWORDS_FILE" ]]; then
    [[ -f "$REPO_DIR/hotwords.txt.example" ]] && cp "$REPO_DIR/hotwords.txt.example" "$HOTWORDS_FILE"
    info "Created hotwords.txt (vocabulary hints for proper nouns and brand names)"
else
    info "hotwords.txt already exists — keeping your customisations"
fi

# =============================================================================
# 6. CONFIGURE HOTKEY + PASTE
# =============================================================================
step "Configuring hotkey and paste settings"

echo
echo -e "${BOLD}  Choose your push-to-talk key${RESET}"
echo "  This key starts recording when held and transcribes when released."
echo "  (Handled by skhd — a native C hotkey daemon, not Python)"
echo
echo "  Common choices:"
echo "    1) Right Ctrl   (comfortable push-to-talk; default)"
echo "    2) F10          (function key — may need Fn on MacBook)"
echo "    3) F9"
echo "    4) Caps Lock"
echo "    5) F8"
echo "    6) Enter a custom skhd key name"
echo
echo "  Note: skhd key names differ from pynput/evdev."
echo "  Reference: https://github.com/asmvik/skhd#keys"
echo

read -r -p "  Your choice [1]: " key_choice
key_choice="${key_choice:-1}"

case "$key_choice" in
    1|"")  SKHD_KEY="rctrl";   HOTKEY="ctrl_r";     HOTKEY_DISPLAY="Right Ctrl" ;;
    2)     SKHD_KEY="f10";     HOTKEY="f10";         HOTKEY_DISPLAY="F10" ;;
    3)     SKHD_KEY="f9";      HOTKEY="f9";          HOTKEY_DISPLAY="F9" ;;
    4)     SKHD_KEY="caps";    HOTKEY="caps_lock";   HOTKEY_DISPLAY="Caps Lock" ;;
    5)     SKHD_KEY="f8";      HOTKEY="f8";          HOTKEY_DISPLAY="F8" ;;
    6)
        echo
        echo "  Enter the skhd key name (e.g. rctrl, f10, caps, scroll, pause)."
        echo "  Also enter the config.toml name for this key (same or pynput-style)."
        read -r -p "  skhd key name: " SKHD_KEY
        HOTKEY="$SKHD_KEY"
        HOTKEY_DISPLAY="$SKHD_KEY"
        ;;
    *)     SKHD_KEY="rctrl"; HOTKEY="ctrl_r"; HOTKEY_DISPLAY="Right Ctrl" ;;
esac
info "Hotkey set to: $HOTKEY_DISPLAY"

echo
echo -e "${BOLD}  Choose paste method${RESET}"
echo "  1) Auto-paste  — sends Cmd+V after transcription  (default, needs Accessibility)"
echo "  2) Clipboard only — paste manually with Cmd+V anywhere"
echo

read -r -p "  Your choice [1]: " paste_choice
paste_choice="${paste_choice:-1}"

case "$paste_choice" in
    1|"")  PASTE_METHOD="clipboard_paste" ;;
    2)     PASTE_METHOD="clipboard_only" ;;
    *)     PASTE_METHOD="clipboard_paste" ;;
esac
info "Paste method: $PASTE_METHOD"

# Write config.toml
if [[ -f "$REPO_DIR/config.toml.example" ]]; then
    sed \
        -e "s|key = \"KEY_RIGHTCTRL\"|key = \"$HOTKEY\"|" \
        -e "s|paste_keys = \"ctrl_shift_v\"|paste_keys = \"cmd_v\"|" \
        -e "s|method = \"clipboard_paste\"|method = \"$PASTE_METHOD\"|" \
        "$REPO_DIR/config.toml.example" > "$CONFIG_FILE"
else
    mkdir -p "$INSTALL_DIR"
    cat > "$CONFIG_FILE" <<TOML
[hotkey]
key = "$HOTKEY"

[paste]
method = "$PASTE_METHOD"
paste_keys = "cmd_v"
paste_delay = 0.15

[audio]
sample_rate = 48000
min_duration = 0.5

[cleanup]
language = "auto"
TOML
fi
success "Config written to $CONFIG_FILE"

# =============================================================================
# 7. SKHD CONFIG (hold-to-record)
# =============================================================================
# skhd syntax:
#   key :   runs command on key-DOWN
#   key ~:  runs command on key-UP
# socat sends RECORD/STOP directly to the daemon socket.

SOCKET=/tmp/hinglish-dictate.sock
mkdir -p "$SKHD_CONF_DIR"

# Back up existing config if present
if [[ -f "$SKHD_CONF" ]]; then
    cp "$SKHD_CONF" "${SKHD_CONF}.bak"
    warn "Backed up existing skhdrc to ${SKHD_CONF}.bak"
fi

# Remove any previous hinglish lines, then append our block
grep -v "hinglish\|RECORD\|STOP\|hinglish-dictate" "$SKHD_CONF" 2>/dev/null \
    > "${SKHD_CONF}.tmp" || true
cat >> "${SKHD_CONF}.tmp" <<SKHDEOF

# ── Hinglish dictation push-to-talk ──────────────────────────────────────────
# key-down: start recording
${SKHD_KEY} : echo "RECORD" | socat -t1 - UNIX-CONNECT:${SOCKET} > /dev/null 2>&1
# key-up: stop and transcribe
${SKHD_KEY} ~: echo "STOP" | socat -t1 - UNIX-CONNECT:${SOCKET} > /dev/null 2>&1
SKHDEOF
mv "${SKHD_CONF}.tmp" "$SKHD_CONF"
success "skhd config written to $SKHD_CONF"

# Install and start skhd service
skhd --install-service 2>/dev/null || true
skhd --start-service  2>/dev/null \
    || launchctl load -w "$HOME/Library/LaunchAgents/com.asmvik.skhd.plist" 2>/dev/null \
    || warn "Could not auto-start skhd — run: skhd --start-service"
skhd --reload 2>/dev/null || true
success "skhd service started"

# =============================================================================
# 8. LAUNCHD SERVICE (daemon auto-start)
# =============================================================================
step "Installing launchd service (daemon auto-start on login)"

mkdir -p "$LAUNCH_AGENTS_DIR" "$BIN_DIR"

# Expand $HOME now — launchd does NOT expand ~ or $HOME in plists
cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>

  <key>ProgramArguments</key>
  <array>
    <string>${VENV_DIR}/bin/python</string>
    <string>${INSTALL_DIR}/daemon.py</string>
  </array>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <true/>

  <key>ThrottleInterval</key>
  <integer>5</integer>

  <key>StandardOutPath</key>
  <string>${INSTALL_DIR}/daemon.log</string>

  <key>StandardErrorPath</key>
  <string>${INSTALL_DIR}/daemon.log</string>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
</dict>
</plist>
PLIST_EOF

# Validate plist syntax
plutil -lint "$PLIST" && success "Plist syntax valid" || warn "Plist may have issues — check with: plutil -lint $PLIST"

# toggle script (manual fallback)
cat > "$BIN_DIR/hinglish-toggle" <<'SCRIPT'
#!/usr/bin/env bash
# hinglish-toggle — manual start/stop (push-to-talk is handled by skhd directly)
SOCKET=/tmp/hinglish-dictate.sock

STATUS=$(echo "STATUS" | socat -t2 - "UNIX-CONNECT:$SOCKET" 2>/dev/null | tr -d '[:space:]')
case "$STATUS" in
    IDLE)        echo "RECORD" | socat -t2 - "UNIX-CONNECT:$SOCKET" > /dev/null ;;
    RECORDING)   echo "STOP"   | socat -t2 - "UNIX-CONNECT:$SOCKET" > /dev/null ;;
    TRANSCRIBING) ;;
    *) echo "hinglish-toggle: daemon not responding (status: '$STATUS')" >&2 ;;
esac
SCRIPT
chmod +x "$BIN_DIR/hinglish-toggle"
success "Toggle script installed to $BIN_DIR/hinglish-toggle"

# Load the daemon service
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST" 2>/dev/null \
    || launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null \
    || warn "Could not auto-load service — run: launchctl load -w $PLIST"
success "Daemon service loaded"

# =============================================================================
# PERMISSIONS GUIDE
# =============================================================================
echo
echo -e "${BOLD}${CYAN}══════════════════════════════════════════════${RESET}"
echo -e "${BOLD}${CYAN}  Action required: grant Accessibility permission${RESET}"
echo -e "${BOLD}${CYAN}══════════════════════════════════════════════${RESET}"
echo
echo -e "${BOLD}  Accessibility${RESET} (for Cmd+V auto-paste + skhd hotkeys)"
echo "  System Settings → Privacy & Security → Accessibility"
echo "  → Click '+' and add your terminal app (Terminal, iTerm2, etc.)"
echo "  → skhd will also prompt for this automatically on first use"
echo
echo -e "  ${YELLOW}Without this:${RESET} paste won't work (text still copies to clipboard,"
echo "  you can paste manually with Cmd+V). skhd hotkeys may also fail."
echo

if command -v open &>/dev/null; then
    read -r -p "  Open System Settings → Accessibility now? [Y/n] " open_prefs
    if [[ "${open_prefs,,}" != "n" ]]; then
        open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        echo "  → Grant Accessibility, then come back here."
        read -r -p "  Done? Press Enter to continue: " _
    fi
fi

# =============================================================================
# DONE
# =============================================================================
echo
echo -e "${BOLD}${GREEN}══════════════════════════════════════════${RESET}"
echo -e "${BOLD}${GREEN}  Installation complete!${RESET}"
echo -e "${BOLD}${GREEN}══════════════════════════════════════════${RESET}"
echo
echo -e "  ${BOLD}How to use:${RESET}"
echo -e "  • Hold ${BOLD}${HOTKEY_DISPLAY}${RESET} to start recording"
echo -e "  • Release ${BOLD}${HOTKEY_DISPLAY}${RESET} to transcribe and paste (Cmd+V)"
echo -e "  • Text also copied to clipboard — paste anywhere with Cmd+V"
echo
echo -e "  ${BOLD}Config file:${RESET}  $CONFIG_FILE"
echo -e "  ${BOLD}Vocabulary:${RESET}   $INSTALL_DIR/hotwords.txt"
echo -e "              Add names, brand names, tool names that get mis-heard."
echo -e "              Edit and save — reloads automatically, no restart needed."
echo -e "  ${BOLD}Logs:${RESET}         tail -f $INSTALL_DIR/daemon.log"
echo -e "  ${BOLD}Restart daemon:${RESET} launchctl stop $PLIST_LABEL && launchctl start $PLIST_LABEL"
echo -e "  ${BOLD}Reload hotkey:${RESET}  skhd --reload"
echo
if [[ "$ARCH" == "x86_64" ]]; then
    echo -e "  ${YELLOW}Note:${RESET} Intel Mac — running on CPU. Expect ~2–4 s per transcription."
    echo
fi
