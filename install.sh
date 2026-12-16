#!/usr/bin/env bash
# =============================================================================
# install.sh — Hinglish Dictation Pipeline installer
#
# Installs a fully local, push-to-talk Hinglish/English dictation system.
# No cloud, no audio storage, no Superwhisper dependency.
#
# Supported: Fedora 42+, Ubuntu 22.04+, Debian 12+
# Requires:  NVIDIA GPU with 4+ GB VRAM, Wayland session, PipeWire audio
#
# Usage:
#   chmod +x install.sh
#   ./install.sh
#
# What it does:
#   1. Checks system requirements
#   2. Installs system packages (pw-record, wl-clipboard, ydotool, socat, etc.)
#   3. Creates Python 3.12 venv and installs Python packages
#   4. Downloads Whisper model (Oriserve/Whisper-Hindi2Hinglish-Apex, converted to ct2-int8)
#   5. Optionally downloads the English cleanup LLM (Qwen2.5-1.5B)
#   6. Installs systemd user services
#   7. Installs GNOME Shell extension (optional)
#   8. Asks which key to bind for push-to-talk and writes config.toml
#   9. Starts services
# =============================================================================

set -euo pipefail

# ── detect OS and hand off to platform installer ──────────────────────────────
OS=$(uname -s)
case "$OS" in
    Darwin)
        echo "macOS detected — running mac_install.sh"
        exec "$(dirname "${BASH_SOURCE[0]}")/mac_install.sh" "$@"
        ;;
    Linux)
        : # continue below
        ;;
    *)
        echo "Unsupported OS: $OS" >&2
        exit 1
        ;;
esac

# ── colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

info()    { echo -e "${CYAN}  →${RESET} $*"; }
success() { echo -e "${GREEN}  ✓${RESET} $*"; }
warn()    { echo -e "${YELLOW}  ⚠${RESET} $*"; }
error()   { echo -e "${RED}  ✗${RESET} $*" >&2; }
die()     { error "$*"; exit 1; }
header()  { echo -e "\n${BOLD}${CYAN}══ $* ══${RESET}"; }

# ── paths ─────────────────────────────────────────────────────────────────────
INSTALL_DIR="$HOME/.local/share/hinglish-dictate"
VENV_DIR="$INSTALL_DIR/venv"
MODEL_DIR="$INSTALL_DIR/models"
APEX_DIR="$MODEL_DIR/apex"
LLM_DIR="$MODEL_DIR/cleanup-llm"
SYSTEMD_DIR="$HOME/.config/systemd/user"
BIN_DIR="$HOME/.local/bin"
GNOME_EXT_DIR="$HOME/.local/share/gnome-shell/extensions/hinglish@hinglish.local"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="$INSTALL_DIR/config.toml"

# ── step tracker ──────────────────────────────────────────────────────────────
STEP=0
total_steps=9
step() { STEP=$((STEP+1)); echo -e "\n${BOLD}[${STEP}/${total_steps}] $*${RESET}"; }

# =============================================================================
# 1. SYSTEM CHECK
# =============================================================================
step "Checking system requirements"

# Wayland
if [[ -z "${WAYLAND_DISPLAY:-}" ]]; then
    warn "WAYLAND_DISPLAY not set — are you running a Wayland session?"
    warn "The dictation pipeline requires Wayland (ydotool needs /dev/uinput)."
    read -r -p "  Continue anyway? [y/N] " reply
    [[ "${reply,,}" == "y" ]] || die "Aborted."
fi

# NVIDIA GPU
if ! command -v nvidia-smi &>/dev/null; then
    warn "nvidia-smi not found — no NVIDIA GPU detected."
    warn "The pipeline needs 4+ GB VRAM for real-time Whisper inference."
    read -r -p "  Continue anyway? [y/N] " reply
    [[ "${reply,,}" == "y" ]] || die "Aborted."
else
    VRAM_MB=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d ' ')
    if [[ -n "$VRAM_MB" ]] && (( VRAM_MB < 4000 )); then
        warn "GPU has ${VRAM_MB} MB VRAM — 4000+ MB recommended."
    else
        success "GPU detected: $(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)"
    fi
fi

# Python 3.12
if command -v python3.12 &>/dev/null; then
    success "Python 3.12: $(python3.12 --version)"
else
    info "Python 3.12 not found — will install it"
fi

# user in input group (required for evdev push-to-talk)
if groups | grep -qw input; then
    success "User is in 'input' group"
else
    warn "User is NOT in 'input' group — push-to-talk will not work."
    warn "Run:  sudo usermod -aG input \$USER  then log out and back in."
    warn "The installer will add you now; it takes effect on next login."
fi

# =============================================================================
# 2. SYSTEM PACKAGES
# =============================================================================
step "Installing system packages"

detect_distro() {
    if [[ -f /etc/os-release ]]; then
        # shellcheck source=/dev/null
        . /etc/os-release
        echo "${ID:-unknown}"
    else
        echo "unknown"
    fi
}

DISTRO=$(detect_distro)

install_packages_fedora() {
    local pkgs=(
        python3.12 python3.12-devel
        pipewire-utils          # pw-record
        wl-clipboard            # wl-copy / wl-paste
        ydotool                 # keyboard simulation via uinput
        socat                   # socket communication
        gcc gcc-c++             # llama-cpp-python build deps
        git
    )
    info "dnf install ${pkgs[*]}"
    sudo dnf install -y "${pkgs[@]}" 2>&1 | grep -E "^(Installing|Upgrading|Nothing|Error)" || true
}

install_packages_ubuntu_debian() {
    local pkgs=(
        python3.12 python3.12-dev python3.12-venv
        pipewire               # pw-record is part of pipewire
        wl-clipboard           # wl-copy
        ydotool
        socat
        build-essential        # llama-cpp-python build deps
        git
    )
    info "apt-get install ${pkgs[*]}"
    sudo apt-get update -qq
    sudo apt-get install -y "${pkgs[@]}" 2>&1 | grep -E "^(Setting up|Get:|Err:)" || true
}

case "$DISTRO" in
    fedora|rhel|centos|rocky|alma)
        install_packages_fedora ;;
    ubuntu|debian|linuxmint|pop)
        install_packages_ubuntu_debian ;;
    *)
        warn "Unknown distro '$DISTRO' — skipping system package install."
        warn "Please ensure these are installed: python3.12, pw-record, wl-clipboard,"
        warn "  ydotool, socat, gcc, g++, git" ;;
esac

# Add user to input group
if ! groups | grep -qw input; then
    info "Adding $USER to 'input' group (takes effect on next login)"
    sudo usermod -aG input "$USER"
fi
success "System packages ready"

# =============================================================================
# 3. PYTHON VENV + PACKAGES
# =============================================================================
step "Creating Python 3.12 venv and installing packages"

PYTHON312=$(command -v python3.12 || true)
[[ -n "$PYTHON312" ]] || die "python3.12 not found after install step."

if [[ ! -d "$VENV_DIR" ]]; then
    info "Creating venv at $VENV_DIR"
    "$PYTHON312" -m venv "$VENV_DIR"
fi

VPYTHON="$VENV_DIR/bin/python3"

# Ensure pip in venv
"$VPYTHON" -m ensurepip --quiet 2>/dev/null || true
"$VPYTHON" -m pip install --quiet --upgrade pip

info "Installing PyTorch with CUDA 12 support (~2 GB download)"
"$VPYTHON" -m pip install --quiet \
    torch \
    --index-url https://download.pytorch.org/whl/cu121

info "Installing core Python packages"
"$VPYTHON" -m pip install --quiet \
    transformers \
    accelerate \
    huggingface_hub \
    soundfile \
    soxr \
    evdev \
    kernels

info "Building llama-cpp-python from source (CPU-only, ~5 min)"
info "This builds against your local compiler — avoids CUDA version mismatches."
"$VPYTHON" -m pip install --quiet \
    llama-cpp-python \
    --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu \
    || "$VPYTHON" -m pip install --quiet llama-cpp-python

success "Python packages installed"

# =============================================================================
# 4. DOWNLOAD WHISPER MODEL (Apex CTranslate2)
# =============================================================================
step "Downloading Whisper model — Oriserve/Whisper-Hindi2Hinglish-Apex ct2-int8 (~777 MB)"

APEX_CT2_DIR="$MODEL_DIR/apex-ct2"
mkdir -p "$APEX_CT2_DIR"

if [[ -f "$APEX_CT2_DIR/model.bin" ]]; then
    success "Apex ct2-int8 model already downloaded, skipping"
else
    info "Downloading from HuggingFace (no account required, Apache 2.0 licence)"
    "$VPYTHON" - <<'PYEOF'
from huggingface_hub import snapshot_download
from pathlib import Path

dest = Path.home() / ".local/share/hinglish-dictate/models/apex"
print(f"  Downloading Apex safetensors to {dest} …")
snapshot_download(
    repo_id="Oriserve/Whisper-Hindi2Hinglish-Apex",
    local_dir=str(dest),
    ignore_patterns=["*.msgpack", "flax_model*", "tf_model*", "rust_model*"],
)
print("  Converting to CTranslate2 int8_float16 …")
import subprocess, sys
ct2_dest = dest.parent / "apex-ct2"
ct2_dest.mkdir(exist_ok=True)
subprocess.run([
    sys.executable, "-m", "ctranslate2.converters.transformers",
    "--model", str(dest),
    "--output_dir", str(ct2_dest),
    "--quantization", "int8_float16",
    "--force",
], check=True)
# Copy tokenizer files needed by faster-whisper
import shutil
for f in ["tokenizer.json", "vocab.json", "merges.txt",
          "special_tokens_map.json", "added_tokens.json",
          "tokenizer_config.json", "preprocessor_config.json"]:
    src = dest / f
    if src.exists():
        shutil.copy(src, ct2_dest / f)
# Clean up the large safetensors — only keep the ct2 version
shutil.rmtree(dest, ignore_errors=True)
print("  Done. apex-ct2 ready, original safetensors removed.")
PYEOF
    success "Apex ct2-int8 model ready"
fi

# =============================================================================
# 5. LANGUAGE SUPPORT
# =============================================================================
echo
echo -e "${BOLD}  Which languages should the local model handle?${RESET}"
echo
echo "  1) Hindi / Hinglish only          (default, leanest)"
echo "     • Apex Whisper model only — 783 MB disk, ~1.15 GB VRAM, ~0.4 GB RAM"
echo "     • English words inside Hinglish still work; cleanup is rule-based"
echo "     • Best if you dictate English with another app (e.g. Superwhisper)"
echo
echo "  2) Hindi + English                (both)"
echo "     • adds the Qwen2.5-1.5B cleanup LLM for English grammar"
echo "     • +941 MB disk, +~1.6 GB RAM (English is polished, Hindi untouched)"
echo
echo "  3) English only"
echo "     • same models as option 2, but Whisper is told the audio is English"
echo "     • Superwhisper usually transcribes English better — pick this only"
echo "       if you want everything in one tool"
echo
read -r -p "  Your choice [1]: " lang_choice
lang_choice="${lang_choice:-1}"

case "$lang_choice" in
    2)     ENGLISH_LLM="true";  STT_LANG="hi" ;;
    3)     ENGLISH_LLM="true";  STT_LANG="en" ;;
    1|"")  ENGLISH_LLM="false"; STT_LANG="hi" ;;
    *)     ENGLISH_LLM="false"; STT_LANG="hi" ;;
esac

if [[ "$ENGLISH_LLM" == "true" ]]; then
    step "Downloading Qwen2.5-1.5B English cleanup LLM (~941 MB)"

    mkdir -p "$LLM_DIR"
    QWEN_PATH="$LLM_DIR/Qwen2.5-1.5B-Instruct-Q4_K_M.gguf"

    if [[ -f "$QWEN_PATH" ]]; then
        success "Qwen2.5-1.5B already downloaded, skipping"
    else
        info "Downloading Qwen2.5-1.5B-Instruct Q4_K_M"
        info "Apache 2.0 licence — public model"
        "$VPYTHON" - <<'PYEOF'
from huggingface_hub import hf_hub_download
from pathlib import Path

dest = Path.home() / ".local/share/hinglish-dictate/models/cleanup-llm"
print(f"  Downloading to {dest} …")
hf_hub_download(
    repo_id="bartowski/Qwen2.5-1.5B-Instruct-GGUF",
    filename="Qwen2.5-1.5B-Instruct-Q4_K_M.gguf",
    local_dir=str(dest),
)
print("  Done.")
PYEOF
        success "Qwen2.5-1.5B downloaded"
    fi
else
    success "English LLM skipped — Hindi/Hinglish only (English cleanup uses rules)"
fi
info "Language mode: STT=$STT_LANG, English LLM=$ENGLISH_LLM"

# =============================================================================
# 6. INSTALL SOURCE FILES
# =============================================================================
step "Installing source files"

mkdir -p "$INSTALL_DIR"

for f in daemon.py cleanup.py indicator.py hotwords.txt; do
    if [[ -f "$REPO_DIR/$f" ]]; then
        cp "$REPO_DIR/$f" "$INSTALL_DIR/$f"
        info "Installed $f"
    fi
done
success "Source files installed"

# ── hotwords.txt: create only if not already there (preserve user edits on reinstall)
HOTWORDS_FILE="$INSTALL_DIR/hotwords.txt"
if [[ ! -f "$HOTWORDS_FILE" ]]; then
    cp "$REPO_DIR/hotwords.txt.example" "$HOTWORDS_FILE"
    info "Created hotwords.txt (vocabulary hints for proper nouns and brand names)"
else
    info "hotwords.txt already exists — keeping your customisations"
fi

# =============================================================================
# 7. CONFIGURE HOTKEY + PASTE
# =============================================================================
step "Configuring hotkey and paste settings"

echo
echo -e "${BOLD}  Choose your push-to-talk key${RESET}"
echo "  This key starts recording when held and transcribes when released."
echo
echo "  Common choices:"
echo "    1) Right Ctrl   (default — no conflict with editor shortcuts)"
echo "    2) F10          (clashes with Neovim's DAP step-over)"
echo "    3) F9           (only if you do not use Superwhisper)"
echo "    4) Caps Lock    (repurpose an unused key)"
echo "    5) F8"
echo "    6) Enter a custom KEY_* name or keycode"
echo

read -r -p "  Your choice [1]: " key_choice
key_choice="${key_choice:-1}"

case "$key_choice" in
    1|"")  HOTKEY="KEY_RIGHTCTRL" ;;
    2)     HOTKEY="KEY_F10" ;;
    3)     HOTKEY="KEY_F9" ;;
    4)     HOTKEY="KEY_CAPSLOCK" ;;
    5)     HOTKEY="KEY_F8" ;;
    6)
        echo
        echo "  Enter a KEY_* name (e.g. KEY_F11) or integer keycode (e.g. 87)."
        echo "  Full list: python3 -c \"from evdev import ecodes; print([k for k in dir(ecodes) if k.startswith('KEY_')])\""
        read -r -p "  Key: " HOTKEY
        ;;
    *)     HOTKEY="KEY_RIGHTCTRL" ;;
esac
info "Hotkey set to: $HOTKEY"

echo
echo -e "${BOLD}  Choose paste method${RESET}"
echo "  After transcription the text is always copied to clipboard."
echo "  Auto-paste sends a keyboard shortcut to paste it immediately."
echo
echo "  1) Ctrl+Shift+V  — terminals (Kitty, GNOME Terminal, etc.) (default)"
echo "  2) Ctrl+V        — browsers, editors, Slack (most apps)"
echo "  3) Clipboard only                  (paste manually with Ctrl+V)"
echo

read -r -p "  Your choice [1]: " paste_choice
paste_choice="${paste_choice:-1}"

case "$paste_choice" in
    1|"")  PASTE_METHOD="clipboard_paste"; PASTE_KEYS="ctrl_shift_v" ;;
    2)     PASTE_METHOD="clipboard_paste"; PASTE_KEYS="ctrl_v" ;;
    3)     PASTE_METHOD="clipboard_only";  PASTE_KEYS="ctrl_shift_v" ;;
    *)     PASTE_METHOD="clipboard_paste"; PASTE_KEYS="ctrl_shift_v" ;;
esac
info "Paste method: $PASTE_METHOD / $PASTE_KEYS"

# Write config.toml (from template, with user choices substituted)
if [[ -f "$REPO_DIR/config.toml.example" ]]; then
    sed \
        -e "s|key = \"KEY_RIGHTCTRL\"|key = \"$HOTKEY\"|" \
        -e "s|paste_keys = \"ctrl_shift_v\"|paste_keys = \"$PASTE_KEYS\"|" \
        -e "s|method = \"clipboard_paste\"|method = \"$PASTE_METHOD\"|" \
        -e "s|language = \"hi\"|language = \"$STT_LANG\"|" \
        -e "s|english_llm = false|english_llm = ${ENGLISH_LLM:-false}|" \
        "$REPO_DIR/config.toml.example" > "$CONFIG_FILE"
else
    # Generate minimal config if template not found
    cat > "$CONFIG_FILE" <<TOML
[hotkey]
key = "$HOTKEY"

[paste]
method = "$PASTE_METHOD"
paste_keys = "$PASTE_KEYS"
paste_delay = 0.15

[audio]
sample_rate = 48000
min_duration = 0.5

[stt]
language = "$STT_LANG"

[cleanup]
language = "auto"
english_llm = ${ENGLISH_LLM:-false}
TOML
fi
success "Config written to $CONFIG_FILE"

# =============================================================================
# 8. SYSTEMD SERVICES + TOGGLE SCRIPT
# =============================================================================
step "Installing systemd services and toggle script"

mkdir -p "$SYSTEMD_DIR"

# hinglish-dictate.service
cp "$REPO_DIR/systemd/hinglish-dictate.service" "$SYSTEMD_DIR/hinglish-dictate.service"
success "Installed hinglish-dictate.service"

# ydotoold.service
cp "$REPO_DIR/systemd/ydotoold.service" "$SYSTEMD_DIR/ydotoold.service"
success "Installed ydotoold.service"

# Export YDOTOOL_SOCKET for interactive shells
SOCK_LINE='export YDOTOOL_SOCKET="$XDG_RUNTIME_DIR/.ydotool_socket"'
for rc in "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.zshrc"; do
    if [[ -f "$rc" ]] && ! grep -q "YDOTOOL_SOCKET" "$rc"; then
        echo "" >> "$rc"
        echo "# hinglish-dictate: ydotool socket" >> "$rc"
        echo "$SOCK_LINE" >> "$rc"
        info "Added YDOTOOL_SOCKET to $rc"
    fi
done

# toggle script (fallback / manual use)
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/hinglish-toggle" <<'SCRIPT'
#!/usr/bin/env bash
# hinglish-toggle — manual toggle fallback (PTT is handled by daemon directly)
SOCKET=/tmp/hinglish-dictate.sock
VENV="$HOME/.local/share/hinglish-dictate/venv"
DAEMON="$HOME/.local/share/hinglish-dictate/daemon.py"

if ! socat -u /dev/null "UNIX-CONNECT:$SOCKET" 2>/dev/null; then
    nohup "$VENV/bin/python" "$DAEMON" \
        >> "$HOME/.local/share/hinglish-dictate/daemon.log" 2>&1 &
    for i in $(seq 1 60); do
        sleep 0.5
        socat -u /dev/null "UNIX-CONNECT:$SOCKET" 2>/dev/null && break
    done
fi

STATUS=$(echo "STATUS" | socat -t2 - "UNIX-CONNECT:$SOCKET" 2>/dev/null | tr -d '[:space:]')
case "$STATUS" in
    IDLE)        echo "RECORD" | socat -t2 - "UNIX-CONNECT:$SOCKET" > /dev/null ;;
    RECORDING)   echo "STOP"   | socat -t2 - "UNIX-CONNECT:$SOCKET" > /dev/null ;;
    TRANSCRIBING) ;;
    *) echo "hinglish-toggle: daemon not responding (status: '$STATUS')" >&2 ;;
esac
SCRIPT
chmod +x "$BIN_DIR/hinglish-toggle"
success "Installed hinglish-toggle to $BIN_DIR"

# reload + enable + start
systemctl --user daemon-reload
systemctl --user enable --now ydotoold.service
systemctl --user enable --now hinglish-dictate.service

# wait for daemon ready
info "Waiting for daemon to become ready …"
for i in $(seq 1 60); do
    sleep 1
    if systemctl --user is-active --quiet hinglish-dictate.service; then
        if socat -u /dev/null "UNIX-CONNECT:/tmp/hinglish-dictate.sock" 2>/dev/null; then
            success "Daemon is running"
            break
        fi
    fi
    if (( i == 60 )); then
        warn "Daemon did not start in 60s — check: journalctl --user -u hinglish-dictate.service"
    fi
done

# =============================================================================
# 9. GNOME SHELL EXTENSION (optional)
# =============================================================================
step "Installing GNOME Shell extension (floating pill UI)"

if [[ -d "$REPO_DIR/gnome-extension" ]]; then
    mkdir -p "$GNOME_EXT_DIR"
    cp "$REPO_DIR/gnome-extension/extension.js" "$GNOME_EXT_DIR/"
    cp "$REPO_DIR/gnome-extension/metadata.json" "$GNOME_EXT_DIR/"
    success "Extension installed to $GNOME_EXT_DIR"

    # Try to enable via gnome-extensions CLI
    if command -v gnome-extensions &>/dev/null; then
        gnome-extensions enable hinglish@hinglish.local 2>/dev/null && \
            success "Extension enabled" || \
            warn "Could not auto-enable — log out and log back in to activate the pill UI"
    else
        warn "gnome-extensions CLI not found — log out and back in to activate"
    fi
else
    warn "gnome-extension/ directory not found in repo — skipping"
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
echo -e "  • Hold ${BOLD}${HOTKEY}${RESET} to start recording"
echo -e "  • Release ${BOLD}${HOTKEY}${RESET} to transcribe and paste"
echo -e "  • Text appears in whatever window is focused"
echo
echo -e "  ${BOLD}Config file:${RESET}  $CONFIG_FILE"
echo -e "  ${BOLD}Vocabulary:${RESET}   $INSTALL_DIR/hotwords.txt"
echo -e "              Add names, brand names, tool names that get mis-heard."
echo -e "              Edit and save — reloads automatically, no restart needed."
echo -e "  ${BOLD}Logs:${RESET}         journalctl --user -u hinglish-dictate.service -f"
echo -e "  ${BOLD}Restart:${RESET}      systemctl --user restart hinglish-dictate"
echo
if ! groups | grep -qw input; then
    echo -e "  ${YELLOW}${BOLD}ACTION REQUIRED:${RESET} Log out and back in for 'input' group to take effect."
    echo -e "  Push-to-talk will not work until you do this."
    echo
fi
if [[ "${WAYLAND_DISPLAY:-}" == "" ]]; then
    echo -e "  ${YELLOW}${BOLD}NOTE:${RESET} Switch to a Wayland session for full functionality."
    echo
fi
