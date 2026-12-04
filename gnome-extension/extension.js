// Hinglish Dictation — GNOME Shell extension
// Shows a floating pill above all windows when recording/transcribing.
// Listens for state changes via D-Bus signal on com.hinglish.Dictation.
//
// Compatible with GNOME Shell 46–51.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const DBUS_PATH  = '/com/hinglish/Dictation';
const DBUS_IFACE = 'com.hinglish.Dictation';
const BOTTOM_MARGIN = 40;
const FADE_IN_MS    = 80;
const FADE_OUT_MS   = 100;

const IFACE_XML = `
<node>
  <interface name="com.hinglish.Dictation">
    <signal name="StateChanged">
      <arg type="s" name="state"/>
    </signal>
    <method name="GetState">
      <arg type="s" direction="out" name="state"/>
    </method>
  </interface>
</node>`;

export default class HinglishExtension extends Extension {
    enable() {
        this._pill       = null;
        this._dot        = null;
        this._lbl        = null;
        this._pulseTimer = null;
        this._alpha      = 1.0;
        this._alphaDir   = -1;
        this._state      = 'IDLE';
        this._sigId      = null;
        this._proxy      = null;

        this._buildPill();
        this._connectDbus();
    }

    disable() {
        this._hidePill(true);
        if (this._pulseTimer) {
            GLib.source_remove(this._pulseTimer);
            this._pulseTimer = null;
        }
        if (this._sigId && this._proxy) {
            this._proxy.disconnectSignal(this._sigId);
            this._sigId = null;
        }
        if (this._pill) {
            if (this._pill.get_parent())
                Main.layoutManager.removeChrome(this._pill);
            this._pill.destroy();
            this._pill = null;
        }
        this._proxy = null;
    }

    // ── pill widget ──────────────────────────────────────────────────────────
    _buildPill() {
        // St.BoxLayout: use Clutter.Orientation (not deprecated 'vertical' prop)
        this._pill = new St.BoxLayout({
            style_class: 'hinglish-pill',
            style: this._pillStyle('idle'),
            // horizontal is the default orientation in GNOME 51+
            reactive: false,
            visible: false,
            opacity: 0,
        });

        this._dot = new St.Widget({
            style: 'width:9px; height:9px; border-radius:9px; ' +
                   'background-color:white; margin-right:7px;',
            y_align: Clutter.ActorAlign.CENTER,
            visible: true,
        });
        this._pill.add_child(this._dot);

        this._lbl = new St.Label({
            text: '🎙  Hinglish',
            style: 'color:white; font-size:13px; font-weight:bold;',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._pill.add_child(this._lbl);

        Main.layoutManager.addTopChrome(this._pill, {affectsInputRegion: false});
        this._repositionPill();
    }

    _pillStyle(state) {
        const base = 'border-radius:999px; padding:7px 16px; ' +
                     'border:1.5px solid rgba(255,255,255,0.12);';
        if (state === 'recording')
            return base + 'background-color:rgba(220,38,38,0.93);';
        if (state === 'transcribing')
            return base + 'background-color:rgba(217,119,6,0.93);';
        return base + 'background-color:rgba(20,20,20,0.9);';
    }

    _repositionPill() {
        if (!this._pill) return;
        const monitor = Main.layoutManager.primaryMonitor;
        if (!monitor) return;
        // Measure preferred width; fall back to 160px before first paint
        const [, pillW] = this._pill.get_preferred_width(-1);
        const [, pillH] = this._pill.get_preferred_height(-1);
        const w = pillW > 10 ? pillW : 170;
        const h = pillH > 10 ? pillH : 36;
        this._pill.set_position(
            monitor.x + monitor.width  - w - 32,
            monitor.y + monitor.height - h - BOTTOM_MARGIN
        );
    }

    // ── state transitions ────────────────────────────────────────────────────
    _setState(newState) {
        if (this._state === newState) return;
        this._state = newState;

        if (newState === 'IDLE') {
            this._stopPulse();
            this._hidePill(false);
        } else if (newState === 'RECORDING') {
            this._pill.set_style(this._pillStyle('recording'));
            this._lbl.set_text('🎙  Hinglish');
            this._dot.show();
            this._showPill();
            this._startPulse();
        } else if (newState === 'TRANSCRIBING') {
            this._stopPulse();
            this._pill.set_style(this._pillStyle('transcribing'));
            this._lbl.set_text('⏳  Transcribing…');
            this._dot.hide();
            this._showPill();
        }
    }

    _showPill() {
        if (!this._pill) return;
        this._repositionPill();
        this._pill.show();
        this._pill.ease({
            opacity: 255,
            duration: FADE_IN_MS,
            mode: Clutter.AnimationMode.EASE_OUT_QUAD,
        });
    }

    _hidePill(immediate) {
        if (!this._pill || !this._pill.visible) return;
        if (immediate) {
            this._pill.opacity = 0;
            this._pill.hide();
            return;
        }
        this._pill.ease({
            opacity: 0,
            duration: FADE_OUT_MS,
            mode: Clutter.AnimationMode.EASE_IN_QUAD,
            onComplete: () => { if (this._pill) this._pill.hide(); },
        });
    }

    // ── pulsing dot ──────────────────────────────────────────────────────────
    _startPulse() {
        if (this._pulseTimer) return;
        this._alpha    = 1.0;
        this._alphaDir = -1;
        this._pulseTimer = GLib.timeout_add(60, () => {
            if (!this._dot) return GLib.SOURCE_REMOVE;
            this._alpha += this._alphaDir * 0.07;
            if (this._alpha <= 0.25) this._alphaDir = 1;
            else if (this._alpha >= 1.0) this._alphaDir = -1;
            this._dot.set_opacity(Math.round(this._alpha * 255));
            return GLib.SOURCE_CONTINUE;
        });
    }

    _stopPulse() {
        if (!this._pulseTimer) return;
        GLib.source_remove(this._pulseTimer);
        this._pulseTimer = null;
        if (this._dot) this._dot.set_opacity(255);
    }

    // ── D-Bus ────────────────────────────────────────────────────────────────
    _connectDbus() {
        try {
            const ProxyClass = Gio.DBusProxy.makeProxyWrapper(IFACE_XML);
            this._proxy = new ProxyClass(
                Gio.DBus.session,
                'com.hinglish.Dictation',
                DBUS_PATH,
                null,
                Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES |
                Gio.DBusProxyFlags.DO_NOT_AUTO_START
            );
            this._sigId = this._proxy.connectSignal(
                'StateChanged',
                (_proxy, _sender, [s]) => this._setState(s)
            );
            // Query current state in case daemon is already running
            try {
                const result = this._proxy.GetStateSync();
                if (result?.[0]) this._setState(result[0]);
            } catch (_) {}
        } catch (e) {
            log(`hinglish: D-Bus connect error: ${e}`);
        }
    }
}
