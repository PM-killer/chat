import sys
import os
import json
import time
import uuid
import queue
import random
import threading
import traceback
import math
from pathlib import Path
from fractions import Fraction

import requests
import websocket
import sounddevice as sd
import numpy as np
import av

from PySide6.QtCore import Qt, QTimer, QObject, Signal, QPointF, QRectF
from PySide6.QtGui import QPainter, QColor, QPen, QPixmap, QFont
from PySide6.QtWidgets import QApplication, QWidget, QLineEdit


# ============================================================
# CONFIGURATION
# ============================================================

OTA_URL = "https://api.tenclass.net/xiaozhi/ota/"

CONFIG_FILE = Path(__file__).resolve().parent / "xiaozhi_device.json"

APP_VERSION = "2.3.0"
DEVICE_NAME = "Xiaozhi Python EMO"

INPUT_RATE = 16000
INPUT_CHANNELS = 1

FRAME_DURATION_MS = 20
FRAME_SAMPLES = INPUT_RATE * FRAME_DURATION_MS // 1000

OPUS_BITRATE = 32000
ECHO_TAIL_SECONDS = 0.55

# How long the face keeps the last emotion after speech ends
RETURN_TO_NEUTRAL_MS = 3000

# Dance: one pose per beat, repeated. Each pose is
# (L HIP, R HIP, L ANKLE, R ANKLE) in degrees, 90 = centered.
#   both ankles equal (120,120 / 50,50)  -> the body goes up and down
#   ankles different  (45,135 / 135,45)  -> the body rocks side to side
DANCE_BEAT = 0.4        # seconds per pose
DANCE_STEPS = [
    (90,  90,  120, 120),   # up on tiptoe
    (90,  90,  50,  50),    # down
    (90,  90,  120, 120),
    (90,  90,  50,  50),
    (105, 75,  45,  135),   # lean one way
    (75,  105, 135, 45),    # lean the other way
    (105, 75,  45,  135),
    (75,  105, 135, 45),
]

# The app moves the body by itself when nobody is talking
AUTONOMOUS_LIFE = True
IDLE_ACTION_MIN = 6        # seconds of quiet before the next idle action
IDLE_ACTION_MAX = 14

# Every so often the app nudges the cloud AI so it decides what the
# body does by itself (it will usually say one short sentence too).
AI_IDLE_POKE = True
AI_IDLE_POKE_RANGE = (70, 160)    # seconds between nudges
IDLE_POKE_TEXT = (
    "هیچ‌کس باهات حرف نمی‌زنه. خودت با ابزارهای بدنت یه کار بامزه بکن "
    "و فقط یه جمله‌ی خیلی کوتاه و بامزه بگو."
)

MIC_QUEUE = queue.Queue(maxsize=100)
PLAY_QUEUE = queue.Queue(maxsize=150)

running = threading.Event()
recording = threading.Event()
connected = threading.Event()

assistant_speaking = threading.Event()
speaker_playing = threading.Event()
tts_audio_finished = threading.Event()
resume_listening = threading.Event()

ws = None
ws_lock = threading.RLock()

session_id = None

server_audio_rate = 24000
speaker_rate = 48000

encoder = None
decoder = None
resampler = None

audio_lock = threading.RLock()
echo_lock = threading.Lock()
manual_listen_lock = threading.RLock()

speaker_pending = None
speaker_pending_offset = 0

mic_block_until = 0.0
last_audio_packet_time = 0.0

# True once the server sent an emotion for the current reply
emotion_received_this_turn = False

# Last time anybody talked (user or EMO)
last_activity_time = time.monotonic()


def touch_activity():
    global last_activity_time
    last_activity_time = time.monotonic()


# ============================================================
# GUI SIGNALS
# ============================================================

class EMOBridge(QObject):
    speaking = Signal(bool)
    connection = Signal(str)
    transcript = Signal(str)
    log = Signal(str)
    muted = Signal(bool)
    emotion = Signal(str)
    movement = Signal(str)      # walk / away / come / stop / turn
    servo = Signal(str, float, float)   # servo name, angle, hold seconds
    activity = Signal()                 # the user spoke


bridge = EMOBridge()


# ============================================================
# DEVICE IDENTITY
# ============================================================

def save_identity(data):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)

    temp_file = CONFIG_FILE.with_suffix(".tmp")

    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)

    temp_file.replace(CONFIG_FILE)


def load_identity():
    data = {}

    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

        except Exception as e:
            print("[IDENTITY] Error:", e)

    if not isinstance(data, dict):
        data = {}

    if not data.get("device_id"):
        mac = [
            0x02,
            random.randint(0, 255),
            random.randint(0, 255),
            random.randint(0, 255),
            random.randint(0, 255),
            random.randint(0, 255)
        ]

        data["device_id"] = ":".join(f"{x:02x}" for x in mac)

    if not data.get("client_id"):
        data["client_id"] = str(uuid.uuid4())

    save_identity(data)
    return data


identity = load_identity()

DEVICE_ID = identity["device_id"]
CLIENT_ID = identity["client_id"]


# ============================================================
# AUDIO QUEUES
# ============================================================

def clear_queue(target):
    while True:
        try:
            target.get_nowait()
        except queue.Empty:
            break


def clear_mic_queue():
    clear_queue(MIC_QUEUE)


def playback_is_pending():
    with audio_lock:
        return speaker_pending is not None or not PLAY_QUEUE.empty()


def clear_play_queue():
    global speaker_pending, speaker_pending_offset

    clear_queue(PLAY_QUEUE)

    with audio_lock:
        speaker_pending = None
        speaker_pending_offset = 0

    speaker_playing.clear()


# ============================================================
# HALF DUPLEX / ECHO GUARD
# ============================================================

def microphone_is_blocked():
    if assistant_speaking.is_set() or speaker_playing.is_set():
        return True

    with echo_lock:
        return time.monotonic() < mic_block_until


def begin_assistant_speech():
    global emotion_received_this_turn

    resume_listening.clear()
    emotion_received_this_turn = False

    stop_realtime(send_stop=True)

    assistant_speaking.set()
    tts_audio_finished.clear()

    clear_mic_queue()

    bridge.speaking.emit(True)

    print("[HALF DUPLEX] Microphone paused.")


def end_assistant_speech():
    global mic_block_until

    assistant_speaking.clear()

    with echo_lock:
        mic_block_until = max(
            mic_block_until,
            time.monotonic() + ECHO_TAIL_SECONDS
        )

    resume_listening.set()

    print("[HALF DUPLEX] Waiting for playback to finish.")


def complete_face_after_audio():
    if not tts_audio_finished.is_set():
        return

    if speaker_playing.is_set() or playback_is_pending():
        return

    tts_audio_finished.clear()

    bridge.speaking.emit(False)

    print("[AUDIO] Playback finished.")


def reset_audio_state():
    global mic_block_until

    assistant_speaking.clear()
    speaker_playing.clear()
    resume_listening.clear()
    tts_audio_finished.clear()

    with echo_lock:
        mic_block_until = 0.0

    clear_mic_queue()
    clear_play_queue()

    bridge.speaking.emit(False)


def listen_resume_worker():
    while running.is_set():

        if not resume_listening.wait(timeout=0.1):
            continue

        while running.is_set() and resume_listening.is_set():

            if not connected.is_set():
                break

            if assistant_speaking.is_set():
                break

            if recording.is_set():
                resume_listening.clear()
                break

            if speaker_playing.is_set() or playback_is_pending():
                time.sleep(0.04)
                continue

            with echo_lock:
                remaining = mic_block_until - time.monotonic()

            if remaining > 0:
                time.sleep(min(remaining, 0.08))
                continue

            if (
                resume_listening.is_set()
                and connected.is_set()
                and running.is_set()
            ):
                start_realtime()
                resume_listening.clear()

            break


# ============================================================
# OTA
# ============================================================

def ota_headers():
    return {
        "Device-Id": DEVICE_ID,
        "Client-Id": CLIENT_ID,
        "User-Agent": f"xiaozhi-python/{APP_VERSION}",
        "Accept-Language": "en-US",
        "Activation-Version": "1",
        "Content-Type": "application/json"
    }


def create_ota_payload():
    return {
        "version": 2,
        "language": "en-US",
        "flash_size": 16777216,
        "minimum_free_heap_size": "65536",
        "mac_address": DEVICE_ID,
        "uuid": CLIENT_ID,
        "chip_model_name": "esp32",

        "chip_info": {
            "model": 0,
            "cores": 2,
            "revision": 1,
            "features": 0
        },

        "application": {
            "name": "xiaozhi",
            "version": APP_VERSION,
            "compile_time": "Nov 25 2026T00:00:00Z",
            "idf_version": "python-virtual-device",
            "elf_sha256": ""
        },

        "board": {
            "type": "xiaozhi-python",
            "name": DEVICE_NAME,
            "manufacturer": "Python"
        },

        "protocol": {
            "features": {
                "mcp": True,
                "aec": False,
                "udp_probe": False,
                "glyph_push": False
            }
        }
    }


def request_ota():
    print("[OTA] Requesting configuration...")

    response = requests.post(
        OTA_URL,
        headers=ota_headers(),
        json=create_ota_payload(),
        timeout=30
    )

    response.raise_for_status()
    return response.json()


# ============================================================
# ACTIVATION
# ============================================================

def activate_device(activation):
    code = activation.get("code")

    if not code:
        raise RuntimeError("Activation code missing.")

    print("\n" + "=" * 50)
    print("       XIAOZHI DEVICE ACTIVATION")
    print("=" * 50)

    print("Activation code:", code)
    print("Open https://xiaozhi.me/")

    activate_url = OTA_URL.rstrip("/") + "/activate"

    for attempt in range(200):
        try:
            response = requests.post(
                activate_url,
                headers=ota_headers(),
                json={},
                timeout=(5, 12)
            )

            if response.status_code == 200:
                print("[ACTIVATION] Activated.")
                return True

            if response.status_code == 202:
                print(f"[ACTIVATION] Waiting {attempt + 1}/200")

            else:
                print(
                    "[ACTIVATION] HTTP:",
                    response.status_code,
                    response.text[:200]
                )

        except requests.RequestException as e:
            print("[ACTIVATION] Retry:", e)

        time.sleep(3)

    raise TimeoutError("Activation timed out.")


def get_connection_config():
    data = request_ota()

    activation = data.get("activation")

    if activation:
        activate_device(activation)
        data = request_ota()

    config = data.get("websocket")

    if not config:
        raise RuntimeError("WebSocket configuration missing.")

    url = config.get("url")
    token = config.get("token")

    if not url or not token:
        raise RuntimeError("WebSocket URL/token missing.")

    if not token.startswith("Bearer "):
        token = "Bearer " + token

    version = int(config.get("version", 1))

    return url, token, version


# ============================================================
# WEBSOCKET
# ============================================================

def send_json(data):
    if not connected.is_set():
        return

    message = dict(data)

    if session_id:
        message["session_id"] = session_id

    payload = json.dumps(message, ensure_ascii=False)

    with ws_lock:
        if ws is None or not connected.is_set():
            return

        ws.send(payload)


def send_binary(packet):
    if not connected.is_set() or microphone_is_blocked():
        return

    with ws_lock:
        if ws is None or not connected.is_set():
            return

        if microphone_is_blocked():
            return

        ws.send(
            packet,
            opcode=websocket.ABNF.OPCODE_BINARY
        )


def connect_websocket(url, token, protocol_version):
    global ws, session_id, server_audio_rate

    print("[WS] Connecting...")

    headers = [
        "Authorization: " + token,
        "Device-Id: " + DEVICE_ID,
        "Client-Id: " + CLIENT_ID,
        "Protocol-Version: " + str(protocol_version)
    ]

    new_ws = websocket.create_connection(
        url,
        header=headers,
        timeout=10,
        enable_multithread=True
    )

    new_ws.settimeout(1)

    with ws_lock:
        ws = new_ws

    hello = {
        "type": "hello",
        "version": protocol_version,
        "transport": "websocket",

        "features": {
            "mcp": True,
            "aec": False
        },

        "audio_params": {
            "format": "opus",
            "sample_rate": INPUT_RATE,
            "channels": 1,
            "frame_duration": FRAME_DURATION_MS
        }
    }

    with ws_lock:
        new_ws.send(json.dumps(hello))

    deadline = time.time() + 25

    while running.is_set() and time.time() < deadline:
        try:
            message = new_ws.recv()

            if not isinstance(message, str):
                continue

            data = json.loads(message)

            print("[SERVER]", data)

            if data.get("type") == "hello":
                if data.get("transport") != "websocket":
                    raise RuntimeError("Unexpected transport.")

                session_id = data.get("session_id")

                params = data.get("audio_params", {})

                server_audio_rate = int(
                    params.get("sample_rate", 24000)
                )

                connected.set()

                bridge.connection.emit("Connected")

                print("[WS] Session:", session_id)
                print("[WS] Audio rate:", server_audio_rate)

                return

        except websocket.WebSocketTimeoutException:
            continue

    raise TimeoutError("WebSocket hello timeout.")


# ============================================================
# AUDIO CODECS
# ============================================================

def initialize_audio():
    global encoder, decoder, resampler, speaker_rate

    print("[AUDIO] Initializing Opus...")

    with audio_lock:
        encoder = av.CodecContext.create("libopus", "w")

        encoder.sample_rate = INPUT_RATE
        encoder.layout = "mono"
        encoder.format = "s16"
        encoder.bit_rate = OPUS_BITRATE
        encoder.open()

        decoder = av.CodecContext.create("opus", "r")
        decoder.sample_rate = server_audio_rate
        decoder.open()

        output_info = sd.query_devices(kind="output")
        speaker_rate = int(output_info["default_samplerate"])

        resampler = av.AudioResampler(
            format="s16",
            layout="mono",
            rate=speaker_rate
        )

    print("[AUDIO] Opus ready.")


def encode_audio(pcm):
    with audio_lock:
        if encoder is None:
            return []

        samples = np.frombuffer(pcm, dtype=np.int16)

        if len(samples) != FRAME_SAMPLES:
            return []

        frame = av.AudioFrame.from_ndarray(
            samples.reshape(1, -1),
            format="s16",
            layout="mono"
        )

        frame.sample_rate = INPUT_RATE
        frame.time_base = Fraction(1, INPUT_RATE)

        packets = encoder.encode(frame)

        return [bytes(packet) for packet in packets]


def decode_audio(packet):
    with audio_lock:
        if decoder is None or resampler is None:
            return []

        frames = decoder.decode(av.Packet(packet))
        output = []

        for frame in frames:
            converted_frames = resampler.resample(frame)

            for converted in converted_frames:
                samples = np.asarray(
                    converted.to_ndarray(),
                    dtype=np.int16
                ).reshape(-1)

                if len(samples):
                    output.append(samples.copy())

        return output


# ============================================================
# QUEUE MANAGEMENT
# ============================================================

def queue_audio(target_queue, item):
    try:
        target_queue.put_nowait(item)
        return
    except queue.Full:
        pass

    try:
        target_queue.get_nowait()
    except queue.Empty:
        pass

    try:
        target_queue.put_nowait(item)
    except queue.Full:
        pass


# ============================================================
# MICROPHONE
# ============================================================

def microphone_callback(indata, frames, time_info, status):
    if status:
        print("[MIC]", status)

    if not recording.is_set():
        return

    if microphone_is_blocked():
        return

    pcm = indata[:, 0].copy().tobytes()
    queue_audio(MIC_QUEUE, pcm)


def microphone_sender():
    print("[MIC] Sender started.")

    while running.is_set():
        if not recording.is_set():
            time.sleep(0.01)
            continue

        if microphone_is_blocked():
            clear_mic_queue()
            time.sleep(0.01)
            continue

        try:
            pcm = MIC_QUEUE.get(timeout=0.15)
        except queue.Empty:
            continue

        if microphone_is_blocked():
            continue

        try:
            packets = encode_audio(pcm)

            for packet in packets:
                if not running.is_set():
                    break

                if not connected.is_set():
                    break

                if microphone_is_blocked():
                    break

                send_binary(packet)

        except Exception as e:
            print("[MIC SEND ERROR]", e)
            time.sleep(0.05)


# ============================================================
# SPEAKER
# ============================================================

def speaker_callback(outdata, frames, time_info, status):
    global speaker_pending
    global speaker_pending_offset
    global mic_block_until

    outdata.fill(0)
    offset = 0

    with audio_lock:
        while offset < frames:

            if speaker_pending is None:
                try:
                    speaker_pending = PLAY_QUEUE.get_nowait()
                    speaker_pending_offset = 0
                except queue.Empty:
                    break

            remaining = (
                len(speaker_pending) -
                speaker_pending_offset
            )

            if remaining <= 0:
                speaker_pending = None
                speaker_pending_offset = 0
                continue

            count = min(frames - offset, remaining)

            outdata[offset:offset + count, 0] = (
                speaker_pending[
                    speaker_pending_offset:
                    speaker_pending_offset + count
                ]
            )

            offset += count
            speaker_pending_offset += count

            if speaker_pending_offset >= len(speaker_pending):
                speaker_pending = None
                speaker_pending_offset = 0

        playback_empty = (
            speaker_pending is None
            and PLAY_QUEUE.empty()
        )

    if (
        playback_empty
        and speaker_playing.is_set()
        and time.monotonic() - last_audio_packet_time > 0.12
    ):
        speaker_playing.clear()

        with echo_lock:
            mic_block_until = max(
                mic_block_until,
                time.monotonic() + ECHO_TAIL_SECONDS
            )

    if playback_empty and tts_audio_finished.is_set():
        complete_face_after_audio()


# ============================================================
# EMOTIONS
# The face is driven by the emotion field that Xiaozhi sends in
# {"type": "llm", "emotion": "...", "text": "<emoji>"} messages.
# The LLM writes normal text, Xiaozhi's own TTS speaks it, and
# nothing here touches the audio.
# ============================================================

SUPPORTED_EMOTIONS = {
    "neutral", "happy", "laughing", "sad", "crying", "angry",
    "surprised", "sleepy", "love", "scared", "anxious",
    "thinking", "curious", "confused", "excited"
}

# Xiaozhi emotion names -> face image names
EMOTION_MAP = {
    "neutral": "neutral",
    "happy": "happy",
    "laughing": "laughing",
    "funny": "laughing",
    "silly": "laughing",
    "sad": "sad",
    "crying": "crying",
    "angry": "angry",
    "loving": "love",
    "love": "love",
    "kissy": "love",
    "surprised": "surprised",
    "shocked": "surprised",
    "sleepy": "sleepy",
    "scared": "scared",
    "embarrassed": "anxious",
    "anxious": "anxious",
    "thinking": "thinking",
    "curious": "curious",
    "confused": "confused",
    "excited": "excited",
    "winking": "happy",
    "cool": "happy",
    "confident": "happy",
    "relaxed": "neutral",
    "delicious": "happy",
}

# Emoji fallback, used only if the server sends no emotion field
EMOJI_EMOTIONS = {
    "😀": "happy", "😃": "happy", "😄": "happy", "😁": "happy",
    "🙂": "happy", "😊": "happy", "😉": "happy", "😎": "happy",
    "😂": "laughing", "🤣": "laughing", "😆": "laughing", "😹": "laughing",
    "😭": "crying", "😢": "sad", "😞": "sad", "😔": "sad", "🥺": "sad",
    "😡": "angry", "😠": "angry", "🤬": "angry",
    "😮": "surprised", "😲": "surprised", "😱": "scared", "😨": "scared",
    "🤯": "surprised",
    "😴": "sleepy", "🥱": "sleepy", "😪": "sleepy",
    "😍": "love", "🥰": "love", "😘": "love", "❤": "love", "💖": "love",
    "🤔": "thinking", "🧐": "curious", "😕": "confused", "😵": "confused",
    "😅": "anxious", "😬": "anxious", "😰": "anxious", "😳": "anxious",
    "🤩": "excited", "🥳": "excited", "🎉": "excited",
}


def map_emotion(name):
    name = str(name or "").strip().lower()
    mapped = EMOTION_MAP.get(name, name)
    return mapped if mapped in SUPPORTED_EMOTIONS else None


def emotion_from_text(text):
    for char in str(text):
        if char in EMOJI_EMOTIONS:
            return EMOJI_EMOTIONS[char]
    return None


def handle_server_emotion(emotion_name):
    """Send an emotion to the face. Returns True if it was valid."""
    global emotion_received_this_turn

    emotion = map_emotion(emotion_name)

    if not emotion:
        return False

    emotion_received_this_turn = True
    bridge.emotion.emit(emotion)
    print("[EMOTION]", emotion_name, "->", emotion)
    return True


# ============================================================
# MOVEMENT COMMANDS
# Parsed from the user's speech transcript. Longer phrases are
# checked before shorter ones, so "برو اون‌طرف" is not read as "برو".
# ============================================================

MOVEMENT_PHRASES = [
    ("stop",  ["وایسا", "وایستا", "توقف", "بایست", "stop", "freeze"]),
    ("wake",  ["بیدار شو", "wake up"]),
    ("sleep", ["بخواب", "go to sleep", "sleep"]),
    ("dance", ["برقص", "dance"]),
    ("play",  ["بازی کن", "play"]),
    ("away",  ["برو اون طرف", "برو اونطرف", "برو اون سمت", "برو دور",
               "go away", "walk away"]),
    ("come",  ["بیا اینجا", "بیا جلو", "بیا پیشم", "come here", "come closer"]),
    ("turn",  ["برگرد", "turn around", "turn back"]),
    ("walk",  ["راه برو", "قدم بزن", "برو", "walk"]),
]


def normalize_command_text(text):
    text = str(text or "").lower()
    text = text.replace("\u200c", " ")                 # zero-width non-joiner
    text = text.replace("ي", "ی").replace("ك", "ک")    # Arabic -> Persian letters

    for ch in ".,!?؟،؛:\"'«»":
        text = text.replace(ch, " ")

    return " ".join(text.split())


def detect_movement(text):
    text = normalize_command_text(text)

    for command, phrases in MOVEMENT_PHRASES:
        for phrase in phrases:
            if normalize_command_text(phrase) in text:
                return command

    return None



# ============================================================
# MCP TOOLS (the AI controls the motors through these)
# Xiaozhi's LLM sees these tools, so it knows it has legs and
# ankle servos and calls them itself when it decides to move.
# ============================================================

ROBOT_STATE = {"mode": "idle", "servos": {}}

SERVO_NAMES = {
    "left_hip": "L HIP",
    "right_hip": "R HIP",
    "left_ankle": "L ANKLE",
    "right_ankle": "R ANKLE",
}

EMPTY_SCHEMA = {"type": "object", "properties": {}}

MCP_TOOLS = [
    {
        "name": "self.robot.walk",
        "description": "Walk around on your two legs (the hip and ankle servo "
                       "motors move). Optional direction (left, right or "
                       "random) and seconds. Use it when asked to walk, and "
                       "also on your own when you feel like strolling.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "enum": ["left", "right", "random"],
                },
                "seconds": {"type": "number", "minimum": 2, "maximum": 15},
            },
        },
    },
    {
        "name": "self.robot.gesture",
        "description": "Do a whole-body action with your legs and body: "
                       "bounce, stretch, wiggle (ankles), dance, sleep (sit "
                       "down and doze) or wake_up. Use these on your own "
                       "whenever they match your mood, especially when nobody "
                       "is talking to you.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["bounce", "stretch", "wiggle",
                             "dance", "sleep", "wake_up"],
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "self.robot.go_away",
        "description": "Turn around and walk away on its legs for 10 seconds.",
        "inputSchema": EMPTY_SCHEMA,
    },
    {
        "name": "self.robot.come_here",
        "description": "Turn around and walk toward the user.",
        "inputSchema": EMPTY_SCHEMA,
    },
    {
        "name": "self.robot.stop",
        "description": "Stop all leg movement immediately, including the 10-second walk away.",
        "inputSchema": EMPTY_SCHEMA,
    },
    {
        "name": "self.robot.turn_around",
        "description": "Turn the robot around to face the other direction.",
        "inputSchema": EMPTY_SCHEMA,
    },
    {
        "name": "self.robot.set_servo",
        "description": "Directly set one leg servo motor angle (0-180, 90 is "
                       "centered) and hold it for a few seconds. Use for funny "
                       "gestures like wiggling an ankle or lifting a leg.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "servo": {
                    "type": "string",
                    "enum": list(SERVO_NAMES.keys()),
                },
                "angle": {"type": "integer", "minimum": 0, "maximum": 180},
                "seconds": {"type": "number", "minimum": 0.5, "maximum": 10},
            },
            "required": ["servo", "angle"],
        },
    },
    {
        "name": "self.robot.get_status",
        "description": "Get the robot's current movement mode and all four "
                       "leg servo angles.",
        "inputSchema": EMPTY_SCHEMA,
    },
]


def mcp_send(msg_id, result=None, error=None):
    payload = {"jsonrpc": "2.0", "id": msg_id}

    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result

    send_json({"type": "mcp", "payload": payload})


def call_robot_tool(name, args):
    simple = {
        "self.robot.go_away": ("away", "Walking away for 10 seconds."),
        "self.robot.come_here": ("come", "Walking toward the user."),
        "self.robot.stop": ("stop", "Stopped."),
        "self.robot.turn_around": ("turn", "Turned around."),
    }

    if name == "self.robot.walk":
        direction = str(args.get("direction", "random"))

        if direction not in ("left", "right", "random"):
            direction = "random"

        seconds = max(2.0, min(15.0, float(args.get("seconds", 6))))

        print("[MCP MOVE] walk", direction, seconds)
        bridge.movement.emit(f"walk:{direction}:{seconds:.1f}")
        return f"Walking {direction} for {seconds:.0f} seconds."

    if name == "self.robot.gesture":
        action = str(args.get("action", ""))

        mapping = {
            "bounce": "bounce", "stretch": "stretch", "wiggle": "wiggle",
            "dance": "dance", "sleep": "sleep", "wake_up": "wake",
        }

        if action not in mapping:
            raise ValueError("Unknown action: " + action)

        print("[MCP GESTURE]", action)
        bridge.movement.emit(mapping[action])
        return f"Doing {action}."

    if name in simple:
        command, text = simple[name]
        print("[MCP MOVE]", command)
        bridge.movement.emit(command)
        return text

    if name == "self.robot.set_servo":
        servo = str(args.get("servo", ""))

        if servo not in SERVO_NAMES:
            raise ValueError("Unknown servo: " + servo)

        angle = max(0.0, min(180.0, float(args.get("angle", 90))))
        seconds = max(0.5, min(10.0, float(args.get("seconds", 3))))

        print("[MCP SERVO]", servo, angle, seconds)
        bridge.servo.emit(SERVO_NAMES[servo], angle, seconds)
        return f"{servo} set to {angle:.0f} degrees for {seconds:.1f}s."

    if name == "self.robot.get_status":
        return json.dumps({
            "mode": ROBOT_STATE["mode"],
            "servo_angles": {
                key: round(ROBOT_STATE["servos"].get(label, 90.0))
                for key, label in SERVO_NAMES.items()
            },
        })

    raise ValueError("Unknown tool: " + name)


def handle_mcp(payload):
    method = payload.get("method")
    msg_id = payload.get("id")

    # Notifications have no id and need no reply
    if msg_id is None:
        return

    if method == "initialize":
        mcp_send(msg_id, {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": DEVICE_NAME, "version": APP_VERSION},
        })

    elif method == "tools/list":
        mcp_send(msg_id, {"tools": MCP_TOOLS})

    elif method == "tools/call":
        params = payload.get("params") or {}

        try:
            text = call_robot_tool(
                str(params.get("name", "")),
                params.get("arguments") or {}
            )

            mcp_send(msg_id, {
                "content": [{"type": "text", "text": text}],
                "isError": False
            })

        except Exception as e:
            mcp_send(msg_id, error={"code": -32601, "message": str(e)})

    else:
        mcp_send(msg_id, error={
            "code": -32601,
            "message": "Method not found: " + str(method)
        })


# ============================================================
# RECEIVE LOOP
# ============================================================

def receive_loop():
    global last_audio_packet_time

    print("[RX] Receiver started.")

    while running.is_set() and connected.is_set():
        try:
            current_ws = ws

            if current_ws is None:
                break

            message = current_ws.recv()

            # AUDIO (Xiaozhi cloud TTS)
            if isinstance(message, bytes):
                frames = decode_audio(message)

                if frames:
                    speaker_playing.set()
                    last_audio_packet_time = time.monotonic()

                for samples in frames:
                    queue_audio(PLAY_QUEUE, samples)

                continue

            if not message:
                continue

            data = json.loads(message)
            msg_type = data.get("type")

            # USER SPEECH TRANSCRIPT
            if msg_type == "stt":
                user_text = str(data.get("text", ""))

                print("\n[YOU]:", user_text)

                bridge.transcript.emit("YOU: " + user_text)

                touch_activity()
                bridge.activity.emit()

                command = detect_movement(user_text)

                if command:
                    print("[MOVE]", command)
                    bridge.movement.emit(command)

            # TTS EVENTS
            elif msg_type == "tts":
                state = data.get("state")

                if state == "start":
                    print("[TTS] Started.")
                    touch_activity()
                    begin_assistant_speech()

                elif state == "sentence_start":
                    text = str(data.get("text", "") or "")

                    if text:
                        print("[EMO SAYS]", text)
                        bridge.transcript.emit("EMO: " + text)

                        # Fallback: no emotion from the server yet,
                        # so look for an emoji in the sentence.
                        if not emotion_received_this_turn:
                            fallback = emotion_from_text(text)
                            if fallback:
                                handle_server_emotion(fallback)

                    bridge.speaking.emit(True)

                elif state == "stop":
                    print("[TTS] Stopped.")
                    touch_activity()

                    end_assistant_speech()

                    tts_audio_finished.set()
                    complete_face_after_audio()

            # LLM (emotion for the face)
            elif msg_type == "llm":
                print("[LLM]", data)

                emotion_name = data.get("emotion")

                if emotion_name:
                    handle_server_emotion(emotion_name)
                else:
                    fallback = emotion_from_text(data.get("text", ""))
                    if fallback:
                        handle_server_emotion(fallback)

            # MCP
            elif msg_type == "mcp":
                print("[MCP]", data)

                try:
                    handle_mcp(data.get("payload") or {})
                except Exception as e:
                    print("[MCP ERROR]", e)

            # SESSION END
            elif msg_type == "goodbye":
                print("[SERVER] Session ended.")
                break

            else:
                print("[SERVER]", data)

        except websocket.WebSocketTimeoutException:
            continue

        except websocket.WebSocketConnectionClosedException:
            print("[WS] Connection closed.")
            break

        except Exception as e:
            print("[RX ERROR]", e)
            traceback.print_exc()
            break


# ============================================================
# LISTENING
# ============================================================

def start_realtime():
    if not connected.is_set() or assistant_speaking.is_set():
        return

    if speaker_playing.is_set() or playback_is_pending():
        return

    with echo_lock:
        if time.monotonic() < mic_block_until:
            resume_listening.set()
            return

    with manual_listen_lock:
        if recording.is_set():
            return

        clear_mic_queue()

        send_json({
            "type": "listen",
            "state": "start",
            "mode": "realtime"
        })

        recording.set()

    bridge.muted.emit(False)

    print("[LISTEN] Microphone started.")


def stop_realtime(send_stop=True):
    was_recording = recording.is_set()

    recording.clear()
    clear_mic_queue()

    if was_recording and send_stop and connected.is_set():
        try:
            send_json({
                "type": "listen",
                "state": "stop"
            })
        except Exception as e:
            print("[LISTEN STOP ERROR]", e)

    bridge.muted.emit(True)

    if was_recording:
        print("[LISTEN] Microphone stopped.")


# ============================================================
# TEXT MESSAGES
# Typed text goes to Xiaozhi exactly like something you said:
# the AI answers it, speaks the answer and moves the body.
# Voice keeps working at the same time.
# ============================================================

def send_text_message(text):
    text = str(text or "").strip()

    if not text:
        return

    if not connected.is_set():
        print("[TEXT] Not connected yet, message not sent.")
        bridge.log.emit("Not connected yet.")
        return

    print("\n[YOU TYPED]:", text)

    bridge.transcript.emit("YOU: " + text)

    touch_activity()
    bridge.activity.emit()

    command = detect_movement(text)

    if command:
        print("[MOVE]", command)
        bridge.movement.emit(command)

    try:
        send_json({
            "type": "listen",
            "state": "detect",
            "text": text
        })
    except Exception as e:
        print("[TEXT SEND ERROR]", e)


# ============================================================
# CONNECTION SUPERVISOR
# ============================================================

def close_current_connection():
    global ws, session_id

    connected.clear()
    recording.clear()
    resume_listening.clear()

    reset_audio_state()

    try:
        with ws_lock:
            if ws is not None:
                ws.close()

            ws = None

    except Exception:
        pass

    session_id = None


def connection_supervisor():
    delay = 3

    while running.is_set():
        try:
            bridge.connection.emit("Connecting...")
            bridge.log.emit("Connecting to Xiaozhi OTA...")

            url, token, version = get_connection_config()

            if not running.is_set():
                break

            connect_websocket(url, token, version)
            initialize_audio()

            if not running.is_set():
                break

            start_realtime()

            bridge.connection.emit("Connected")
            bridge.log.emit("Xiaozhi is ready.")

            delay = 3

            receive_loop()

        except Exception as e:
            print("[CONNECTION ERROR]", e)

            bridge.log.emit("Connection error: " + str(e))

        finally:
            close_current_connection()

            if running.is_set():
                bridge.connection.emit("Reconnecting...")

                print(f"[SUPERVISOR] Reconnecting in {delay}s...")

                end_time = time.monotonic() + delay

                while (
                    running.is_set()
                    and time.monotonic() < end_time
                ):
                    time.sleep(0.1)

                delay = min(delay * 2, 20)

    bridge.connection.emit("Disconnected")


# ============================================================
# AI IDLE NUDGE
# When nobody has talked for a while, tell the cloud AI so it can
# decide by itself what the body does (it calls the robot tools).
# ============================================================

def idle_ai_worker():
    next_check = time.monotonic() + random.uniform(*AI_IDLE_POKE_RANGE)

    while running.is_set():
        time.sleep(1.0)

        if not AI_IDLE_POKE:
            continue

        now = time.monotonic()

        if now < next_check:
            continue

        ready = (
            connected.is_set()
            and not ROBOT_STATE.get("sleeping")
            and not assistant_speaking.is_set()
            and not speaker_playing.is_set()
            and not playback_is_pending()
            and now - last_activity_time > 30
        )

        if not ready:
            next_check = now + 5
            continue

        try:
            send_json({
                "type": "listen",
                "state": "detect",
                "text": IDLE_POKE_TEXT
            })
            print("[IDLE NUDGE] Sent to the AI.")
        except Exception as e:
            print("[IDLE NUDGE ERROR]", e)

        next_check = now + random.uniform(*AI_IDLE_POKE_RANGE)


# ============================================================
# EMO FACE
# Animated emotion images with a drawn fallback face, plus a
# movement simulation (the window walks around the screen).
# Image files may be named happy.png, laughing.png, etc.
# ============================================================

class ChatInput(QLineEdit):
    """Text box. Esc clears it instead of quitting the app."""

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            self.clearFocus()
            event.accept()
            return

        super().keyPressEvent(event)


class EMOFace(QWidget):

    # Body layout in drawing units (the face image is ~350 units wide)
    HIP_X = 100
    HIP_Y = 170
    LEG_LEN = 150
    FOOT_LEN = 70

    GESTURE_TIMES = {
        "dance": 6.4,
        "bounce": 3.0,
        "stretch": 3.5,
        "wiggle": 3.0,
    }

    def __init__(self):
        super().__init__()

        self.setWindowTitle("EMO")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.resize(420, 650)
        self.setMinimumSize(260, 430)

        # Text box for typed messages (Enter sends)
        self.input = ChatInput(self)
        self.input.setPlaceholderText("Type a message to EMO...  |  پیام بنویس...")
        self.input.setStyleSheet("""
            QLineEdit {
                background-color: rgba(6, 21, 27, 230);
                color: #ffffff;
                border: 2px solid #00efff;
                border-radius: 16px;
                padding: 4px 12px;
                font-size: 13px;
                selection-background-color: #00bcd4;
            }
        """)
        self.input.returnPressed.connect(self.submit_text)
        self.input.setGeometry(10, self.height() - 44, self.width() - 20, 34)

        self.speaking = False
        self.animation_time = 0.0
        self.blink = 1.0
        self.blinking = False
        self.drag_position = None

        self.emotion = "neutral"
        self.pixmap = QPixmap()

        self.sleeping = False
        self.drop = 0.0                # body lowers while sleeping (pixels)
        self.drop_goal = 0.0

        # Returns the face to neutral a few seconds after speech ends
        self.neutral_timer = QTimer(self)
        self.neutral_timer.setSingleShot(True)
        self.neutral_timer.timeout.connect(self.return_to_neutral)

        # ---- Movement simulation state ----
        self.move_mode = "idle"        # idle / walk / away / come
        self.move_target = None        # QPointF target window position
        self.move_speed = 3.0          # pixels per frame
        self.walk_direction = "random"
        self.facing = 1.0              # 1 = right, -1 = left (mirrored)
        self.facing_goal = 1.0
        self.depth = 1.0               # 1 = near, smaller = far away
        self.depth_goal = 1.0
        self.walk_phase = 0.0
        self.last_turn_time = 0.0

        # ---- Whole-body gestures ----
        self.gesture = None            # (name, start time, duration)
        self.gesture_bob = 0.0
        self.gesture_tilt = 0.0

        # ---- Servo angle simulation (degrees, 90 = centered) ----
        self.show_servos = True        # press S to show / hide the panel
        self.servos = {
            "L HIP": 90.0, "R HIP": 90.0,
            "L ANKLE": 90.0, "R ANKLE": 90.0,
        }
        self.servo_override = {}       # servo label -> (angle, expire time)

        # ---- Idle life ----
        self.last_activity = time.monotonic()
        self.last_user_activity = time.monotonic()
        self.idle_delay = random.uniform(IDLE_ACTION_MIN, IDLE_ACTION_MAX)

        # Ends a walk, and the 10-second "go away"
        self.walk_timer = QTimer(self)
        self.walk_timer.setSingleShot(True)
        self.walk_timer.timeout.connect(self.stop_moving)

        self.move_timer = QTimer(self)
        self.move_timer.timeout.connect(self.move_step)
        self.move_timer.start(16)

        self.life_timer = QTimer(self)
        self.life_timer.timeout.connect(self.life_tick)
        self.life_timer.start(500)

        self.load_emotion_image("neutral")

        self.animation_timer = QTimer(self)
        self.animation_timer.timeout.connect(self.animate)
        self.animation_timer.start(16)

        self.blink_timer = QTimer(self)
        self.blink_timer.timeout.connect(self.start_blink)
        self.blink_timer.start(random.randint(2200, 4200))

        bridge.speaking.connect(self.set_speaking)
        bridge.connection.connect(self.set_connection)
        bridge.emotion.connect(self.set_emotion)
        bridge.movement.connect(self.handle_movement)
        bridge.servo.connect(self.handle_servo)
        bridge.activity.connect(self.on_user_activity)

    # ---------------- Emotion images ----------------

    def find_emotion_image(self, emotion):
        folder = Path(__file__).resolve().parent / "assets" / "emotions"

        candidates = [
            folder / f"{emotion}.png",
            folder / f"{emotion}.jpg",
            folder / f"{emotion}.jpeg",
        ]

        if emotion == "neutral":
            candidates.extend([
                folder / "01_neutral.png",
                folder / "neutral.png",
            ])

        if folder.exists():
            candidates.extend(sorted(folder.glob(f"*_{emotion}.png")))
            candidates.extend(sorted(folder.glob(f"*_{emotion}.jpg")))

        for path in candidates:
            if path.exists():
                return path

        return None

    def load_emotion_image(self, emotion):
        self.emotion = emotion if emotion in SUPPORTED_EMOTIONS else "neutral"
        path = self.find_emotion_image(self.emotion)

        if path:
            pixmap = QPixmap(str(path))
            self.pixmap = pixmap if not pixmap.isNull() else QPixmap()
        else:
            self.pixmap = QPixmap()

        self.update()

    def return_to_neutral(self):
        self.load_emotion_image("sleepy" if self.sleeping else "neutral")

    def set_emotion(self, emotion):
        emotion = str(emotion).lower()

        if emotion not in SUPPORTED_EMOTIONS:
            return

        # A sleeping robot keeps its sleepy face
        if self.sleeping:
            return

        self.neutral_timer.stop()
        self.load_emotion_image(emotion)

        # If speech is already over, still return to neutral later
        if not self.speaking:
            self.neutral_timer.start(RETURN_TO_NEUTRAL_MS)

    def set_speaking(self, value):
        self.speaking = bool(value)

        if self.speaking:
            self.neutral_timer.stop()
        else:
            self.neutral_timer.start(RETURN_TO_NEUTRAL_MS)

        self.update()

    def set_connection(self, value):
        self.update()

    # ---------------- Commands (user speech, AI tools, idle life) ----------------

    def screen_rect(self):
        screen = self.screen() or QApplication.primaryScreen()
        return screen.availableGeometry()

    def clamp_point(self, x, y):
        r = self.screen_rect()
        x = max(r.left(), min(x, r.right() - self.width()))
        y = max(r.top(), min(y, r.bottom() - self.height()))
        return QPointF(x, y)

    def on_user_activity(self):
        now = time.monotonic()
        self.last_user_activity = now
        self.last_activity = now
        self.wake_up()                 # talking to a sleeping robot wakes it

    def handle_movement(self, command):
        # Comes from the user's speech or from the AI's tool calls
        self.last_activity = time.monotonic()
        self.run_command(command)

    def run_command(self, command):
        parts = str(command).split(":")
        command = parts[0]
        args = parts[1:]

        # STOP always wins: it cancels walking, the 10-second walk-away
        # and any gesture
        if command == "stop":
            self.stop_moving()
            return

        if command == "sleep":
            self.go_to_sleep()
            return

        if command == "wake":
            self.wake_up()
            return

        # Any other command wakes the robot first
        self.wake_up()

        if command in self.GESTURE_TIMES:
            self.start_gesture(command)
            return

        if command == "play":
            self.start_gesture(random.choice(list(self.GESTURE_TIMES)))
            return

        if command == "turn":
            # The same command can arrive twice (user speech + AI tool),
            # so ignore a repeat within 1.5 s or it would turn back.
            now = time.monotonic()

            if now - self.last_turn_time < 1.5:
                return

            self.last_turn_time = now
            self.facing_goal = -self.facing_goal
            return

        # Walking commands cancel gestures
        self.gesture = None
        self.walk_timer.stop()
        r = self.screen_rect()
        pos = self.pos()

        if command == "walk":
            direction = args[0] if args else "random"

            try:
                seconds = float(args[1]) if len(args) > 1 else random.uniform(5, 8)
            except ValueError:
                seconds = 6.0

            self.move_mode = "walk"
            self.move_speed = 3.0
            self.depth_goal = 1.0
            self.walk_direction = direction
            self.pick_wander_target(direction)
            self.walk_timer.start(int(seconds * 1000))

        elif command == "away":
            self.move_mode = "away"
            self.move_speed = 3.5

            # Walk toward the nearer side edge and shrink to look far away
            go_right = pos.x() + self.width() / 2 < r.center().x()
            tx = r.right() - self.width() if go_right else r.left()

            self.facing_goal = 1.0 if go_right else -1.0
            self.move_target = self.clamp_point(tx, r.top() + 40)
            self.depth_goal = 0.55
            self.walk_timer.start(10000)          # 10 seconds

        elif command == "come":
            self.move_mode = "come"
            self.move_speed = 4.0
            self.depth_goal = 1.0

            cx = r.center().x() - self.width() / 2
            cy = r.center().y() - self.height() / 2

            self.move_target = self.clamp_point(cx, cy)
            self.facing_goal = 1.0 if cx > pos.x() else -1.0

        self.update()

    def handle_servo(self, name, angle, seconds):
        self.last_activity = time.monotonic()
        self.wake_up()
        self.servo_override[name] = (angle, time.monotonic() + seconds)

    def stop_moving(self):
        self.servo_override.clear()
        self.gesture = None
        self.walk_timer.stop()
        self.move_mode = "idle"
        self.move_target = None
        self.update()

    def start_gesture(self, name):
        self.stop_moving()
        self.gesture = (name, time.monotonic(), self.GESTURE_TIMES[name])

    def go_to_sleep(self):
        self.stop_moving()
        self.sleeping = True
        self.drop_goal = 28.0
        self.neutral_timer.stop()
        self.load_emotion_image("sleepy")

    def wake_up(self):
        if not self.sleeping:
            return

        self.sleeping = False
        self.drop_goal = 0.0
        self.neutral_timer.stop()
        self.load_emotion_image("neutral")

    def pick_wander_target(self, direction="random"):
        r = self.screen_rect()
        pos = self.pos()

        if direction in ("left", "right"):
            step = random.randint(250, 500)
            tx = pos.x() + (step if direction == "right" else -step)
            ty = pos.y() + random.randint(-40, 40)
        else:
            tx = random.randint(r.left(), max(r.left(), r.right() - self.width()))
            ty = random.randint(r.top(), max(r.top(), r.bottom() - self.height()))

        self.move_target = self.clamp_point(tx, ty)
        self.facing_goal = 1.0 if self.move_target.x() > pos.x() else -1.0

    # ---------------- Idle life (no AI needed) ----------------

    def life_tick(self):
        if not AUTONOMOUS_LIFE or self.sleeping:
            return

        now = time.monotonic()

        busy = (
            self.speaking
            or self.gesture is not None
            or self.move_mode != "idle"
            or bool(self.servo_override)
        )

        if busy:
            self.last_activity = now
            return

        if now - self.last_activity < self.idle_delay:
            return

        self.idle_delay = random.uniform(IDLE_ACTION_MIN, IDLE_ACTION_MAX)
        self.last_activity = now

        actions = [
            ("walk:random:%d" % random.randint(3, 6), 35),
            ("bounce", 15),
            ("stretch", 12),
            ("wiggle", 12),
            ("dance", 10),
            ("turn", 6),
        ]

        # After a long silence the robot may doze off
        if now - self.last_user_activity > 90:
            actions.append(("sleep", 8))

        choice = random.choices(
            [a for a, _ in actions],
            weights=[w for _, w in actions]
        )[0]

        print("[LIFE]", choice)
        self.run_command(choice)

    # ---------------- Servo simulation ----------------

    def gesture_targets(self, name, t, dur):
        env = math.sin(math.pi * min(1.0, t / dur))     # ease in and out

        if name == "bounce":
            w = t * 11.0
            self.gesture_bob = abs(math.sin(w)) * 10.0 * env
            knee = 14 * env * math.sin(w)
            return {
                "L HIP": 90 + knee, "R HIP": 90 + knee,
                "L ANKLE": 90 - knee, "R ANKLE": 90 - knee,
            }

        if name == "stretch":
            return {
                "L HIP": 90 - 28 * env, "R HIP": 90 + 28 * env,
                "L ANKLE": 90 + 22 * env, "R ANKLE": 90 - 22 * env,
            }

        if name == "wiggle":
            wig = 32 * env * math.sin(t * 14.0)
            return {
                "L HIP": 90.0, "R HIP": 90.0,
                "L ANKLE": 90 + wig, "R ANKLE": 90 - wig,
            }

        # dance: step through DANCE_STEPS, one pose per beat
        index = int(t / DANCE_BEAT) % len(DANCE_STEPS)
        l_hip, r_hip, l_ank, r_ank = DANCE_STEPS[index]

        # The body rises when the ankles go above 90 (tiptoe) and sinks
        # below it, and leans when the two ankles differ. It follows the
        # smoothed servo values, so the motion stays fluid.
        l_now = self.servos["L ANKLE"]
        r_now = self.servos["R ANKLE"]
        self.gesture_bob = ((l_now + r_now) / 2.0 - 90.0) * 0.4
        self.gesture_tilt = (l_now - r_now) * 0.07

        return {
            "L HIP": l_hip, "R HIP": r_hip,
            "L ANKLE": l_ank, "R ANKLE": r_ank,
        }

    def servo_targets(self):
        self.gesture_bob = 0.0
        self.gesture_tilt = 0.0

        if self.sleeping:
            # Sitting down with the legs out in front
            return {
                "L HIP": 150.0, "R HIP": 150.0,
                "L ANKLE": 75.0, "R ANKLE": 75.0,
            }

        if self.gesture is not None:
            name, start, dur = self.gesture
            t = time.monotonic() - start

            if t >= dur:
                self.gesture = None
            else:
                return self.gesture_targets(name, t, dur)

        walking = (
            self.move_mode in ("walk", "away", "come")
            and self.move_target is not None
            and abs(self.facing - self.facing_goal) <= 0.35
        )
        turning = (self.facing_goal - self.facing) * 25.0

        if walking:
            swing = math.sin(self.walk_phase)
            ankle = math.sin(self.walk_phase + 0.8)
            return {
                "L HIP": 90 + 30 * swing + turning,
                "R HIP": 90 - 30 * swing - turning,
                "L ANKLE": 90 + 18 * ankle,
                "R ANKLE": 90 - 18 * ankle,
            }

        # Standing: slow weight shift between the legs, plus the turn twist
        sway = math.sin(self.animation_time * 1.4) * 3.0
        return {
            "L HIP": 90 + sway + turning,
            "R HIP": 90 - sway - turning,
            "L ANKLE": 90 - sway * 0.6,
            "R ANKLE": 90 + sway * 0.6,
        }

    def update_servos(self):
        targets = self.servo_targets()

        # Servo angles set directly by the AI win until they expire
        now = time.monotonic()

        for name, (angle, expire) in list(self.servo_override.items()):
            if now >= expire:
                del self.servo_override[name]
            else:
                targets[name] = angle

        for name, target in targets.items():
            target = max(0.0, min(180.0, target))
            self.servos[name] += (target - self.servos[name]) * 0.25

        if self.sleeping:
            mode = "sleeping"
        elif self.gesture is not None:
            mode = self.gesture[0]
        else:
            mode = self.move_mode

        ROBOT_STATE["mode"] = mode
        ROBOT_STATE["sleeping"] = self.sleeping
        ROBOT_STATE["servos"] = dict(self.servos)

    def move_step(self):
        # Smooth turn, depth and body-drop changes (they also run when idle)
        self.facing += (self.facing_goal - self.facing) * 0.18
        self.depth += (self.depth_goal - self.depth) * 0.06
        self.drop += (self.drop_goal - self.drop) * 0.08
        self.update_servos()

        if self.move_mode == "idle" or self.move_target is None:
            return

        # Wait for the turn to finish before walking
        if abs(self.facing - self.facing_goal) > 0.35:
            return

        pos = self.pos()
        dx = self.move_target.x() - pos.x()
        dy = self.move_target.y() - pos.y()
        dist = math.hypot(dx, dy)

        self.walk_phase += 0.28

        if dist <= self.move_speed:
            self.move(int(self.move_target.x()), int(self.move_target.y()))

            if self.move_mode == "walk":
                # Keep walking until the timer ends: pace back and forth
                # for left/right, wander for random
                if self.walk_direction == "left":
                    self.walk_direction = "right"
                elif self.walk_direction == "right":
                    self.walk_direction = "left"

                self.pick_wander_target(self.walk_direction)
            elif self.move_mode == "come":
                self.stop_moving()
            else:                            # "away": wait there until 10 s end
                self.move_target = None

            return

        self.move(
            int(pos.x() + dx / dist * self.move_speed),
            int(pos.y() + dy / dist * self.move_speed)
        )

    # ---------------- Blink / animation ----------------

    def start_blink(self):
        if not self.blinking and self.blink >= 0.98:
            self.blinking = True
            self.blink = 1.0

        self.blink_timer.start(random.randint(2200, 5200))

    def animate(self):
        self.animation_time += 0.016

        if self.blinking:
            self.blink -= 0.24
            if self.blink <= 0.08:
                self.blink = 0.08
                self.blinking = False
        else:
            self.blink = min(1.0, self.blink + 0.22)

        self.update()

    # ---------------- Painting ----------------

    def paint_fallback_face(self, painter):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#06151b"))
        painter.drawRoundedRect(-220, -220, 440, 440, 100, 100)

        eye_color = QColor("#00efff")
        if self.emotion in ("angry", "love", "excited", "happy", "laughing"):
            eye_color = QColor("#20f5ff")

        painter.setBrush(eye_color)

        eye_h = max(8, int(65 * self.blink))
        left_eye = (-125, -55 - eye_h // 2, 75, eye_h)
        right_eye = (50, -55 - eye_h // 2, 75, eye_h)

        if self.emotion in ("sleepy", "sad", "crying"):
            eye_h = max(5, int(22 * self.blink))
            left_eye = (-125, -35, 75, eye_h)
            right_eye = (50, -35, 75, eye_h)

        if self.emotion == "surprised":
            painter.drawEllipse(-125, -90, 75, 90)
            painter.drawEllipse(50, -90, 75, 90)
        else:
            painter.drawRoundedRect(*left_eye, 30, 30)
            painter.drawRoundedRect(*right_eye, 30, 30)

        painter.setPen(QPen(QColor("#00efff"), 9))
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if self.emotion in ("happy", "laughing", "love", "excited"):
            painter.drawArc(-65, 25, 130, 100, 200 * 16, 140 * 16)
        elif self.emotion in ("sad", "crying"):
            painter.drawArc(-65, 65, 130, 90, 20 * 16, 140 * 16)
        elif self.emotion == "surprised":
            painter.drawEllipse(-24, 45, 48, 65)
        elif self.emotion == "angry":
            painter.drawLine(-65, 90, 65, 90)
        elif self.emotion == "confused":
            painter.drawArc(-45, 55, 90, 55, 20 * 16, 130 * 16)
        else:
            painter.drawArc(-45, 55, 90, 55, 200 * 16, 140 * 16)

    def paint_legs(self, painter):
        """Two legs, each driven by its hip and ankle servo angle."""
        limb = QPen(
            QColor("#00bcd4"), 18,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin
        )
        foot_pen = QPen(
            QColor("#00efff"), 16,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin
        )
        joint_pen = QPen(QColor("#00efff"), 4)

        for side, sign in (("L", -1), ("R", 1)):
            hip_angle = self.servos[side + " HIP"]
            ankle_angle = self.servos[side + " ANKLE"]

            theta = math.radians(hip_angle - 90.0)     # + = swing forward
            hx = sign * self.HIP_X
            hy = self.HIP_Y
            ax = hx + self.LEG_LEN * math.sin(theta)
            ay = hy + self.LEG_LEN * math.cos(theta)

            phi = math.radians(ankle_angle - 90.0)     # foot pitch
            dx, dy = math.cos(phi), math.sin(phi)
            heel = QPointF(ax - dx * self.FOOT_LEN * 0.25,
                           ay - dy * self.FOOT_LEN * 0.25)
            toe = QPointF(ax + dx * self.FOOT_LEN * 0.75,
                          ay + dy * self.FOOT_LEN * 0.75)

            painter.setPen(limb)
            painter.drawLine(QPointF(hx, hy), QPointF(ax, ay))

            painter.setPen(foot_pen)
            painter.drawLine(heel, toe)

            # joints
            painter.setPen(joint_pen)
            painter.setBrush(QColor("#06151b"))
            painter.drawEllipse(QPointF(hx, hy), 12, 12)
            painter.drawEllipse(QPointF(ax, ay), 10, 10)

    def paint_servo_panel(self, painter):
        rows = list(self.servos.items())
        panel_w, row_h, pad = 190, 20, 8
        panel_h = pad * 2 + 16 + row_h * len(rows)
        x0 = 8
        y0 = self.height() - panel_h - 52

        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(6, 21, 27, 205))
        painter.drawRoundedRect(QRectF(x0, y0, panel_w, panel_h), 12, 12)

        painter.setPen(QColor("#00efff"))
        painter.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        painter.drawText(
            QRectF(x0 + pad, y0 + pad - 2, panel_w, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "SERVO ANGLES"
        )

        painter.setFont(QFont("Consolas", 8))
        bar_x = x0 + pad + 62
        bar_w = panel_w - pad * 2 - 62 - 40

        for i, (name, angle) in enumerate(rows):
            y = y0 + pad + 18 + i * row_h

            painter.setPen(QColor("#9fdde4"))
            painter.drawText(
                QRectF(x0 + pad, y, 60, row_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                name
            )

            # track, center tick (90 deg) and the moving marker
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 40))
            painter.drawRoundedRect(QRectF(bar_x, y + 8, bar_w, 4), 2, 2)

            painter.setBrush(QColor(255, 255, 255, 110))
            painter.drawRect(QRectF(bar_x + bar_w / 2 - 1, y + 5, 2, 10))

            marker_x = bar_x + bar_w * (angle / 180.0)
            painter.setBrush(QColor("#00efff"))
            painter.drawEllipse(QPointF(marker_x, y + 10), 4.5, 4.5)

            painter.setPen(QColor("#ffffff"))
            painter.drawText(
                QRectF(bar_x + bar_w + 4, y, 36, row_h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{angle:.0f}\u00b0"
            )

        painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        center_x = self.width() / 2
        center_y = self.height() * 0.40

        scale = min(self.width() * 0.84 / 512, self.height() * 0.92 / 620)
        draw_w = 512 * scale
        draw_h = 512 * scale

        talk = abs(math.sin(self.animation_time * 13)) * 3.0 if self.speaking else 0.0
        breathing = 1.0 + math.sin(self.animation_time * 1.4) * 0.012

        walking = (
            self.move_mode in ("walk", "away", "come")
            and self.move_target is not None
        )
        bob = abs(math.sin(self.walk_phase)) * 7.0 if walking else 0.0
        tilt = math.sin(self.walk_phase) * 4.0 if walking else 0.0

        bob += self.gesture_bob
        tilt += self.gesture_tilt

        painter.save()
        painter.translate(center_x, center_y - talk - bob + self.drop)
        painter.rotate(tilt)
        painter.scale(
            scale * breathing * self.depth * self.facing,   # negative = mirrored
            scale * breathing * self.depth * (0.94 + 0.06 * self.blink)
        )
        painter.translate(0, -80)       # center the face + legs block

        # legs first, so the hips tuck in under the face
        self.paint_legs(painter)

        if not self.pixmap.isNull():
            painter.drawPixmap(
                int(-draw_w / 2),
                int(-draw_h / 2),
                int(draw_w),
                int(draw_h),
                self.pixmap
            )
        else:
            self.paint_fallback_face(painter)

        painter.restore()

        if self.sleeping:
            painter.setPen(QColor("#00efff"))
            painter.setFont(QFont("Arial", 20, QFont.Weight.Bold))
            float_y = math.sin(self.animation_time * 2.0) * 6.0
            painter.drawText(
                int(self.width() * 0.70),
                int(center_y - 130 * scale + float_y),
                "Z z"
            )

        if self.show_servos:
            self.paint_servo_panel(painter)

        painter.end()

    # ---------------- Text box ----------------

    def submit_text(self):
        text = self.input.text().strip()

        if not text:
            return

        self.input.clear()

        # Send from a thread so the window never freezes on the network
        threading.Thread(
            target=send_text_message,
            args=(text,),
            daemon=True,
            name="Xiaozhi-Text-Send"
        ).start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.input.setGeometry(10, self.height() - 44, self.width() - 20, 34)

    # ---------------- Mouse / keyboard ----------------

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_position = (
                event.globalPosition().toPoint()
                - self.frameGeometry().topLeft()
            )

    def mouseMoveEvent(self, event):
        if self.drag_position is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self.move(
                    event.globalPosition().toPoint()
                    - self.drag_position
                )

    def mouseReleaseEvent(self, event):
        self.drag_position = None

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            QApplication.quit()
        elif event.key() == Qt.Key.Key_S:
            self.show_servos = not self.show_servos
            self.update()


# ============================================================
# AUDIO STREAMS
# ============================================================

def create_audio_streams():
    global speaker_rate

    output_info = sd.query_devices(kind="output")
    speaker_rate = int(output_info["default_samplerate"])

    print("[AUDIO] Output rate:", speaker_rate)

    speaker = sd.OutputStream(
        samplerate=speaker_rate,
        channels=1,
        dtype="int16",
        blocksize=0,
        latency="low",
        callback=speaker_callback
    )

    microphone = sd.InputStream(
        samplerate=INPUT_RATE,
        channels=INPUT_CHANNELS,
        dtype="int16",
        blocksize=FRAME_SAMPLES,
        latency="low",
        callback=microphone_callback
    )

    speaker.start()
    microphone.start()

    return microphone, speaker


# ============================================================
# SHUTDOWN
# ============================================================

def shutdown():
    print("[SYSTEM] Shutting down...")

    running.clear()
    recording.clear()
    connected.clear()
    resume_listening.clear()

    reset_audio_state()

    try:
        with ws_lock:
            if ws is not None:
                ws.close()
    except Exception:
        pass


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 60)
    print("   XIAOZHI EMO - NATIVE TTS + SERVER EMOTIONS + MOVEMENT")
    print("=" * 60)

    print("Device ID:", DEVICE_ID)
    print("Client ID:", CLIENT_ID)
    print("Face emotions come from the server 'llm' emotion field")
    print("Movement commands are read from the 'stt' transcript")
    print("You can also type messages in the text box (Enter sends)")

    app = QApplication(sys.argv)
    app.setApplicationName("EMO Xiaozhi")

    face = EMOFace()
    face.show()

    running.set()

    microphone = None
    speaker = None

    try:
        microphone, speaker = create_audio_streams()

        threading.Thread(
            target=microphone_sender,
            daemon=True,
            name="Xiaozhi-Microphone-Sender"
        ).start()

        threading.Thread(
            target=listen_resume_worker,
            daemon=True,
            name="Xiaozhi-Half-Duplex-Resume"
        ).start()

        threading.Thread(
            target=connection_supervisor,
            daemon=True,
            name="Xiaozhi-Connection-Supervisor"
        ).start()

        threading.Thread(
            target=idle_ai_worker,
            daemon=True,
            name="Xiaozhi-Idle-Nudge"
        ).start()

        print("[SYSTEM] EMO started.")
        result = app.exec()

    except Exception:
        traceback.print_exc()
        result = 1

    finally:
        shutdown()

        if microphone is not None:
            try:
                microphone.stop()
                microphone.close()
            except Exception:
                pass

        if speaker is not None:
            try:
                speaker.stop()
                speaker.close()
            except Exception:
                pass

    return result


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == "__main__":
    try:
        sys.exit(main())

    except Exception as e:
        print("\n[FATAL ERROR]")
        print(e)
        traceback.print_exc()
        input("\nPress ENTER to close...")