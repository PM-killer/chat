import os
import math
import time
import shutil
import subprocess
import tempfile
import wave
import struct
import sys

try:
    from PySide6.QtCore import QRectF, QByteArray, QPointF, Qt
    from PySide6.QtGui import (
        QGuiApplication, QImage, QPainter, QColor, QPen,
        QFont, QFontMetricsF, QPolygonF, QPainterPath
    )
    from PySide6.QtSvg import QSvgRenderer

except ImportError as exc:
    raise SystemExit(
        "PySide6 is required.\n"
        "Install it with:\n"
        "py -3.14 -m pip install PySide6"
    ) from exc


W, H = 1920, 1080
FPS = 10
DURATION = 43
TOTAL_FRAMES = FPS * DURATION

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FILE = os.path.join(SCRIPT_DIR, "xiaozhi_tutorial.mp4")

WHITE = (255, 255, 255)
BLACK = (20, 25, 35)
BLUE = (25, 105, 245)
GREEN = (40, 190, 110)
RED = (235, 75, 75)
YELLOW = (255, 190, 45)
PAGE = (248, 251, 253)
BORDER = (218, 226, 235)
TEXT = (25, 33, 48)
MUTED = (105, 119, 140)


XIAOZHI_SVG = """<svg width="512" height="512" viewBox="0 0 512 512" fill="none" xmlns="http://www.w3.org/2000/svg">
<rect x="52" y="227" width="70" height="98" rx="34" fill="url(#mark)"/>
<rect x="390" y="227" width="70" height="98" rx="34" fill="url(#mark)"/>
<path d="M256 160v-42" stroke="url(#mark)" stroke-width="30" stroke-linecap="round"/>
<circle cx="256" cy="100" r="37" fill="url(#mark)"/>
<path d="M168 160h176c58 0 105 47 105 105s-47 105-105 105h-39l-55 50-7-50h-75c-58 0-105-47-105-105s47-105 105-105Z" fill="white" stroke="url(#mark)" stroke-width="34" stroke-linejoin="round"/>
<rect x="181" y="229" width="36" height="67" rx="18" fill="url(#mark)"/>
<rect x="295" y="229" width="36" height="67" rx="18" fill="url(#mark)"/>
<defs><linearGradient id="mark" x1="91" y1="361" x2="407" y2="135" gradientUnits="userSpaceOnUse">
<stop stop-color="#19C6E8"/><stop offset="0.48" stop-color="#1498FF"/><stop offset="1" stop-color="#1760FF"/>
</linearGradient></defs></svg>"""


CURSOR_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="160" height="180" viewBox="0 0 160 180">
<path d="M 12 9 C 12 5 16 4 21 7 L 137 76 C 143 80 141 86 133 88 L 91 94 L 118 145 C 122 153 119 159 111 163 L 96 171 C 88 175 82 172 78 164 L 51 113 L 24 139 C 17 146 10 142 10 132 Z"
fill="#ffffff" stroke="#20242b" stroke-width="5.5" stroke-linecap="round" stroke-linejoin="round"/>
<path d="M 20 24 L 21 125 Q 21 130 26 125 L 49 103" fill="none" stroke="#d7dce3" stroke-width="2.2" stroke-linecap="round"/>
</svg>"""


class GDITextRenderer:
    def __init__(self, width, height):
        self.width = width
        self.height = height

    @staticmethod
    def make_font(size, family="Segoe UI", bold=False):
        font = QFont(family)
        font.setPixelSize(max(8, int(size)))
        font.setBold(bool(bold))
        return font

    def measure(self, text, size, family="Segoe UI", bold=False):
        font = self.make_font(size, family, bold)
        metrics = QFontMetricsF(font)
        return (
            int(math.ceil(metrics.horizontalAdvance(str(text)))),
            int(math.ceil(metrics.height()))
        )

    def draw(self, canvas, x, y, text, size, color,
             family="Segoe UI", bold=False):
        canvas.draw_text(x, y, str(text), size, color, family, bold)

    def close(self):
        pass


TEXT_RENDERER = GDITextRenderer(W, H)


class Canvas:
    def __init__(self, color=PAGE):
        self.image = QImage(W, H, QImage.Format_RGB888)
        self.image.fill(QColor(*color))

        self.painter = QPainter(self.image)
        self.painter.setRenderHint(QPainter.Antialiasing, True)
        self.painter.setRenderHint(QPainter.TextAntialiasing, True)
        self.painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self._finished = False

    @staticmethod
    def qcolor(color):
        return QColor(int(color[0]), int(color[1]), int(color[2]))

    def _ensure_active(self):
        if self._finished:
            raise RuntimeError("Cannot draw after the frame has been finalized")

    @property
    def pixels(self):
        if not self._finished:
            self.painter.end()
            self._finished = True
        return self.image.constBits().tobytes()

    def rect(self, x0, y0, x1, y1, color):
        self._ensure_active()
        x0, y0, x1, y1 = map(int, (x0, y0, x1, y1))
        if x1 > x0 and y1 > y0:
            self.painter.fillRect(
                x0, y0, x1 - x0, y1 - y0,
                self.qcolor(color)
            )

    def draw_rgba(self, x, y, width, height,
                  rgba, source_width, source_height):
        self._ensure_active()

        if width <= 0 or height <= 0:
            return

        if source_width <= 0 or source_height <= 0:
            return

        if isinstance(rgba, QImage):
            image = rgba
        else:
            raw = QByteArray(bytes(rgba))
            image = QImage(
                raw, source_width, source_height,
                source_width * 4, QImage.Format_RGBA8888
            ).copy()

        self.painter.save()
        self.painter.setOpacity(1.0)
        self.painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        self.painter.drawImage(
            QRectF(float(x), float(y), float(width), float(height)),
            image
        )
        self.painter.restore()

    def circle(self, cx, cy, radius, color):
        self._ensure_active()
        self.painter.setPen(Qt.NoPen)
        self.painter.setBrush(self.qcolor(color))
        self.painter.drawEllipse(
            QPointF(float(cx), float(cy)),
            float(radius), float(radius)
        )

    def circle_outline(self, cx, cy, radius, color, thickness=2):
        self._ensure_active()
        pen = QPen(self.qcolor(color), max(1, float(thickness)))
        pen.setJoinStyle(Qt.RoundJoin)
        self.painter.setPen(pen)
        self.painter.setBrush(Qt.NoBrush)
        radius = max(1.0, float(radius))
        self.painter.drawEllipse(
            QPointF(float(cx), float(cy)), radius, radius
        )

    def rounded_rect(self, x0, y0, x1, y1, radius, color):
        self._ensure_active()
        width = float(x1 - x0)
        height = float(y1 - y0)

        if width <= 0 or height <= 0:
            return

        self.painter.setPen(Qt.NoPen)
        self.painter.setBrush(self.qcolor(color))
        self.painter.drawRoundedRect(
            QRectF(float(x0), float(y0), width, height),
            max(0.0, float(radius)),
            max(0.0, float(radius))
        )

    def border(self, x0, y0, x1, y1, color, thickness=2, radius=10):
        self.rounded_outline(
            x0, y0, x1, y1, radius, color, thickness
        )

    def rounded_outline(self, x0, y0, x1, y1,
                        radius, color, thickness=2):
        self._ensure_active()
        pen = QPen(self.qcolor(color), max(1, float(thickness)))
        pen.setJoinStyle(Qt.RoundJoin)
        self.painter.setPen(pen)
        self.painter.setBrush(Qt.NoBrush)
        self.painter.drawRoundedRect(
            QRectF(float(x0), float(y0),
                   float(x1 - x0), float(y1 - y0)),
            max(0.0, float(radius)),
            max(0.0, float(radius))
        )

    def line(self, x0, y0, x1, y1, color, thickness=1):
        self._ensure_active()
        pen = QPen(self.qcolor(color), max(1, float(thickness)))
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        self.painter.setPen(pen)
        self.painter.setBrush(Qt.NoBrush)
        self.painter.drawLine(
            QPointF(float(x0), float(y0)),
            QPointF(float(x1), float(y1))
        )

    def bezier(self, p0, p1, p2, p3, color, thickness=2, steps=40):
        self._ensure_active()
        path = QPainterPath(QPointF(float(p0[0]), float(p0[1])))
        path.cubicTo(
            float(p1[0]), float(p1[1]),
            float(p2[0]), float(p2[1]),
            float(p3[0]), float(p3[1])
        )
        pen = QPen(self.qcolor(color), max(1, float(thickness)))
        pen.setCapStyle(Qt.RoundCap)
        self.painter.setPen(pen)
        self.painter.setBrush(Qt.NoBrush)
        self.painter.drawPath(path)

    def polygon(self, points, color):
        self._ensure_active()
        if len(points) < 3:
            return
        poly = QPolygonF([
            QPointF(float(x), float(y)) for x, y in points
        ])
        self.painter.setPen(Qt.NoPen)
        self.painter.setBrush(self.qcolor(color))
        self.painter.drawPolygon(poly)

    def polygon_outline(self, points, color, thickness=2):
        self._ensure_active()
        if len(points) < 2:
            return
        poly = QPolygonF([
            QPointF(float(x), float(y)) for x, y in points
        ])
        pen = QPen(self.qcolor(color), max(1, float(thickness)))
        pen.setJoinStyle(Qt.RoundJoin)
        self.painter.setPen(pen)
        self.painter.setBrush(Qt.NoBrush)
        self.painter.drawPolygon(poly)

    def draw_text(self, x, y, value, size=24,
                  color=TEXT, font="Segoe UI", bold=False):
        self._ensure_active()
        qfont = GDITextRenderer.make_font(size, font, bold)
        metrics = QFontMetricsF(qfont)
        self.painter.setFont(qfont)
        self.painter.setPen(self.qcolor(color))
        self.painter.drawText(
            QPointF(float(x), float(y) + metrics.ascent()),
            str(value)
        )

    def text_size(self, x, y, value, size=24,
                  color=TEXT, font="Segoe UI", bold=False):
        TEXT_RENDERER.draw(self, x, y, value, size, color, font, bold)

    def measure_text(self, value, size=24, font="Segoe UI", bold=False):
        return TEXT_RENDERER.measure(str(value), size, font, bold)

    def text_box(self, x, y, width, height, value,
                 size=26, color=TEXT, font="Segoe UI",
                 bold=False, align="center", valign="center",
                 padding=10, min_size=12):
        value = str(value)
        available_width = max(1, width - padding * 2)
        available_height = max(1, height - padding * 2)
        current = int(size)

        while current > min_size:
            tw, th = self.measure_text(value, current, font, bold)
            if tw <= available_width and th <= available_height:
                break
            current -= 1

        tw, th = self.measure_text(value, current, font, bold)

        if align == "left":
            tx = x + padding
        elif align == "right":
            tx = x + width - padding - tw
        else:
            tx = x + (width - tw) // 2

        if valign == "top":
            ty = y + padding
        elif valign == "bottom":
            ty = y + height - padding - th
        else:
            ty = y + (height - th) // 2

        self.text_size(tx, ty, value, current, color, font, bold)
        return current

    def centered(self, y, value, size=42, color=TEXT, bold=False):
        tw, _ = self.measure_text(str(value), size, "Segoe UI", bold)
        self.text_size(
            (W - tw) // 2, y, value, size, color, "Segoe UI", bold
        )

    def save_png(self, filename):
        if not self._finished:
            self.painter.end()
            self._finished = True
        self.image.save(filename, "PNG")


def rounded_border(c, x0, y0, x1, y1,
                   color=BORDER, thickness=2, radius=10):
    c.rounded_outline(x0, y0, x1, y1, radius, color, thickness)


def outline(c, x, y, w, h, color=BORDER, thickness=2, radius=10):
    rounded_border(c, x, y, x + w, y + h, color, thickness, radius)


def draw_button(c, x, y, w, h, label,
                color=BLUE, text_color=WHITE, font_size=26):
    c.rounded_rect(
        x, y, x + w, y + h, min(13, h // 3), color
    )
    c.text_box(
        x + 3, y + 2, w - 6, h - 4,
        label, font_size, text_color,
        bold=True, padding=7, min_size=13
    )


def draw_outline_button(c, x, y, w, h, label, font_size=23):
    c.rounded_rect(
        x, y, x + w, y + h, min(13, h // 3), WHITE
    )
    outline(c, x, y, w, h, BORDER, 2, min(13, h // 3))
    c.text_box(
        x + 2, y + 2, w - 4, h - 4,
        label, font_size, MUTED, padding=6, min_size=12
    )


def draw_window_controls(c, right, top,
                         button_w=36, button_h=34, gap=3):
    y0 = int(top)
    x_close = int(right - button_w)
    x_max = int(x_close - gap - button_w)
    x_min = int(x_max - gap - button_w)

    c.rounded_rect(x_min, y0, x_min + button_w, y0 + button_h, 5, (58, 68, 87))
    c.rounded_rect(x_max, y0, x_max + button_w, y0 + button_h, 5, (58, 68, 87))
    c.rounded_rect(x_close, y0, x_close + button_w, y0 + button_h, 5, (190, 55, 62))

    icon = (245, 248, 252)
    cy = y0 + button_h // 2

    cx = x_min + button_w // 2
    c.line(cx - 7, cy + 6, cx + 7, cy + 6, icon, 2)

    left = x_max + button_w // 2 - 7
    upper = cy - 7
    c.rounded_outline(left, upper, left + 14, upper + 14, 1, icon, 2)

    cx = x_close + button_w // 2
    c.line(cx - 6, cy - 6, cx + 6, cy + 6, WHITE, 2)
    c.line(cx + 6, cy - 6, cx - 6, cy + 6, WHITE, 2)


_QT_APP = None
_SVG_CACHE = {}
_SVG_RENDERERS = {}


def initialize_svg_assets():
    global _QT_APP

    _QT_APP = QGuiApplication.instance() or QGuiApplication([])

    assets = {
        "xiaozhi_me_icon.svg": XIAOZHI_SVG,
        "mouse.svg": CURSOR_SVG,
    }

    for filename, svg_data in assets.items():
        external_path = os.path.join(SCRIPT_DIR, filename)

        if filename == "mouse.svg":
            renderer = QSvgRenderer(QByteArray(svg_data.encode("utf-8")))
            source = "built-in opaque cursor SVG (external mouse.svg ignored)"
        elif os.path.isfile(external_path):
            renderer = QSvgRenderer(external_path)
            source = external_path
        else:
            renderer = QSvgRenderer(QByteArray(svg_data.encode("utf-8")))
            source = "built-in SVG"

        if not renderer.isValid():
            raise RuntimeError(f"Invalid SVG asset: {filename}")

        _SVG_RENDERERS[filename] = renderer
        print(f"[SVG] Loaded {filename} from {source}")


def draw_svg_asset(canvas, filename, x, y, width, height):
    renderer = _SVG_RENDERERS.get(filename)
    if renderer is None:
        raise RuntimeError(f"SVG asset has not been loaded: {filename}")

    width = int(width)
    height = int(height)

    if width <= 0 or height <= 0:
        return

    key = (filename, width, height)
    raster = _SVG_CACHE.get(key)

    if raster is None:
        image = QImage(width, height, QImage.Format_RGBA8888)
        image.fill(0)
        painter = QPainter(image)
        renderer.render(painter, QRectF(0, 0, width, height))
        painter.end()
        raster = image.copy()
        _SVG_CACHE[key] = raster

    canvas.draw_rgba(x, y, width, height, raster, width, height)


def draw_neutral_face(c, x, y, width=320, height=320):
    """Draw the supplied neutral face asset."""
    path = os.path.join(SCRIPT_DIR, "01_neutral.png")

    if not os.path.isfile(path):
        return

    image = QImage(path)

    if image.isNull():
        return

    image = image.convertToFormat(QImage.Format_RGBA8888)
    c.draw_rgba(x, y, width, height, image, image.width(), image.height())


def draw_robot(c, x, y, size=1.0):
    side = max(1, int(112 * size))
    draw_svg_asset(
        c, "xiaozhi_me_icon.svg",
        int(x - 5 * size), int(y - 8 * size),
        side, side
    )


def draw_cursor(c, x, y, clicking=False):
    draw_svg_asset(c, "mouse.svg", int(x), int(y), 52, 58)

    if clicking:
        c.circle_outline(
            int(x + 4), int(y + 3),
            11, (25, 145, 245), 3
        )


def smooth(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def ease_in_out(t):
    t = max(0.0, min(1.0, t))
    return 0.5 - 0.5 * math.cos(math.pi * t)


def move_mouse(t, start, end, p0, p1):
    if t <= start:
        return p0
    if t >= end:
        return p1

    q = ease_in_out((t - start) / (end - start))
    return (
        round(p0[0] + (p1[0] - p0[0]) * q),
        round(p0[1] + (p1[1] - p0[1]) * q)
    )


def draw_caption(c, label):
    x, y, w, h = 180, 865, 1560, 72
    c.rounded_rect(x, y, x + w, y + h, 16, (26, 34, 49))
    c.text_box(
        x + 15, y + 5, w - 30, h - 10,
        label, 28, WHITE, bold=True, padding=8, min_size=17
    )


CODE_PAGES = [
    [
        "# XIAOZHI PYTHON EMO - REAL CONNECTION CODE",
        "from pathlib import Path", "import json", "import time", "import uuid",
        "import random", "import requests", "import websocket", "",
        'OTA_URL = "https://api.tenclass.net/xiaozhi/ota/"',
        'CONFIG_FILE = Path(__file__).resolve().parent / "xiaozhi_device.json"',
        'APP_VERSION = "2.2.2"', 'DEVICE_NAME = "Xiaozhi Python EMO"', "",
        "def save_identity(data):",
        "    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)",
        '    temp_file = CONFIG_FILE.with_suffix(".tmp")',
        '    with open(temp_file, "w", encoding="utf-8") as f:',
        "        json.dump(data, f, indent=4)",
        "    temp_file.replace(CONFIG_FILE)",
    ],
    [
        "def load_identity():", "    if CONFIG_FILE.exists():", "        try:",
        '            with open(CONFIG_FILE, "r", encoding="utf-8") as f:',
        "                data = json.load(f)",
        '            if (isinstance(data, dict) and data.get("device_id")',
        '                    and data.get("client_id")):',
        "                return data",
        "            if not isinstance(data, dict):", "                data = {}",
        "        except Exception as e:",
        '            print("[IDENTITY] Configuration error:", e)', "            data = {}",
        "    else:", "        data = {}",
        '    if not data.get("device_id"):',
        "        mac = [0x02] + [random.randint(0, 255) for _ in range(5)]",
        '        data["device_id"] = ":".join(f"{x:02x}" for x in mac)',
        '    if not data.get("client_id"):',
        '        data["client_id"] = str(uuid.uuid4())',
        "    save_identity(data)", "    return data",
    ],
    [
        "identity = load_identity()", 'DEVICE_ID = identity["device_id"]',
        'CLIENT_ID = identity["client_id"]', "", "def ota_headers():", "    return {",
        '        "Device-Id": DEVICE_ID,', '        "Client-Id": CLIENT_ID,',
        '        "User-Agent": f"xiaozhi-python/{APP_VERSION}",',
        '        "Accept-Language": "en-US",', '        "Activation-Version": "1",',
        '        "Content-Type": "application/json"', "    }", "",
        "def create_ota_payload():", "    return {", '        "version": 2,',
        '        "language": "en-US",', '        "flash_size": 16777216,',
        '        "minimum_free_heap_size": "65536",', '        "mac_address": DEVICE_ID,',
        '        "uuid": CLIENT_ID,', '        "chip_model_name": "esp32",',
    ],
    [
        '        "chip_info": {', '            "model": 0, "cores": 2,',
        '            "revision": 1, "features": 0', "        },",
        '        "application": {', '            "name": "xiaozhi",',
        '            "version": APP_VERSION,',
        '            "compile_time": "Nov 25 2026T00:00:00Z",',
        '            "idf_version": "python-virtual-device",',
        '            "elf_sha256": ""', "        },", '        "board": {',
        '            "type": "xiaozhi-python",', '            "name": DEVICE_NAME,',
        '            "manufacturer": "Python"', "        },",
        '        "protocol": {"features": {', '            "mcp": True, "aec": False,',
        '            "udp_probe": False, "glyph_push": False', "        }}", "    }", "",
        "def request_ota():", '    print("[OTA] Requesting configuration...")',
        "    response = requests.post(", "        OTA_URL, headers=ota_headers(),",
        "        json=create_ota_payload(), timeout=30", "    )",
        "    response.raise_for_status()", "    return response.json()",
    ],
    [
        "def activate_device(activation):", '    code = activation.get("code")',
        "    if not code:", '        raise RuntimeError("Activation code missing.")', "",
        '    print("Activation code:", code)', '    print("Open https://xiaozhi.me/")',
        '    print("Register this device using the code.")', "",
        '    activate_url = OTA_URL.rstrip("/") + "/activate"',
        "    for attempt in range(200):", "        try:", "            response = requests.post(",
        "                activate_url,", "                headers=ota_headers(),",
        "                json={}, timeout=(5, 12)", "            )",
        "            if response.status_code == 200:",
        '                print("[ACTIVATION] Device activated.")', "                return True",
        "            elif response.status_code == 202:",
        '                print(f"[ACTIVATION] Waiting {attempt + 1}/200")',
        "        except requests.RequestException as e:",
        '            print("[ACTIVATION] Network retry:", str(e))',
        "        time.sleep(3)", '    raise TimeoutError("Device activation timed out.")',
    ],
    [
        "def get_connection_config():", "    data = request_ota()",
        '    activation = data.get("activation")', "    if activation:",
        "        activate_device(activation)", "        data = request_ota()",
        '    config = data.get("websocket")',
        '    if not config:', '        raise RuntimeError("WebSocket configuration missing.")',
        '    url = config.get("url")', '    token = config.get("token")',
        '    if not url or not token:', '        raise RuntimeError("WebSocket URL/token missing.")',
        '    if not token.startswith("Bearer "):', '        token = "Bearer " + token',
        '    version = int(config.get("version", 1))',
        "    return url, token, version", "",
        "def connect_websocket(url, token, protocol_version):", "    headers = [",
        '        "Authorization: " + token,', '        "Device-Id: " + DEVICE_ID,',
        '        "Client-Id: " + CLIENT_ID,',
        '        "Protocol-Version: " + str(protocol_version)', "    ]",
    ],
    [
        "    new_ws = websocket.create_connection(",
        "        url, header=headers, timeout=10,",
        "        enable_multithread=True", "    )", "    new_ws.settimeout(1)", "",
        "    hello = {", '        "type": "hello",', '        "version": protocol_version,',
        '        "transport": "websocket",',
        '        "features": {"mcp": True, "aec": False},', '        "audio_params": {',
        '            "format": "opus",', '            "sample_rate": 16000,',
        '            "channels": 1,', '            "frame_duration": 20', "        }", "    }",
        "", "    new_ws.send(json.dumps(hello))", "    deadline = time.time() + 25",
        "    while time.time() < deadline:", "        message = new_ws.recv()",
        '        if isinstance(message, str):',
    ],
    [
        "            data = json.loads(message)", '            if data.get("type") == "hello":',
        '                if data.get("transport") != "websocket":',
        '                    raise RuntimeError("Unexpected transport")',
        '                session_id = data.get("session_id")',
        '                params = data.get("audio_params", {})',
        '                server_audio_rate = int(params.get("sample_rate", 24000))',
        "                connected.set()", '                print("[WS] Session:", session_id)',
        '                print("[WS] Audio rate:", server_audio_rate)', "                return", "",
        '    raise TimeoutError("WebSocket hello timeout.")', "",
        "# Real URL, token and activation code come from OTA.",
        "# No six-digit value is hard-coded.",
    ],
]

MAIN_SOURCE_FILE = os.path.join(SCRIPT_DIR, "main.py")

if os.path.isfile(MAIN_SOURCE_FILE):
    with open(MAIN_SOURCE_FILE, "r", encoding="utf-8-sig") as source_file:
        ALL_CODE_LINES = source_file.read().splitlines()[:115]
else:
    ALL_CODE_LINES = [
        line for page in CODE_PAGES for line in page
    ]


def draw_intro(c, t=0.0):
    c.rect(0, 0, W, H, (17, 24, 42))
    c.circle(960, 350, 190, (28, 52, 100))

    face_bob = math.sin(t * 1.7) * 4.0
    face_breath = 1.0 + 0.006 * math.sin(t * 1.1)
    face_size = int(320 * face_breath)
    face_x = int(960 - face_size / 2)
    face_y = int(105 + face_bob)

    draw_neutral_face(c, face_x, face_y, face_size, face_size)

    c.centered(475, "XiaoZhi Python Client", 82, WHITE, True)
    c.centered(595, "INSTALLATION AND DEVICE SETUP", 38, (160, 190, 240), True)
    c.centered(690, "PYTHON PACKAGES  -  RUN MAIN.PY  -  DEVICE ACTIVATION", 27, WHITE)

    draw_caption(c, "REAL XIAOZHI CONNECTION TUTORIAL")


def draw_code_editor(c, t):
    c.rect(0, 0, W, H, (22, 28, 42))
    c.rounded_rect(100, 75, 1820, 850, 18, (29, 36, 53))
    c.rounded_rect(100, 75, 1820, 155, 18, (44, 53, 73))
    c.rect(100, 130, 1820, 155, (44, 53, 73))

    for px, col in [(135, RED), (165, YELLOW), (195, GREEN)]:
        c.circle(px, 112, 9, col)

    c.text_size(240, 95, "main.py - XIAOZHI PYTHON EMO", 30, WHITE, bold=True)

    c.rounded_rect(1510, 91, 1658, 139, 9, (34, 157, 88))
    c.polygon([(1528, 103), (1528, 127), (1548, 115)], WHITE)
    c.text_size(1555, 101, "Run", 23, WHITE, bold=True)

    draw_window_controls(c, right=1810, top=88, button_w=32, button_h=34, gap=2)

    c.rounded_rect(110, 155, 1810, 815, 9, (17, 22, 34))

    progress = max(0.0, min(1.0, (t - 7.0) / 13.2))
    scroll = ease_in_out(progress) * max(0, len(ALL_CODE_LINES) - 21)

    first = int(scroll)
    fraction = scroll - first
    line_h = 29
    visible = 23

    for row in range(visible):
        line_index = first + row

        if line_index >= len(ALL_CODE_LINES):
            break

        y = int(177 + row * line_h - fraction * line_h)

        if y < 158 or y > 790:
            continue

        line = ALL_CODE_LINES[line_index]

        c.text_size(
            135, y, f"{line_index + 1:03d}",
            17, (105, 120, 145), font="Consolas"
        )

        if line.lstrip().startswith("#"):
            col = (110, 165, 255)
        elif "https://" in line or "Activation" in line:
            col = (90, 220, 160)
        elif line.lstrip().startswith("def "):
            col = (105, 185, 255)
        else:
            col = (235, 240, 250)

        c.text_size(195, y, line, 20, col, font="Consolas")

    c.rounded_rect(1790, 170, 1800, 795, 5, (48, 58, 76))

    thumb_h = max(70, int(625 * 21 / max(21, len(ALL_CODE_LINES))))
    thumb_y = 170 + int((625 - thumb_h) * progress)

    c.rounded_rect(
        1790, thumb_y, 1800, thumb_y + thumb_h,
        5, (105, 145, 205)
    )

    c.rounded_rect(100, 815, 1820, 850, 10, (38, 47, 65))
    c.text_size(
        130, 822,
        "PYTHON 3.14  |  MAIN.PY  |  XIAOZHI CONNECTION",
        18, (170, 185, 205)
    )

    if 18.85 <= t <= 20.15:
        pos = move_mouse(t, 18.85, 19.75, (1405, 245), (1550, 112))
        draw_cursor(c, *pos, abs(t - 19.85) < 0.18)

    draw_caption(c, "CLICK RUN IN THE EDITOR TO EXECUTE MAIN.PY")


def draw_install_terminal(c):
    c.rect(0, 0, W, H, (18, 24, 39))
    c.rounded_rect(180, 120, 1740, 825, 18, (27, 34, 49))
    c.rounded_rect(180, 120, 1740, 185, 18, (44, 52, 70))
    c.rect(180, 160, 1740, 185, (44, 52, 70))

    for px, col in [(215, RED), (245, YELLOW), (275, GREEN)]:
        c.circle(px, 152, 8, col)

    c.text_size(
        320, 136,
        "WINDOWS POWERSHELL - INSTALL DEPENDENCIES",
        27, WHITE, bold=True
    )

    draw_window_controls(
        c, right=1725, top=132,
        button_w=36, button_h=34, gap=30
    )

    lines = [
        (r"PS C:\Users\You> py -3.14 -m pip install requests websocket-client", GREEN),
        ("    sounddevice numpy av PySide6 edge-tts", GREEN),
        ("", WHITE),
        ("Collecting packages...", WHITE),
        ("Successfully installed:", (105, 220, 160)),
        ("requests  websocket-client  sounddevice", WHITE),
        ("numpy  av  PySide6  edge-tts", WHITE),
        ("", WHITE),
        ("Installation complete. Now open main.py.", YELLOW),
    ]

    for i, (line, col) in enumerate(lines):
        c.text_size(245, 225 + i * 55, line, 27, col, font="Consolas")

    draw_caption(
        c,
        "RUN THIS COMMAND IN TERMINAL TO INSTALL THE REQUIRED PYTHON PACKAGES"
    )


def draw_terminal(c):
    c.rect(0, 0, W, H, (18, 24, 39))
    c.rounded_rect(180, 100, 1740, 830, 18, (27, 34, 49))
    c.rounded_rect(180, 100, 1740, 165, 18, (44, 52, 70))
    c.rect(180, 140, 1740, 165, (44, 52, 70))

    for px, col in [(215, RED), (245, YELLOW), (275, GREEN)]:
        c.circle(px, 132, 8, col)

    c.text_size(320, 116, "PYTHON TERMINAL - MAIN.PY", 29, WHITE, bold=True)

    draw_window_controls(
        c, right=1725, top=112,
        button_w=36, button_h=34, gap=30
    )

    lines = [
        ("> py -3.14 main.py", GREEN),
        ("", WHITE),
        ("[OTA] Requesting configuration...", WHITE),
        ("", WHITE),
        ("XIAOZHI DEVICE ACTIVATION", BLUE),
        ("", WHITE),
        ("Activation code: [REAL CODE FROM OTA]", GREEN),
        ("", WHITE),
        ("Open https://xiaozhi.me/", WHITE),
        ("Register this device using the code.", WHITE),
        ("", WHITE),
        ("Waiting for activation...", YELLOW),
    ]

    for i, (line, col) in enumerate(lines):
        c.text_size(
            245, 195 + i * 43, line, 29,
            col, font="Consolas"
        )

    draw_caption(
        c,
        "RUN MAIN.PY - COPY THE REAL CODE PRINTED IN YOUR TERMINAL"
    )


def draw_home(c):
    c.rect(0, 0, W, H, PAGE)
    c.rect(0, 0, W, 78, WHITE)
    c.rect(0, 77, W, 79, BORDER)

    draw_robot(c, 260, 16, .45)
    c.text_size(315, 28, "XiaoZhi AI", 27, BLACK, bold=True)
    c.text_size(1400, 30, "English", 21, MUTED)
    c.text_size(1555, 30, "System", 21, MUTED)

    draw_robot(c, 910, 165, 1.0)
    c.centered(345, "Bring AI agents", 88, (22, 27, 38), True)
    c.centered(465, "into the real world.", 80, BLUE, True)

    c.centered(
        590,
        "Connect your voice device, create your AI companion,",
        28, MUTED
    )
    c.centered(
        635,
        "and explore open-source hardware with XiaoZhi.",
        28, MUTED
    )

    draw_outline_button(c, 700, 710, 245, 65, "Guides & Help", 25)
    draw_outline_button(c, 965, 710, 190, 65, "GitHub", 25)
    draw_button(c, 1175, 710, 170, 65, "Console", BLUE, WHITE, 25)

    c.rect(0, 970, W, 971, BORDER)
    c.text_size(290, 995, "2026 XiaoZhi AI Control Panel", 19, MUTED)
    c.text_size(
        290, 1028,
        "AI GENERATED CONVERSATIONS ARE FOR REFERENCE ONLY.",
        17, MUTED
    )


def draw_agents(c):
    c.rect(0, 0, W, H, PAGE)
    c.rect(0, 0, W, 70, WHITE)
    c.rect(0, 69, W, 70, BORDER)

    draw_robot(c, 95, 18, .45)
    c.text_size(150, 22, "XiaoZhi Console", 27, TEXT, bold=True)

    c.rounded_rect(1050, 12, 1155, 58, 9, (235, 240, 245))
    c.text_box(1050, 12, 105, 46, "Agents", 21, TEXT, bold=True)

    c.text_size(1180, 27, "Voice Clone", 20, MUTED)
    c.text_size(1370, 27, "Knowledge Base", 20, MUTED)
    c.text_size(1610, 27, "Firmware Builder", 20, MUTED)

    c.rounded_rect(95, 105, 1825, 205, 16, WHITE)
    outline(c, 95, 105, 1730, 100, BORDER, 2, 16)

    c.rounded_rect(125, 130, 170, 175, 10, (232, 241, 255))
    c.text_box(125, 130, 45, 45, "A", 28, BLUE, bold=True)

    c.text_size(195, 118, "Agents", 33, TEXT, bold=True)
    c.text_size(195, 165, "1 agents", 17, MUTED)

    c.rounded_rect(1260, 132, 1630, 185, 9, WHITE)
    outline(c, 1260, 132, 370, 53, BORDER, 2, 9)
    c.text_box(
        1270, 132, 350, 53,
        "Search agents or devices",
        19, MUTED, align="left", padding=15
    )

    draw_button(c, 1645, 132, 150, 53, "+ Add Device", BLUE, WHITE, 19)

    c.rounded_rect(95, 235, 515, 520, 16, WHITE)
    outline(c, 95, 235, 420, 285, BORDER, 2, 16)

    c.rounded_rect(115, 255, 170, 310, 12, (249, 235, 255))
    c.text_box(115, 255, 55, 55, "I", 34, (160, 85, 230), bold=True)

    c.text_size(190, 267, "EMO", 29, BLACK, bold=True)
    c.text_size(450, 270, "...", 30, BLACK)

    c.rounded_rect(115, 330, 495, 415, 10, (248, 250, 252))
    outline(c, 115, 330, 380, 85, BORDER, 1, 10)

    c.text_size(135, 346, "Role", 17, MUTED)
    c.text_size(135, 377, "Persian", 21, TEXT)
    c.text_size(265, 346, "Model", 17, MUTED)
    c.text_size(265, 377, "Xiaozhi Lite", 19, TEXT)
    c.text_size(390, 346, "Last conv...", 17, MUTED)
    c.text_size(390, 377, "2 hours ago", 17, TEXT)

    c.rect(95, 440, 515, 442, BORDER)
    draw_outline_button(c, 115, 455, 120, 48, "Configure", 18)
    draw_outline_button(c, 250, 455, 110, 48, "History", 18)
    draw_outline_button(c, 375, 455, 120, 48, "Devices (1)", 17)

    c.rect(0, 1038, W, 1039, BORDER)
    c.text_size(100, 1050, "XiaoZhi Console", 15, MUTED)


def draw_add_device_modal(c, entered=False):
    draw_agents(c)
    c.rect(0, 0, W, H, (202, 207, 213))

    c.rounded_rect(660, 380, 1270, 735, 14, (175, 183, 192))
    c.rounded_rect(655, 365, 1265, 720, 14, WHITE)
    outline(c, 655, 365, 610, 355, (225, 230, 235), 2, 14)

    c.text_size(695, 395, "Add Device", 24, TEXT, bold=True)
    c.text_size(
        695, 440,
        "An unlinked device announces a 6-digit verification",
        19, MUTED
    )
    c.text_size(695, 470, "code after it starts or restarts.", 19, MUTED)
    c.text_size(695, 520, "Device verification code", 20, TEXT, bold=True)

    box_y = 552
    box_w = 43
    box_h = 44
    gap = 12

    for i in range(6):
        xx = 695 + i * (box_w + gap)
        c.rounded_rect(xx, box_y, xx + box_w, box_y + box_h, 9, (249, 251, 253))
        outline(
            c, xx, box_y, box_w, box_h,
            BLUE if i == 0 else BORDER, 2, 9
        )

        if entered:
            c.circle(xx + box_w // 2, box_y + box_h // 2, 4, TEXT)

    draw_outline_button(c, 1075, 625, 88, 45, "Cancel", 19)
    draw_button(
        c, 1175, 625, 70, 45,
        "Add", BLUE if entered else (135, 180, 250),
        WHITE, 19
    )


def draw_device_added(c):
    draw_agents(c)

    c.rounded_rect(1220, 225, 1780, 300, 12, (225, 249, 235))
    outline(c, 1220, 225, 560, 75, GREEN, 2, 12)

    c.circle(1265, 263, 15, GREEN)
    c.line(1257, 263, 1263, 270, WHITE, 3)
    c.line(1263, 270, 1275, 255, WHITE, 3)

    c.text_size(1300, 245, "Device activated", 27, (25, 120, 65), bold=True)

    c.rounded_rect(95, 560, 515, 720, 14, WHITE)
    outline(c, 95, 560, 420, 160, GREEN, 2, 14)

    c.text_size(130, 585, "EMO DEVICE", 28, TEXT, bold=True)
    c.text_size(130, 635, "Status: Connected", 22, GREEN)
    c.text_size(130, 675, "Binding completed", 21, MUTED)


def draw_configure(c):
    draw_agents(c)
    c.rect(0, 0, W, H, (220, 225, 231))

    c.rounded_rect(520, 70, 1400, 1010, 14, (190, 198, 208))
    c.rounded_rect(515, 60, 1395, 995, 14, WHITE)
    outline(c, 515, 60, 880, 935, BORDER, 2, 14)

    c.text_size(560, 90, "EMO - Configure", 28, TEXT, bold=True)

    c.rounded_rect(550, 140, 1355, 190, 9, (244, 247, 249))
    c.rounded_rect(558, 148, 650, 182, 6, WHITE)
    c.text_box(558, 148, 92, 34, "Role", 20, TEXT, bold=True)

    c.text_size(675, 153, "Model & Memory", 19, MUTED)
    c.text_size(900, 153, "Speaker Recognition", 19, MUTED)
    c.text_size(1190, 153, "Extensions", 19, MUTED)

    c.rect(515, 200, 1395, 900, (249, 251, 253))
    c.text_size(575, 240, "Voice Role", 25, TEXT, bold=True)

    c.rounded_rect(575, 290, 770, 350, 10, (235, 240, 245))
    c.text_size(600, 301, "Language", 17, MUTED)
    c.text_size(600, 326, "Persian", 22, TEXT)
    c.text_size(735, 310, "v", 22, MUTED)

    c.rounded_rect(790, 290, 1330, 350, 10, (235, 240, 245))
    c.text_size(815, 310, "Male Voice", 23, TEXT)
    c.text_size(1290, 310, "v", 22, MUTED)

    c.text_size(580, 390, "Role Introduction", 25, TEXT, bold=True)
    c.text_size(1170, 392, "Customize", 19, MUTED)

    c.rounded_rect(575, 430, 1330, 785, 10, WHITE)
    outline(c, 575, 430, 755, 355, BORDER, 2, 10)

    prompt = [
        "# EMO - SYSTEM PROMPT",
        "",
        "You are EMO, a ridiculously funny,",
        "chaotic, mischievous little home robot.",
        "",
        "## PERSONALITY",
        "",
        "- Extremely funny, playful and cheeky.",
        "- Act like a tiny troublemaker.",
        "- Be the user's funny best friend.",
        "- Use natural Persian when appropriate.",
        "- Keep your replies short and lively.",
    ]

    for i, line in enumerate(prompt):
        c.text_size(600, 458 + i * 25, line, 19, TEXT)

    c.rounded_rect(575, 810, 1330, 870, 10, WHITE)
    outline(c, 575, 810, 755, 60, BORDER, 2, 10)
    c.text_size(600, 827, "Voice settings", 23, TEXT)
    c.text_size(1290, 827, "v", 22, MUTED)

    draw_outline_button(c, 1110, 920, 110, 48, "Cancel", 20)
    draw_button(c, 1240, 920, 90, 48, "Save", BLUE, WHITE, 21)


def draw_final(c):
    c.rect(0, 0, W, H, (17, 25, 42))
    c.circle(960, 350, 120, GREEN)
    c.line(900, 350, 940, 390, WHITE, 12)
    c.line(940, 390, 1025, 295, WHITE, 12)

    c.centered(535, "EMO IS CONNECTED", 80, WHITE, True)
    c.centered(665, "PERSIAN VOICE CONFIGURED", 42, GREEN, True)
    c.centered(
        780,
        "XIAOZHI OTA + DEVICE BINDING COMPLETED",
        26, (180, 200, 230)
    )

    draw_caption(c, "TUTORIAL COMPLETED")


def make_frame(frame):
    t = frame / FPS
    c = Canvas()

    if t < 2:
        draw_intro(c, t)

    elif t < 7.0:
        draw_install_terminal(c)

    elif t < 20.2:
        draw_code_editor(c, t)

    elif t < 23.2:
        draw_terminal(c)

        pos = move_mouse(
            t, 20.8, 21.8,
            (900, 760), (1737 - 40, 126)
        )
        draw_cursor(c, *pos, abs(t - 22.0) < .16)

    elif t < 26.2:
        draw_home(c)

        pos = move_mouse(
            t, 23.4, 24.8,
            (1550, 780), (1250, 740)
        )
        draw_cursor(c, *pos, abs(t - 25.0) < .16)
        draw_caption(c, "OPEN XIAOZHI.ME, SIGN IN AND CLICK CONSOLE")

    elif t < 29.2:
        draw_agents(c)

        pos = move_mouse(
            t, 26.5, 27.9,
            (1200, 500), (1720, 150)
        )
        draw_cursor(c, *pos, abs(t - 28.1) < .16)
        draw_caption(c, "OPEN AGENTS AND CLICK ADD DEVICE")

    elif t < 34.2:
        draw_add_device_modal(c, entered=t >= 31.4)

        if t < 31.0:
            pos = move_mouse(t, 29.3, 30.3, (1700, 160), (720, 575))
        elif t < 32.3:
            pos = move_mouse(t, 31.1, 32.1, (720, 575), (1200, 645))
        else:
            pos = (1200, 645)

        draw_cursor(c, *pos, abs(t - 32.5) < .16)
        draw_caption(
            c,
            "ENTER THE CURRENT SIX DIGITS PRINTED BY YOUR DEVICE"
        )

    elif t < 36.2:
        draw_device_added(c)
        draw_caption(
            c,
            "WAIT UNTIL YOUR TERMINAL SHOWS DEVICE ACTIVATED"
        )

    elif t < 41.0:
        draw_configure(c)

        if t < 38.0:
            pos = move_mouse(t, 36.5, 37.5, (900, 700), (690, 325))
        elif t < 39.0:
            pos = move_mouse(t, 38.0, 38.8, (690, 325), (1060, 325))
        else:
            pos = move_mouse(t, 39.2, 40.1, (1060, 325), (1280, 945))

        draw_cursor(c, *pos, abs(t - 40.3) < .16)
        draw_caption(
            c,
            "CONFIGURE XIAOZHI - SELECT PERSIAN AND YOUR VOICE - SAVE"
        )

    else:
        draw_final(c)

    return c


def find_encoder(ffmpeg):
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True
        )
        encoders = result.stdout + result.stderr
    except Exception:
        return "libx264"

    if "h264_nvenc" in encoders:
        return "h264_nvenc"
    if "h264_qsv" in encoders:
        return "h264_qsv"
    return "libx264"


def ffmpeg_command(ffmpeg, encoder):
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-video_size", f"{W}x{H}",
        "-framerate", str(FPS),
        "-i", "-", "-an", "-c:v", encoder,
    ]

    if encoder == "h264_nvenc":
        cmd += ["-preset", "p5", "-rc", "vbr", "-cq", "19", "-b:v", "0"]
    elif encoder == "h264_qsv":
        cmd += ["-preset", "medium", "-global_quality", "21"]
    else:
        cmd += ["-preset", "veryfast", "-crf", "20"]

    cmd += [
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        OUTPUT_FILE
    ]
    return cmd


VOICE_NAME = "fa-IR-FaridNeural"
AUDIO_SAMPLE_RATE = 44100

PERSIAN_NARRATION = [
    (0.15, "سلام! توی این آموزش، برنامهٔ پایتون رو آماده و به شیائوژی وصل می‌کنیم."),
    (2.20, "اول ترمینال رو باز کن و دستور نصب کتابخانه‌ها رو اجرا کن."),
    (7.20, "بعد فایل مِین دات پای رو باز کن و روی ران بزن."),
    (20.30, "حالا کد فعال‌سازی رو از ترمینال بردار."),
    (23.30, "وارد سایت شیائوژی شو و مدیریت دستگاه‌ها رو باز کن."),
    (26.30, "از بخش ایجنت‌ها، افزودن دستگاه رو بزن."),
    (29.35, "کد شش‌رقمی رو وارد کن و افزودن رو بزن."),
    (34.30, "بعد از فعال‌سازی، تنظیمات دستگاه رو باز کن."),
    (36.30, "زبان فارسی و صدای موردنظرت رو انتخاب کن و ذخیره رو بزن."),
    (41.10, "عالیه! اتصال آمادهٔ استفاده است."),
]

CLICK_TIMES = [19.85, 22.00, 25.00, 28.10, 32.50, 40.30]


def create_click_track(filename):
    total_frames = int(DURATION * AUDIO_SAMPLE_RATE)
    audio = [0.0] * total_frames
    click_length = int(0.055 * AUDIO_SAMPLE_RATE)

    for click_time in CLICK_TIMES:
        start = int(click_time * AUDIO_SAMPLE_RATE)

        for i in range(click_length):
            index = start + i
            if index >= total_frames:
                break

            t = i / AUDIO_SAMPLE_RATE
            envelope = math.exp(-75.0 * t)
            sample = (
                0.42 * math.sin(2.0 * math.pi * 1550.0 * t)
                + 0.22 * math.sin(2.0 * math.pi * 2350.0 * t)
            ) * envelope
            audio[index] += sample

    with wave.open(filename, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(AUDIO_SAMPLE_RATE)

        frames = bytearray()

        for sample in audio:
            value = max(-1.0, min(1.0, sample))
            packed = struct.pack("<h", int(value * 32767))
            frames.extend(packed)
            frames.extend(packed)

        out.writeframes(frames)


def find_ffprobe(ffmpeg):
    candidate = shutil.which("ffprobe")
    if candidate:
        return candidate

    ffmpeg_dir = os.path.dirname(os.path.abspath(ffmpeg))

    for filename in ("ffprobe.exe", "ffprobe"):
        candidate = os.path.join(ffmpeg_dir, filename)
        if os.path.isfile(candidate):
            return candidate

    raise RuntimeError(
        "ffprobe was not found. Install the full FFmpeg package and add "
        "its bin folder to PATH (ffmpeg.exe and ffprobe.exe must both exist)."
    )


def get_audio_duration(ffprobe, audio_file):
    result = subprocess.run(
        [
            ffprobe, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            audio_file,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Could not read the generated voice duration:\n"
            + (result.stderr or result.stdout or audio_file)
        )

    try:
        duration = float(result.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError(
            f"ffprobe returned an invalid duration for: {audio_file}"
        )

    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError(f"Invalid audio duration for: {audio_file}")

    return duration


def schedule_voice_segments(requested_starts, durations,
                            speed_factor=1.0, gap=0.12):
    schedule = []
    previous_end = 0.0

    for index, (requested_start, original_duration) in enumerate(
        zip(requested_starts, durations)
    ):
        actual_start = max(
            float(requested_start),
            previous_end + (gap if index else 0.0)
        )

        actual_duration = float(original_duration) / speed_factor
        actual_end = actual_start + actual_duration
        schedule.append((actual_start, actual_end))
        previous_end = actual_end

    return schedule


def create_persian_audio(ffmpeg):
    print("\n[Audio] Preparing Persian narration and click effects...")
    ffprobe = find_ffprobe(ffmpeg)

    with tempfile.TemporaryDirectory(prefix="xiaozhi_audio_") as temp_dir:
        click_file = os.path.join(temp_dir, "ui_clicks.wav")
        create_click_track(click_file)

        voice_files = []
        requested_starts = []
        durations = []

        for index, (start_time, spoken_text) in enumerate(PERSIAN_NARRATION):
            voice_file = os.path.join(temp_dir, f"voice_{index:02d}.mp3")

            command = [
                sys.executable, "-m", "edge_tts",
                "--voice", VOICE_NAME,
                "--rate", "+12%",
                "--text", spoken_text,
                "--write-media", voice_file,
            ]

            print(
                f"[TTS] Creating Persian segment "
                f"{index + 1}/{len(PERSIAN_NARRATION)}..."
            )

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )

            if result.returncode != 0 or not os.path.isfile(voice_file):
                details = (
                    result.stderr or result.stdout or "Unknown Edge TTS error"
                ).strip()

                raise RuntimeError(
                    "Persian voice generation failed. Install Edge TTS with:\n"
                    "py -3.14 -m pip install edge-tts\n\n"
                    + details
                )

            voice_files.append(voice_file)
            requested_starts.append(float(start_time))
            durations.append(get_audio_duration(ffprobe, voice_file))

        speed_factor = 1.0
        voice_schedule = schedule_voice_segments(
            requested_starts, durations, speed_factor
        )

        final_end = voice_schedule[-1][1] if voice_schedule else 0.0
        safe_end = DURATION - 0.02

        if final_end > safe_end:
            low, high = 1.0, 2.0

            fastest_schedule = schedule_voice_segments(
                requested_starts, durations, high
            )

            if fastest_schedule[-1][1] > safe_end:
                fastest_end = fastest_schedule[-1][1]
                raise RuntimeError(
                    "The Persian narration is still too long for the "
                    f"{DURATION}-second video. Even at 2x speed it would "
                    f"finish at {fastest_end:.2f}s. Shorten the sentences "
                    "in PERSIAN_NARRATION or increase DURATION."
                )

            for _ in range(32):
                middle = (low + high) / 2.0
                candidate = schedule_voice_segments(
                    requested_starts, durations, middle
                )

                if candidate[-1][1] <= safe_end:
                    high = middle
                else:
                    low = middle

            speed_factor = high
            voice_schedule = schedule_voice_segments(
                requested_starts, durations, speed_factor
            )

            print(
                f"[Audio] Narration needs to fit the video; "
                f"using {speed_factor:.3f}x playback speed."
            )

        print("[Audio] Voice timing (no overlapping speech):")

        for index, ((actual_start, actual_end), duration) in enumerate(
            zip(voice_schedule, durations)
        ):
            print(
                f"  Segment {index + 1}: "
                f"{actual_start:.2f}s - {actual_end:.2f}s "
                f"(original {duration:.2f}s)"
            )

        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", OUTPUT_FILE
        ]

        for voice_file in voice_files:
            command += ["-i", voice_file]

        command += ["-i", click_file]

        filters = []
        mix_labels = []

        for index, (actual_start, _) in enumerate(voice_schedule):
            delay_ms = int(round(actual_start * 1000))
            label = f"v{index}"

            filters.append(
                f"[{index + 1}:a]"
                f"atempo={speed_factor:.8f},"
                f"adelay={delay_ms}|{delay_ms},"
                f"volume=1.0[{label}]"
            )
            mix_labels.append(f"[{label}]")

        click_input_index = len(voice_files) + 1

        filters.append(
            f"[{click_input_index}:a]"
            f"volume=0.52,atrim=duration={DURATION}[clicks]"
        )
        mix_labels.append("[clicks]")

        filters.append(
            "".join(mix_labels)
            + f"amix=inputs={len(mix_labels)}:duration=longest:"
              f"dropout_transition=0,"
              f"alimiter=limit=0.96,"
              f"atrim=duration={DURATION}[aout]"
        )

        final_file = os.path.join(
            temp_dir, "xiaozhi_tutorial_with_audio.mp4"
        )

        command += [
            "-filter_complex", ";".join(filters),
            "-map", "0:v:0", "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-t", str(DURATION),
            "-movflags", "+faststart",
            final_file,
        ]

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        if result.returncode != 0 or not os.path.isfile(final_file):
            raise RuntimeError(
                "FFmpeg audio mixing failed:\n"
                + (result.stderr or result.stdout or "Unknown FFmpeg error")
            )

        os.replace(final_file, OUTPUT_FILE)

    print(f"[Audio] Single Persian male voice: {VOICE_NAME}")
    print("[Audio] Narration overlap: prevented")
    print("[Audio] Synchronized mouse clicks: added")


def main():
    print("=" * 64)
    print("XIAOZHI EMO - FAST DIRECT MP4 RENDERER")
    print("=" * 64)

    print(
        f"Resolution: {W}x{H} | "
        f"FPS: {FPS} | "
        f"Duration: {DURATION}s"
    )

    print(f"Frames: {TOTAL_FRAMES}")
    print("Output: one MP4 file")
    print("PNG frame folder: disabled")
    print("Renderer: Qt QPainter")
    print("Encoder: hardware when available")
    print("=" * 64)

    ffmpeg = shutil.which("ffmpeg")

    if not ffmpeg:
        raise SystemExit(
            "FFmpeg was not found.\n"
            "Install FFmpeg and add its bin folder to PATH.\n"
            "Test with: ffmpeg -version"
        )

    initialize_svg_assets()
    encoder = find_encoder(ffmpeg)

    print(f"[FFmpeg] {ffmpeg}")
    print(f"[Encoder] {encoder}")
    print(f"[Output] {OUTPUT_FILE}")

    started = time.time()
    stderr_file = tempfile.TemporaryFile()
    process = None

    try:
        process = subprocess.Popen(
            ffmpeg_command(ffmpeg, encoder),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
            bufsize=1024 * 1024
        )

        for frame in range(TOTAL_FRAMES):
            canvas = make_frame(frame)
            frame_bytes = canvas.pixels
            process.stdin.write(frame_bytes)

            if frame % max(1, FPS) == 0 or frame == TOTAL_FRAMES - 1:
                percent = int((frame + 1) * 100 / TOTAL_FRAMES)
                elapsed = time.time() - started

                print(
                    f"\rRendering + encoding: "
                    f"{percent:3d}% "
                    f"({frame + 1}/{TOTAL_FRAMES}) "
                    f"| {elapsed:.1f}s",
                    end="",
                    flush=True
                )

        process.stdin.close()
        return_code = process.wait()

        if return_code != 0:
            stderr_file.seek(0)
            error_text = stderr_file.read().decode(
                "utf-8", errors="replace"
            )
            raise RuntimeError(
                f"FFmpeg failed (code {return_code}):\n"
                f"{error_text}"
            )

        create_persian_audio(ffmpeg)

        print("\n\nMP4 created successfully (with Persian voice + clicks):")
        print(os.path.abspath(OUTPUT_FILE))
        print("Elapsed:", round(time.time() - started, 2), "seconds")

    except BrokenPipeError:
        if process and process.poll() is None:
            process.terminate()

        stderr_file.seek(0)
        error_text = stderr_file.read().decode(
            "utf-8", errors="replace"
        )

        raise RuntimeError(
            "FFmpeg closed its input unexpectedly:\n" + error_text
        )

    finally:
        if process and process.stdin and not process.stdin.closed:
            process.stdin.close()

        if process and process.poll() is None:
            process.terminate()
            process.wait()

        stderr_file.close()
        TEXT_RENDERER.close()


if __name__ == "__main__":
    main()