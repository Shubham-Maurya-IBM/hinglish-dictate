#!/usr/bin/env python3
"""
Hinglish dictation indicator — floating pill, identical feel to Superwhisper.

Controlled via a Unix socket: /tmp/hinglish-indicator.sock
Commands (newline-terminated):
  RECORDING      – show red pulsing mic pill
  TRANSCRIBING   – show amber spinner pill
  IDLE           – hide
  QUIT           – exit

Uses GTK4 + gtk4-layer-shell so the pill floats above every window on
the Wayland compositor (GNOME / Mutter).  Falls back to a regular
always-on-top window if layer-shell is unavailable.
"""

import sys, os, socket, threading, math, time
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('GLib', '2.0')
from gi.repository import Gtk, GLib, Gdk, GObject

try:
    gi.require_version('Gtk4LayerShell', '1.0')
    from gi.repository import Gtk4LayerShell
    HAS_LAYER_SHELL = True
except Exception:
    HAS_LAYER_SHELL = False

SOCKET_PATH = "/tmp/hinglish-indicator.sock"

# ── CSS ───────────────────────────────────────────────────────────────────────
CSS = b"""
window, .background {
    background: transparent;
    border: none;
    box-shadow: none;
}

.pill {
    background: rgba(20, 20, 20, 0.92);
    border-radius: 999px;
    padding: 8px 16px;
    border: 1.5px solid rgba(255,255,255,0.08);
}

/* Recording state */
.pill.recording {
    background: rgba(220, 38, 38, 0.92);
    border-color: rgba(255,100,100,0.4);
}

/* Transcribing state */
.pill.transcribing {
    background: rgba(217, 119, 6, 0.92);
    border-color: rgba(255,180,50,0.4);
}

.label {
    color: white;
    font-size: 13px;
    font-weight: 600;
    font-family: "Inter", "SF Pro Display", sans-serif;
    letter-spacing: 0.3px;
}

.dot {
    background: white;
    border-radius: 999px;
    min-width: 8px;
    min-height: 8px;
    margin-right: 6px;
}
"""

# ── Drawing area for animated mic icon ────────────────────────────────────────
class MicDot(Gtk.DrawingArea):
    """A pulsing dot that animates while recording."""
    def __init__(self):
        super().__init__()
        self.set_content_width(10)
        self.set_content_height(10)
        self._alpha = 1.0
        self._direction = -1
        self._tick = 0
        self.set_draw_func(self._draw)

    def _draw(self, area, cr, w, h):
        cr.arc(w/2, h/2, 4.5, 0, 2*math.pi)
        cr.set_source_rgba(1, 1, 1, self._alpha)
        cr.fill()

    def pulse(self):
        self._alpha += self._direction * 0.06
        if self._alpha <= 0.3:
            self._direction = 1
        elif self._alpha >= 1.0:
            self._direction = -1
        self.queue_draw()
        return True  # keep timer running


class IndicatorWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app)
        self.set_title("Hinglish Indicator")
        self.set_decorated(False)
        self.set_resizable(False)

        # Layer-shell setup (floats above all windows)
        if HAS_LAYER_SHELL and Gtk4LayerShell.is_supported():
            Gtk4LayerShell.init_for_window(self)
            Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
            Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.BOTTOM, True)
            Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.RIGHT, True)
            Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.BOTTOM, 32)
            Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.RIGHT, 32)
            Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)
            Gtk4LayerShell.set_namespace(self, "hinglish-indicator")
        else:
            # Fallback: regular window, stay on top
            self.set_keep_above(True)

        # Transparent background
        self.set_opacity(1.0)

        # Load CSS
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        # Build pill widget
        self._pill = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self._pill.add_css_class("pill")

        self._dot = MicDot()
        self._pill.append(self._dot)

        self._label = Gtk.Label(label="🎙  Recording")
        self._label.add_css_class("label")
        self._pill.append(self._label)

        self.set_child(self._pill)

        self._pulse_timer = None
        self._state = "IDLE"
        self.set_visible(False)

    # ── public state setters (called from GLib.idle_add) ─────────────────
    def show_recording(self):
        self._state = "RECORDING"
        self._label.set_text("🎙  Recording")
        self._pill.remove_css_class("transcribing")
        self._pill.add_css_class("recording")
        self._dot.set_visible(True)
        if not self._pulse_timer:
            self._pulse_timer = GLib.timeout_add(60, self._dot.pulse)
        self.set_visible(True)
        self.present()

    def show_transcribing(self):
        self._state = "TRANSCRIBING"
        self._label.set_text("⏳  Transcribing…")
        self._pill.remove_css_class("recording")
        self._pill.add_css_class("transcribing")
        self._dot.set_visible(False)
        if self._pulse_timer:
            GLib.source_remove(self._pulse_timer)
            self._pulse_timer = None
        self.set_visible(True)
        self.present()

    def show_idle(self):
        self._state = "IDLE"
        if self._pulse_timer:
            GLib.source_remove(self._pulse_timer)
            self._pulse_timer = None
        self.set_visible(False)


class IndicatorApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="com.hinglish.Indicator")
        self._win = None
        self.connect("activate", self._on_activate)

    def _on_activate(self, app):
        self._win = IndicatorWindow(app)
        self._win.present()
        self._win.set_visible(False)
        # Start socket listener thread
        threading.Thread(target=self._socket_server, daemon=True).start()

    def _socket_server(self):
        try:
            os.unlink(SOCKET_PATH)
        except OSError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(SOCKET_PATH)
        srv.listen(5)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        with conn:
            try:
                cmd = conn.recv(32).decode().strip().upper()
            except Exception:
                return
            if not cmd:
                return
            if cmd == "RECORDING":
                GLib.idle_add(self._win.show_recording)
            elif cmd == "TRANSCRIBING":
                GLib.idle_add(self._win.show_transcribing)
            elif cmd == "IDLE":
                GLib.idle_add(self._win.show_idle)
            elif cmd == "QUIT":
                GLib.idle_add(self.quit)


def main():
    app = IndicatorApp()
    app.run(sys.argv)

if __name__ == "__main__":
    main()
