"""Where is the user dictating? Frontmost app + window title -> a style category.

Captured in the background the moment the hotkey is pressed (the app in front at that
moment is where the text will be pasted), so it adds no latency. Browser window titles
name the site ("Inbox - Gmail", "Messaging | LinkedIn"), which tells email from a DM
from a post. Reading the title needs the Accessibility permission VoiceBud already has.
"""
import threading

BROWSERS = {"opera", "google chrome", "chrome", "safari", "arc", "firefox", "brave browser",
            "microsoft edge", "dia", "vivaldi", "chromium", "orion", "zen"}


def _frontmost():
    """(app name, window title) of the frontmost app. Title is '' if unavailable."""
    from AppKit import NSWorkspace
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return "", ""
    name = app.localizedName() or ""
    title = ""
    try:
        from ApplicationServices import (AXUIElementCopyAttributeValue,
                                         AXUIElementCreateApplication,
                                         AXUIElementSetMessagingTimeout)
        el = AXUIElementCreateApplication(app.processIdentifier())
        AXUIElementSetMessagingTimeout(el, 0.3)  # never wait on a busy app
        err, win = AXUIElementCopyAttributeValue(el, "AXFocusedWindow", None)
        if err == 0 and win is not None:
            err, t = AXUIElementCopyAttributeValue(win, "AXTitle", None)
            if err == 0 and t:
                title = str(t)
    except Exception:
        pass
    return name, title


def categorize(app, title, cfg):
    """Browser: match the window title. Other apps: match the app name exactly."""
    if app.lower() in BROWSERS:
        low = title.lower()
        for pattern, category in (cfg.get("titles") or {}).items():
            if pattern.lower() in low:
                return category
    else:
        for name, category in (cfg.get("apps") or {}).items():
            if name.lower() == app.lower():
                return category
    return cfg.get("default", "default")


class ContextProbe:
    """Start on hotkey press, read when the transcript is ready."""

    def __init__(self, cfg):
        self.cfg = cfg or {}
        self.app, self.title, self.category = "", "", self.cfg.get("default", "default")
        self._done = threading.Event()
        if not self.cfg.get("enabled", True):
            self._done.set()
            return
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.app, self.title = _frontmost()
            self.category = categorize(self.app, self.title, self.cfg)
        except Exception:
            pass
        self._done.set()

    def result(self, timeout=0.5):
        self._done.wait(timeout)
        return self.category
