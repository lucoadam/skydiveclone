"""Isolated input and capture targets. Never post events to the desktop."""

from __future__ import annotations

import io
from contextlib import ExitStack, contextmanager
from urllib.parse import quote_plus, urlsplit

from PIL import Image, ImageDraw, ImageFont

from errors import DirectError
from screen import ImageCapture


class BackgroundTarget(ImageCapture):
    """Use one coordinate space and one target for both observation and input."""

    background = True
    scale_x = scale_y = 1.0

    def __init__(self, abort, image_format: str, width: int, height: int):
        super().__init__(image_format)
        self.abort = abort
        self.native_width = self.point_width = width
        self.native_height = self.point_height = height
        self.position = None
        self.preview = None

    def grab(self, mode="native"):
        image = self._grab()
        if self.preview:
            self.preview(image, self.position)
        return image

    def _grab(self):
        raise NotImplementedError

    def move(self, x, y):
        self.abort.check()
        self.position = (x, y)

    def wait(self, seconds):
        self.abort.wait(max(0, min(seconds, 30)))
        self.abort.check()

    def open_app(self, name, path=None):
        raise DirectError("Background tasks cannot launch or switch desktop apps.")

    def open_url(self, url):
        raise DirectError("Use --background without --background-app for web navigation.")

    def close(self):
        pass


_MODS = {
    "CMD": "Meta",
    "COMMAND": "Meta",
    "META": "Meta",
    "SUPER": "Meta",
    "ALT": "Alt",
    "OPT": "Alt",
    "OPTION": "Alt",
    "SHIFT": "Shift",
    "CTRL": "Control",
    "CONTROL": "Control",
}
_KEYS = {
    "RETURN": "Enter",
    "ENTER": "Enter",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "SPACE": "Space",
    "TAB": "Tab",
    "BACKSPACE": "Backspace",
    "HOME": "Home",
    "END": "End",
    "PAGEUP": "PageUp",
    "PGUP": "PageUp",
    "PAGEDOWN": "PageDown",
    "PGDN": "PageDown",
    "DEL": "Delete",
    "DELETE": "Delete",
    "FORWARDDELETE": "Delete",
}
for _direction in ("Left", "Right", "Up", "Down"):
    _KEYS[_direction.upper()] = _KEYS["ARROW" + _direction.upper()] = "Arrow" + _direction


class BackgroundBrowser(BackgroundTarget):
    """A disposable, headless Chromium session with a page-local pointer."""

    def __init__(self, abort, image_format="jpeg"):
        super().__init__(abort, image_format, 1280, 800)
        from playwright.sync_api import sync_playwright

        self._resources = ExitStack()
        self.address = None
        try:
            driver = self._resources.enter_context(sync_playwright())
            browser = driver.chromium.launch(
                headless=True, chromium_sandbox=True, args=["--mute-audio"]
            )
            self._resources.callback(browser.close)
            context = browser.new_context(
                viewport={"width": self.point_width, "height": self.point_height},
                device_scale_factor=1,
                accept_downloads=False,
            )
            context.set_default_timeout(10000)
            self.page = context.new_page()
            context.on("page", self._select_page)
        except BaseException:
            self.close()
            raise

    def _select_page(self, page):
        self.page = page
        self.address = None

    def close(self):
        self._resources.close()

    def _grab(self):
        self.abort.check()
        raw = self.page.screenshot(type="png")
        image = Image.open(io.BytesIO(raw)).convert("RGB")
        # Headless Chromium has no browser chrome. Show the virtual location
        # field only while editing so page coordinates never need an offset.
        if self.address is not None:
            draw = ImageDraw.Draw(image)
            draw.rectangle((0, 0, image.width, 50), fill="#182534")
            draw.text(
                (16, 14),
                "Go to   " + (self.address[-100:] or "URL or search"),
                font=ImageFont.load_default(size=18),
                fill="white",
            )
        return image

    def open_app(self, name, path=None):
        if path:
            raise DirectError("Background browser cannot open local project paths.")
        if name.strip().lower() in {"browser", "chrome", "google chrome", "chromium"}:
            return "background browser"
        return super().open_app(name)

    def open_url(self, url):
        self.abort.check()
        url = url.strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise DirectError("Only HTTP and HTTPS URLs can be opened in the background browser.")
        self.address = None
        self.page.goto(url, wait_until="domcontentloaded")
        self.abort.check()
        return url

    def move(self, x, y):
        super().move(x, y)
        if self.address is None or y > 50:
            self.page.mouse.move(x, y)

    @contextmanager
    def _modifiers(self, keys):
        self.abort.check()
        if self.address is not None:
            raise DirectError("Press Enter or Escape to leave the browser location field first.")
        keyboard = self.page.keyboard
        with ExitStack() as stack:
            for key in keys or ():
                mod = _MODS.get(str(key).strip().upper())
                if not mod:
                    raise DirectError(f"Unsupported pointer modifier: {key}")
                keyboard.down(mod)
                stack.callback(keyboard.up, mod)
            yield

    def click(self, x, y, button="left", count=1, keys=None):
        if self.address is not None:
            if y <= 50:
                self.move(x, y)
                return
            self.address = None
        with self._modifiers(keys):
            if button in ("back", "forward"):
                return self._history(button)
            self.page.mouse.click(
                x, y, button="middle" if button == "wheel" else button, click_count=count
            )
            self.position = (x, y)

    def drag(self, path, keys=None):
        with self._modifiers(keys):
            self.move(*path[0])
            mouse = self.page.mouse
            mouse.down()
            try:
                for x, y in path[1:]:
                    self.abort.check()
                    mouse.move(x, y, steps=8 if len(path) == 2 else 1)
                    self.position = (x, y)
            finally:
                mouse.up()

    def scroll(self, x, y, scroll_x, scroll_y, keys=None):
        with self._modifiers(keys):
            self.move(x, y)
            self.page.mouse.wheel(scroll_x, scroll_y)

    def type_text(self, text):
        self.abort.check()
        if self.address is not None:
            self.address += text
        else:
            self.page.keyboard.insert_text(text)

    def _history(self, direction):
        navigate = self.page.go_back if direction == "back" else self.page.go_forward
        navigate(wait_until="domcontentloaded")

    def keypress(self, keys):
        self.abort.check()
        names = [str(k).strip().upper() for k in keys]
        mods = [_MODS[k] for k in names if k in _MODS]
        plain = [k for k in names if k not in _MODS]
        if len(plain) != 1:
            raise DirectError("Give one browser key plus any modifiers.")
        key = plain[0]
        if mods in (["Meta"], ["Control"]) and key == "L":
            self.address = ""
            return
        if self.address is not None:
            if key in ("ESC", "ESCAPE"):
                self.address = None
            elif key == "BACKSPACE":
                self.address = self.address[:-1]
            elif key in ("ENTER", "RETURN"):
                value = self.address.strip()
                if not value:
                    self.address = None
                elif urlsplit(value).scheme:
                    self.open_url(value)
                elif "." in value and not any(c.isspace() for c in value):
                    self.open_url("https://" + value)
                else:
                    self.open_url("https://www.google.com/search?q=" + quote_plus(value))
            else:
                raise DirectError("Use type, Enter, Backspace or Escape in the location field.")
            return
        if mods == ["Meta"] and key in ("[", "]"):
            return self._history("back" if key == "[" else "forward")
        if mods == ["Meta"] and key == "R":
            self.page.reload(wait_until="domcontentloaded")
            return
        if key in ("C", "V", "X") and any(m in ("Meta", "Control") for m in mods):
            raise DirectError("Clipboard shortcuts are disabled. Use type instead.")
        value = key.lower() if len(key) == 1 else _KEYS.get(key, key)
        self.page.keyboard.press("+".join([*mods, value]))
