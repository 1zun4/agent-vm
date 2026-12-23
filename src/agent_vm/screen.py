"""Fast QMP/VNC screen capture, JPEG/PNG encoding, visual diffing, and annotated GIF recording."""

from __future__ import annotations

import io
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import InitVar, dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .core import Vm, qmp, shots_dir
from .ui import capture_desktop

SIZES: dict[str, tuple[int, int]] = {}
LAST_THUMB: dict[str, Image.Image] = {}
MAX_FRAMES = 200


def check_size(width: int, height: int, most: int = 4096 * 2304) -> None:
    """Refuse a screen of more pixels: the guest chooses its size, and this process holds several copies of it.

    @agent claude-opus-5-6
    """
    if width * height > most:
        raise RuntimeError(f"its screen of {width}x{height} is too large to show")


def load_image(source: Path | io.BytesIO, most: int = 4096 * 2304) -> Image.Image:
    """Open a picture of a guest's screen as RGB.

    @agent claude-opus-5-6
    """
    with Image.open(source) as image:
        check_size(*image.size, most)
        return image.convert("RGB")


def strips(y: int, width: int, height: int) -> Iterator[tuple[int, int]]:
    """Cut a rectangle of raw pixels into rows of about 1 MiB, so reading it never holds the screen a second time.

    @agent claude-opus-5-6
    """
    rows = max(1, (1 << 20) // max(width * 4, 1))
    for top in range(0, height, rows):
        yield y + top, min(rows, height - top)


def paint(image: Image.Image, area: tuple[int, int, int, int], pixels: bytes) -> None:
    """Put raw 32-bit VNC pixels into `image` at `area`: x, y, width and height.

    @agent claude-opus-5-6
    """
    x, y, width, height = area
    image.paste(Image.frombuffer("RGB", (width, height), pixels, "raw", "BGRX", 0, 1), (x, y))


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    """Read an exact number of bytes from a TCP socket.

    @agent gemini-4-neon
    """
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("VNC closed")
        data += chunk
    return bytes(data)


def vnc_capture_image(port: int) -> Image.Image:
    """Capture a full framebuffer frame over RFB/VNC directly into a Pillow RGB image.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall(_recv_exact(s, 12))
        types = _recv_exact(s, _recv_exact(s, 1)[0])
        if 1 not in types:
            raise ConnectionError("VNC asks for a password")
        s.sendall(b"\x01")
        if struct.unpack(">I", _recv_exact(s, 4))[0] != 0:
            raise ConnectionError("VNC refused the connection")
        s.sendall(b"\x01")
        width, height = struct.unpack(">HH", _recv_exact(s, 4))
        check_size(width, height)
        _recv_exact(s, 16)
        _recv_exact(s, struct.unpack(">I", _recv_exact(s, 4))[0])
        # Request 32-bit little-endian BGRX pixels, raw encoding
        s.sendall(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        s.sendall(struct.pack(">BxHi", 2, 1, 0))
        s.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
        image = Image.new("RGB", (width, height))
        while True:
            kind = _recv_exact(s, 1)[0]
            if kind == 0:
                break
            if kind == 2:
                continue
            if kind == 3:
                _recv_exact(s, 3)
                _recv_exact(s, struct.unpack(">I", _recv_exact(s, 4))[0])
                continue
            raise ConnectionError(f"unexpected VNC message {kind}")
        _recv_exact(s, 1)
        for _ in range(struct.unpack(">H", _recv_exact(s, 2))[0]):
            x, y, w, h, encoding = struct.unpack(">HHHHi", _recv_exact(s, 12))
            if encoding != 0:
                raise ConnectionError(f"unexpected VNC encoding {encoding}")
            for top, rows in strips(y, w, h):
                paint(image, (x, top, w, rows), _recv_exact(s, w * rows * 4))
    return image


def capture_image(vm: Vm) -> Image.Image:
    """Capture the current VM screen as a Pillow RGB Image (QMP PPM/PNG with VNC fallback).

    External VMs render into a GL window, a passed-through GPU or on another host, so the guest captures those. They are
    somebody's own computer, whose monitor may have up to 8K.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.external:
        img = load_image(io.BytesIO(capture_desktop(vm)), most=7680 * 4320)
        SIZES[vm.name] = img.size
        return img
    stamp = f"{os.getpid()}-{time.time_ns()}"
    ctl = vm.dir / "ctl"
    img: Image.Image | None = None
    # On Linux virgl/Venus GPU VMs, QMP screendump always fails; skip straight to VNC when known
    prefer_vnc = vm.os == "linux" and bool(vm.state.get("gpu"))

    if not prefer_vnc:
        ppm_name = f"screen-{stamp}.ppm"
        ppm_path = ctl / ppm_name
        try:
            with qmp(vm) as ch:
                try:
                    ch.call("screendump", filename=f"/ctl/{ppm_name}", format="ppm")
                except RuntimeError:
                    ppm_path.unlink(missing_ok=True)
                    png_name = f"screen-{stamp}.png"
                    png_path = ctl / png_name
                    ch.call("screendump", filename=f"/ctl/{png_name}", format="png")
                    ppm_path = png_path
            img = load_image(ppm_path)
        except RuntimeError:
            img = None
        finally:
            ppm_path.unlink(missing_ok=True)

    if img is None:
        img = vnc_capture_image(int(vm.state["ports"]["vnc"]))

    SIZES[vm.name] = img.size
    return img


def screen_size(vm: Vm) -> tuple[int, int]:
    """Return cached or freshly probed native `(width, height)` of the VM display.

    @agent gemini-4-neon
    """
    if vm.name not in SIZES:
        capture_image(vm)
    return SIZES[vm.name]


def screendump(vm: Vm, dest: str | Path, fmt: str | None = None, quality: int = 85) -> tuple[int, int]:
    """Capture the VM screen directly to a file on disk and return `(width, height)`.

    @agent gemini-4-neon
    """
    path = Path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    img = capture_image(vm)
    chosen = (fmt or path.suffix.lstrip(".") or "png").lower()
    if chosen in ("jpg", "jpeg"):
        img.save(path, format="JPEG", quality=quality, optimize=True)
    else:
        img.save(path, format="PNG", compress_level=1)
    return img.size


def encode_image(
    img: Image.Image,
    fmt: str = "jpeg",
    quality: int = 82,
    crop: tuple[int, int, int, int] | None = None,
    max_width: int | None = None,
) -> tuple[bytes, str, tuple[int, int]]:
    """Encode a captured Pillow image to JPEG or PNG bytes, with optional crop and resize.

    Returns `(raw_bytes, mime_type, output_size)`.

    @agent gemini-4-neon
    """
    out = img
    if crop is not None:
        x, y, w, h = crop
        x0 = max(0, min(img.width - 1, int(x)))
        y0 = max(0, min(img.height - 1, int(y)))
        x1 = max(x0 + 1, min(img.width, int(x + w)))
        y1 = max(y0 + 1, min(img.height, int(y + h)))
        out = out.crop((x0, y0, x1, y1))
    if max_width and out.width > max_width:
        ratio = max_width / out.width
        out = out.resize((max_width, max(1, round(out.height * ratio))), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    chosen = fmt.lower()
    if chosen in ("jpg", "jpeg"):
        out.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "image/jpeg", out.size
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue(), "image/png", out.size


def visual_diff(img_a: Image.Image, img_b: Image.Image) -> float:
    """Compute a normalized visual difference score in [0.0, 1.0] between two images.

    @agent gemini-4-neon
    """
    ta = img_a.convert("L").resize((48, 32), Image.Resampling.BILINEAR)
    tb = img_b.convert("L").resize((48, 32), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(ta, tb)
    hist = diff.histogram()
    total = sum(i * c for i, c in enumerate(hist))
    return total / (48 * 32 * 255.0)


def check_changed(vm_name: str, img: Image.Image, threshold: float = 0.002) -> tuple[bool, float]:
    """Compare `img` against the previous captured frame for `vm_name` and update the baseline.

    @agent gemini-4-neon
    """
    thumb = img.convert("L").resize((48, 32), Image.Resampling.BILINEAR)
    prev = LAST_THUMB.get(vm_name)
    LAST_THUMB[vm_name] = thumb
    if prev is None:
        return True, 1.0
    diff = ImageChops.difference(prev, thumb)
    score = sum(i * c for i, c in enumerate(diff.histogram())) / (48 * 32 * 255.0)
    return score >= threshold, score


def wait_screen_change(
    vm: Vm,
    mode: str = "change",
    timeout: float = 30.0,
    threshold: float = 0.006,
    stable_for: float = 1.5,
    poll: float = 0.5,
) -> tuple[bool, Image.Image]:
    """Wait until the VM screen visibly changes (`change`) or stops changing (`stable`).

    @agent gemini-4-neon
    """
    baseline = capture_image(vm)
    deadline = time.time() + timeout
    if mode == "change":
        while time.time() < deadline:
            time.sleep(poll)
            current = capture_image(vm)
            if visual_diff(baseline, current) >= threshold:
                return True, current
        return False, capture_image(vm)

    last = baseline
    stable_since = time.time()
    while time.time() < deadline:
        time.sleep(poll)
        current = capture_image(vm)
        if visual_diff(last, current) >= threshold:
            last = current
            stable_since = time.time()
        elif time.time() - stable_since >= stable_for:
            return True, current
    return False, last


def save_shot(vm: Vm, label: str, img: Image.Image | None = None) -> tuple[Path, tuple[int, int]]:
    """Save a numbered PNG screenshot under the VM's shots directory.

    @agent gemini-4-neon
    """
    folder = shots_dir() / vm.name
    folder.mkdir(parents=True, exist_ok=True)
    idx = len(list(folder.iterdir()))
    path = folder / f"{time.strftime('%H%M%S')}-{idx:04d}-{label}.png"
    captured = img or capture_image(vm)
    captured.save(path, format="PNG", compress_level=1)
    return path, captured.size


@dataclass
class RecordedFrame:
    """Single frame captured during a VM recording session, held as a JPEG because a recording has up to 200 of them.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """

    timestamp: float
    image: InitVar[Image.Image]
    caption: str = ""
    cursor: tuple[float, float] | None = None
    clicked: bool = False
    jpeg: bytes = field(init=False)

    def __post_init__(self, image: Image.Image) -> None:
        self.jpeg = encode_image(image, quality=90)[0]

    def picture(self) -> Image.Image:
        return load_image(io.BytesIO(self.jpeg))


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a crisp monospace or sans-serif system font, falling back to Pillow's default.

    @agent gemini-4-neon
    """
    candidates = (
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/TTF/JetBrainsMono-Medium.ttf",
        "/usr/share/fonts/Adwaita/AdwaitaSans-Regular.ttf",
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                pass
    return ImageFont.load_default()


def annotate_frame(
    frame: RecordedFrame,
    width: int = 960,
    badge: str = "",
) -> Image.Image:
    """Resize a recorded frame and draw optional click markers and action caption overlay.

    @agent gemini-4-neon
    """
    src = frame.picture()
    scale = width / src.width if src.width > width else 1.0
    out_w = max(1, round(src.width * scale))
    out_h = max(1, round(src.height * scale))
    canvas = src.resize((out_w, out_h), Image.Resampling.LANCZOS).convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    if frame.cursor is not None:
        cx = round(frame.cursor[0] * scale)
        cy = round(frame.cursor[1] * scale)
        if frame.clicked:
            draw.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=(255, 70, 85, 70), outline=(255, 90, 105, 240), width=3)
            draw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=(255, 255, 255, 230), outline=(255, 60, 80, 255), width=2)
        else:
            draw.ellipse((cx - 10, cy - 10, cx + 10, cy + 10), outline=(56, 189, 248, 220), width=2)

    text_parts = [p for p in (badge, frame.caption) if p]
    if text_parts:
        label = "  |  ".join(text_parts)
        font = _load_font(max(13, round(out_w * 0.016)))
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        pad_x, pad_y = 14, 7
        bx0 = 14
        by1 = out_h - 14
        by0 = by1 - th - pad_y * 2
        bx1 = min(out_w - 14, bx0 + tw + pad_x * 2)
        draw.rounded_rectangle((bx0, by0, bx1, by1), radius=8, fill=(14, 17, 23, 215), outline=(255, 255, 255, 45), width=1)
        draw.text((bx0 + pad_x, by0 + pad_y - 1), label, font=font, fill=(244, 246, 250, 255))

    return Image.alpha_composite(canvas, overlay).convert("RGB")


def export_gif(
    frames: list[RecordedFrame],
    output: str | Path,
    width: int = 960,
    badge: str = "",
    min_delay: float = 0.25,
    max_delay: float = 1.4,
    hold_last: float = 1.8,
) -> Path:
    """Compile recorded frames into an optimized GIF using ffmpeg palettegen (or Pillow fallback).

    It is at most 1280 pixels wide, because Pillow holds every frame of it in memory.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if not frames:
        raise ValueError("no frames recorded")
    width = min(width, 1280)
    out_path = Path(output).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = (annotate_frame(f, width=width, badge=badge) for f in frames)

    durations: list[float] = []
    for i in range(len(frames)):
        if i + 1 < len(frames):
            dt = frames[i + 1].timestamp - frames[i].timestamp
            durations.append(max(min_delay, min(max_delay, dt)))
        else:
            durations.append(hold_last)

    if shutil.which("ffmpeg"):
        with tempfile.TemporaryDirectory(dir=out_path.parent) as tmp:
            tmp_dir = Path(tmp)
            concat_lines: list[str] = []
            for idx, (img, dur) in enumerate(zip(rendered, durations)):
                frame_path = tmp_dir / f"frame-{idx:04d}.png"
                img.save(frame_path, format="PNG", compress_level=1)
                concat_lines.append(f"file '{frame_path}'")
                concat_lines.append(f"duration {dur:.3f}")
            # ffmpeg concat demuxer requires repeating the last file without duration
            concat_lines.append(f"file '{tmp_dir / f'frame-{len(frames) - 1:04d}.png'}'")
            list_file = tmp_dir / "frames.txt"
            list_file.write_text("\n".join(concat_lines) + "\n")
            palette = tmp_dir / "palette.png"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(list_file),
                    "-vf",
                    "palettegen=max_colors=256:stats_mode=diff",
                    str(palette),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(list_file),
                    "-i",
                    str(palette),
                    "-lavfi",
                    "paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle",
                    "-loop",
                    "0",
                    str(out_path),
                ],
                check=True,
            )
        return out_path

    next(rendered).save(
        out_path,
        save_all=True,
        append_images=rendered,
        duration=[int(d * 1000) for d in durations],
        loop=0,
        optimize=True,
    )
    return out_path


class SessionRecorder:
    """Active per-VM screen recorder that captures action frames and optional periodic ticks until it is full.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """

    def __init__(self, vm: Vm, interval: float = 0.0, badge: str = ""):
        self.vm = vm
        self.interval = interval
        self.badge = badge
        self.frames: list[RecordedFrame] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if interval and interval > 0:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while len(self.frames) < MAX_FRAMES and not self._stop.wait(self.interval):
            try:
                img = capture_image(self.vm)
                if not self.frames or visual_diff(self.frames[-1].picture(), img) >= 0.004:
                    self.add(img)
            except (OSError, RuntimeError, ValueError):
                if not self.vm.running():
                    return

    def add(
        self,
        img: Image.Image,
        caption: str = "",
        cursor: tuple[float, float] | None = None,
        clicked: bool = False,
    ) -> None:
        with self._lock:
            if len(self.frames) < MAX_FRAMES:
                self.frames.append(RecordedFrame(time.time(), img, caption=caption, cursor=cursor, clicked=clicked))

    def stop_and_save(self, output: str | Path, width: int = 960) -> tuple[Path, int]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            snap = list(self.frames)
        if not snap:
            snap = [RecordedFrame(time.time(), capture_image(self.vm))]
        path = export_gif(snap, output, width=width, badge=self.badge)
        return path, len(snap)


ACTIVE_RECORDERS: dict[str, SessionRecorder] = {}


def record_action(
    vm: Vm,
    img: Image.Image,
    caption: str = "",
    cursor: tuple[float, float] | None = None,
    clicked: bool = False,
) -> None:
    """Append an action frame to the VM's active recorder, if recording is enabled.

    @agent gemini-4-neon
    """
    rec = ACTIVE_RECORDERS.get(vm.name)
    if rec is not None:
        rec.add(img, caption=caption, cursor=cursor, clicked=clicked)


class PeriodicShotRecorder:
    """Background screenshot watcher used by CLI `exec --shots` and `run --shots`.

    @agent gemini-4-neon
    """

    def __init__(self, vm: Vm, every: float | None):
        self.vm = vm
        self.every = every
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        if every:
            self.thread.start()

    def _loop(self) -> None:
        assert self.every is not None
        while not self.stop.wait(self.every):
            try:
                path, (w, h) = save_shot(self.vm, "watch")
                print(f"screenshot {path} {w}x{h}", flush=True)
            except (OSError, RuntimeError, ValueError):
                pass

    def close(self) -> None:
        self.stop.set()
        if self.every:
            self.thread.join(timeout=5)
            print(f"agent-vm: review screenshots in {shots_dir() / self.vm.name}", file=os.sys.stderr)
