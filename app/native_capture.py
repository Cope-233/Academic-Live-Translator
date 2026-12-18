from __future__ import annotations

import asyncio
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass

import numpy as np


def _require_windows_backend():
    if platform.system() != "Windows":
        raise RuntimeError("Native WASAPI capture is available on Windows only. Use browser audio on this platform.")
    try:
        import pyaudiowpatch as pyaudio
    except Exception as exc:
        raise RuntimeError("PyAudioWPatch is not installed. Re-run start_webui.ps1 or pip install PyAudioWPatch.") from exc
    return pyaudio


def _require_ffmpeg():
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg is required for macOS native capture. "
            "Install FFmpeg (e.g. `brew install ffmpeg`) and ensure it is on PATH."
        )
    return ffmpeg


# Virtual audio devices (BlackHole, Loopback, Soundflower, and app-installed
# loopback drivers) mirror system/app audio into a capturable input stream.
# This is how macOS captures audio from Zoom, WebEx, browsers and other apps.
_VIRTUAL_DEVICE_MARKERS = (
    "blackhole",
    "loopback",
    "soundflower",
    "zoomaudio",
    "zoom audio",
    "itour",
    "telestream",
    "filmage",
    "todesk",
    "parrot",
    "mstteams",
    "teams audio",
    "wemeet",
    "wmaudio",
    "vb-audio",
    "jointplug",
    "virtual",
)


def _is_virtual_input_device(name: str) -> bool:
    lowered = str(name).lower()
    return any(marker in lowered for marker in _VIRTUAL_DEVICE_MARKERS)


def _unique_ints(values):
    out = []
    for value in values:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0 and number not in out:
            out.append(number)
    return out


def _capture_candidates(device: dict, loopback: bool) -> list[tuple[int, int]]:
    default_rate = int(round(float(device.get("defaultSampleRate", 48000))))
    max_channels = max(1, int(device.get("maxInputChannels", 1)))

    rates = _unique_ints([default_rate, 48000, 44100, 32000, 24000, 16000])
    if loopback:
        channels = _unique_ints([min(2, max_channels), max_channels, 1])
    else:
        # Speech recognition only needs mono. USB microphones often advertise
        # more channels than their shared-mode WASAPI endpoint will open with.
        channels = _unique_ints([1, min(2, max_channels), max_channels])

    return [(rate, channel_count) for rate in rates for channel_count in channels]


def _sorted_device_list(entries: list[dict]) -> list[dict]:
    entries.sort(key=lambda item: (not item["default"], item["name"].lower()))
    return entries


def _avfoundation_audio_devices() -> list[dict]:
    """Parse `ffmpeg -f avfoundation -list_devices` into [{index, name}, ...].

    AVFoundation keeps its own device index space, separate from CoreAudio,
    and the order can change when the audio system reconfigures — so this is
    parsed fresh at enumeration time and again at capture start.
    """
    ffmpeg = _require_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True, text=True, timeout=30,
    )
    output = f"{proc.stderr or ''}\n{proc.stdout or ''}"
    devices: list[dict] = []
    section = None
    for line in output.splitlines():
        stripped = line.strip()
        if "AVFoundation video devices:" in stripped:
            section = "video"
            continue
        if "AVFoundation audio devices:" in stripped:
            section = "audio"
            continue
        if section != "audio":
            continue
        match = re.match(r"\[AVFoundation indev @ 0x[0-9a-fA-F]+\]\s+\[(\d+)\]\s+(.+)$", stripped)
        if match:
            devices.append({"index": int(match.group(1)), "name": match.group(2).strip()})
    return devices


def _coreaudio_default_input_name():
    """Best-effort default-input device name (cosmetic ★ marker only)."""
    try:
        import sounddevice as sd  # optional; not a hard dependency

        pair = sd.default.device
        first = pair[0] if hasattr(pair, "__getitem__") else pair
        if first is None or int(first) < 0:
            return None
        return str(sd.query_devices()[int(first)]["name"])
    except Exception:
        return None


def _list_macos_devices() -> dict:
    try:
        avf_devices = _avfoundation_audio_devices()
        if not avf_devices:
            raise RuntimeError("FFmpeg did not list any AVFoundation audio devices.")
        default_name = _coreaudio_default_input_name()

        systems = []
        microphones = []
        for device in avf_devices:
            entry = {
                "index": int(device["index"]),
                "name": str(device["name"]),
                # AVFoundation listings carry no format info; these placeholders
                # are informational only — the UI picks devices by name/index.
                "sample_rate": 48000,
                "channels": 2,
                "default": default_name is not None and str(device["name"]) == default_name,
                "host_api": "AVFoundation",
            }
            if _is_virtual_input_device(entry["name"]):
                systems.append(entry)
            else:
                microphones.append(entry)

        return {
            "supported": True,
            "platform": "Darwin",
            "system": _sorted_device_list(systems),
            "microphones": _sorted_device_list(microphones),
        }
    except Exception as exc:
        return {"supported": False, "platform": "Darwin", "system": [], "microphones": [], "error": str(exc)}


def list_native_devices() -> dict:
    if platform.system() == "Darwin":
        return _list_macos_devices()
    if platform.system() != "Windows":
        return {"supported": False, "platform": platform.system(), "system": [], "microphones": []}

    try:
        pyaudio = _require_windows_backend()
        systems = []
        microphones = []

        with pyaudio.PyAudio() as p:
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            wasapi_index = int(wasapi.get("index", -1))
            default_input = int(wasapi.get("defaultInputDevice", -1))

            try:
                default_loop = p.get_default_wasapi_loopback()
            except Exception:
                default_loop = None

            for d in p.get_loopback_device_info_generator():
                if int(d.get("hostApi", wasapi_index)) != wasapi_index:
                    continue
                systems.append(
                    {
                        "index": int(d["index"]),
                        "name": str(d["name"]),
                        "sample_rate": int(round(float(d.get("defaultSampleRate", 48000)))),
                        "channels": int(d.get("maxInputChannels", 2)),
                        "default": bool(default_loop and int(d["index"]) == int(default_loop["index"])),
                        "host_api": "WASAPI",
                    }
                )

            for d in p.get_device_info_generator():
                if int(d.get("hostApi", -1)) != wasapi_index:
                    continue
                if bool(d.get("isLoopbackDevice")) or int(d.get("maxInputChannels", 0)) <= 0:
                    continue
                microphones.append(
                    {
                        "index": int(d["index"]),
                        "name": str(d["name"]),
                        "sample_rate": int(round(float(d.get("defaultSampleRate", 48000)))),
                        "channels": int(d.get("maxInputChannels", 1)),
                        "default": bool(int(d["index"]) == default_input),
                        "host_api": "WASAPI",
                    }
                )

        systems = _sorted_device_list(systems)
        microphones = _sorted_device_list(microphones)
        return {"supported": True, "platform": "Windows", "system": systems, "microphones": microphones}
    except Exception as exc:
        return {
            "supported": False,
            "platform": "Windows",
            "system": [],
            "microphones": [],
            "error": str(exc),
        }


def pcm16_to_mono_16k(data: bytes, channels: int, source_rate: int, target_rate: int = 16000) -> bytes:
    if not data:
        return b""

    arr = np.frombuffer(data, dtype=np.int16)
    if channels > 1:
        usable = (arr.size // channels) * channels
        if usable == 0:
            return b""
        arr = arr[:usable].reshape(-1, channels).astype(np.float32).mean(axis=1)
    else:
        arr = arr.astype(np.float32)

    if arr.size == 0:
        return b""

    if source_rate != target_rate:
        out_len = max(1, int(round(arr.size * target_rate / source_rate)))
        old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
        new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        arr = np.interp(new, old, arr)

    return np.clip(arr, -32768, 32767).astype(np.int16).tobytes()


@dataclass
class NativeCaptureInfo:
    device_index: int
    name: str
    sample_rate: int
    channels: int


class NativeAudioCapture:
    def __init__(
        self,
        device_index: int,
        loopback: bool,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes],
    ):
        self.device_index = int(device_index)
        self.loopback = loopback
        self.loop = loop
        self.queue = queue
        self._stop = threading.Event()
        self._ready_event = threading.Event()
        self._thread = None
        self._proc = None
        self.error = None
        self.info = None

    def wait_until_ready(self, timeout: float = 5.0):
        if not self._ready_event.wait(timeout):
            raise TimeoutError(f"Timed out opening audio input device {self.device_index}.")
        if self.error:
            raise RuntimeError(self.error)
        return self.info

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="ALT-NativeCapture", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        proc = self._proc
        if proc is not None:
            # Terminate immediately so a blocking pipe read unblocks with EOF.
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _enqueue(self, pcm):
        if not pcm:
            return

        def put():
            try:
                self.queue.put_nowait(pcm)
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    self.queue.put_nowait(pcm)
                except asyncio.QueueFull:
                    pass

        self.loop.call_soon_threadsafe(put)

    def _signal_error(self):
        def put_error():
            try:
                self.queue.put_nowait(b"")
            except asyncio.QueueFull:
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    self.queue.put_nowait(b"")
                except asyncio.QueueFull:
                    pass

        self.loop.call_soon_threadsafe(put_error)

    def _open_stream(self, p, pyaudio, device):
        last_error = None
        attempted = []

        for rate, channels in _capture_candidates(device, self.loopback):
            attempted.append(f"{rate}Hz/{channels}ch")
            try:
                frames = max(256, int(rate * 0.08))
                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=channels,
                    rate=rate,
                    input=True,
                    input_device_index=int(device["index"]),
                    frames_per_buffer=frames,
                )
                return stream, rate, channels, frames
            except Exception as exc:
                last_error = exc

        details = ", ".join(attempted)
        raise RuntimeError(
            f"Unable to open WASAPI input '{device.get('name', self.device_index)}'. "
            f"Tried {details}. Last error: {last_error}"
        )

    def _run(self):
        try:
            if platform.system() == "Darwin":
                self._run_macos()
            else:
                self._run_windows()
        except Exception as exc:
            self.error = str(exc)
            self._ready_event.set()
            self._signal_error()

    def _run_windows(self):
        try:
            pyaudio = _require_windows_backend()

            with pyaudio.PyAudio() as p:
                d = p.get_device_info_by_index(self.device_index)
                if self.loopback and not bool(d.get("isLoopbackDevice")):
                    d = p.get_wasapi_loopback_analogue_by_index(self.device_index)

                stream, rate, channels, frames = self._open_stream(p, pyaudio, d)
                self.info = NativeCaptureInfo(
                    int(d["index"]),
                    str(d["name"]),
                    rate,
                    channels,
                )
                self._ready_event.set()

                try:
                    while not self._stop.is_set():
                        raw = stream.read(frames, exception_on_overflow=False)
                        self._enqueue(pcm16_to_mono_16k(raw, channels, rate, 16000))
                finally:
                    try:
                        stream.stop_stream()
                    except Exception:
                        pass
                    stream.close()
        except Exception as exc:
            self.error = str(exc)
            self._ready_event.set()
            self._signal_error()

    def _run_macos(self):
        """Capture macOS audio through FFmpeg/AVFoundation.

        PortAudio-based captures (sounddevice) were observed on recent macOS
        releases to open a stream whose IO immediately stops ("Stream is
        stopped", PaErrorCode -9983) even with microphone access granted,
        while the AVFoundation path works reliably. FFmpeg is already a
        project dependency for media-file transcription, so this adds no
        new requirement. Output is piped as raw mono 16-bit 16 kHz PCM —
        exactly the contract the ASR queue expects.
        """
        ffmpeg = _require_ffmpeg()
        index = int(self.device_index)
        errf = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-f", "avfoundation", "-i", f":{index}",
            "-f", "s16le", "-ar", "16000", "-ac", "1", "pipe:1",
        ]
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
            self._proc = proc

            # Fail fast on a bad/renamed device index instead of hanging.
            time.sleep(0.8)
            if proc.poll() is not None:
                errf.seek(0)
                details = errf.read().strip()
                raise RuntimeError(
                    f"FFmpeg could not open AVFoundation audio device :{index}. {details}".strip()
                )

            self.info = NativeCaptureInfo(index, f"AVFoundation audio :{index}", 16000, 1)
            self._ready_event.set()

            chunk = 16000 * 2 // 10  # 80 ms of mono 16-bit 16 kHz PCM
            while not self._stop.is_set():
                raw = proc.stdout.read(chunk)
                if not raw:
                    break  # encoder exited
                self._enqueue(raw)

            if not self._stop.is_set() and proc.poll() is not None:
                errf.seek(0)
                details = errf.read().strip()
                raise RuntimeError(
                    f"FFmpeg capture exited unexpectedly (code {proc.returncode}). {details}".strip()
                )
        finally:
            self._proc = None
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                except Exception:
                    pass
                try:
                    if proc.stdout:
                        proc.stdout.close()
                except Exception:
                    pass
            errf.close()
