"""Hardware acceptance test: real screen + system-audio + microphone capture on Windows.

Gated by ``LMR_HW_TESTS=1`` AND ``sys.platform == "win32"`` — this is the Windows mirror of
``tests/capture/test_real_capture.py`` and is the ONLY test in the suite that can prove the
Windows capture path (native/windows/) actually works. Every other Windows capture test
uses a fake/mocked helper. A skip here is not a pass — read the printed reason.

As of writing, this test has never been run: no Windows machine has been available to this
project at any point during development (see native/windows/README.md). It exists so that
the moment someone with real Windows hardware sets ``LMR_HW_TESTS=1`` and runs
``pytest tests/capture -s -q``, there is a real, non-mocked, ffprobe-verified check waiting
for them — not so it can be claimed as evidence of anything before that happens.
"""

from __future__ import annotations

import ctypes
import itertools
import math
import os
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from local_meeting_recorder.capture.protocols import StartOptions
from local_meeting_recorder.capture.windows.backend import WindowsCaptureBackend
from local_meeting_recorder.media.inspector import MediaInspector, is_audible
from local_meeting_recorder.storage.paths import resolve_helper_binary

HW_TESTS_ENV = "LMR_HW_TESTS"

pytestmark = pytest.mark.skipif(
    os.environ.get(HW_TESTS_ENV) != "1",
    reason=f"set {HW_TESTS_ENV}=1 to run real capture against this Windows machine's hardware",
)


def _generate_tone_wav(
    path: Path, *, freq_hz: float = 440.0, seconds: float = 6.0, sample_rate: int = 44_100
) -> None:
    """A mono sine WAV via the standard library only — no numpy, no ffmpeg."""
    amplitude = 0.6
    frame_count = int(seconds * sample_rate)
    frames = bytearray()
    for i in range(frame_count):
        sample = amplitude * math.sin(2 * math.pi * freq_hz * (i / sample_rate))
        frames += struct.pack("<h", int(sample * 32767))
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(bytes(frames))


def _play_wav_async(path: Path) -> subprocess.Popen[bytes]:
    """No bundled CLI WAV player ships with Windows (unlike macOS's ``afplay``) — uses
    .NET's SoundPlayer via a one-line PowerShell script, synchronously within that
    subprocess but asynchronously from this test's perspective."""
    script = f"(New-Object System.Media.SoundPlayer '{path}').PlaySync()"
    return subprocess.Popen(["powershell", "-NoProfile", "-Command", script])


def test_real_capture_produces_valid_media_with_audible_tracks(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("hardware capture test only runs on Windows")

    helper_path = resolve_helper_binary()
    if helper_path is None:
        pytest.skip("lmr-capture-helper.exe is not built; run scripts/build_helper_windows.ps1")

    backend = WindowsCaptureBackend(helper_path=helper_path)
    permissions = backend.check_permissions(timeout=10)
    if not permissions.all_granted:
        pytest.skip(f"permissions unexpectedly not granted: {permissions!r}")

    output = tmp_path / "recording.mp4"
    tone_path = tmp_path / "tone.wav"
    _generate_tone_wav(tone_path)

    options = StartOptions(output_path=output, capture_microphone=True)
    started = backend.start(options, timeout=20)
    assert started.capture_microphone

    try:
        time.sleep(2.0)  # let capture settle before the tone starts
        player = _play_wav_async(tone_path)
        time.sleep(6.5)
        player.wait(timeout=5)
    finally:
        stopped = backend.stop(timeout=30)

    assert stopped.finalized, f"recording did not finalize: {stopped.error}"

    tasklist = subprocess.run(["tasklist"], check=False, capture_output=True, text=True)
    assert "lmr-capture-helper.exe" not in tasklist.stdout, (
        "helper process still running after stop"
    )

    inspector = MediaInspector()
    summary = inspector.probe(output)
    assert len(summary.video_streams) == 1, "expected exactly one video stream"
    assert len(summary.audio_streams) == 2, "expected system-audio + microphone audio streams"
    video = summary.video_streams[0]
    assert (video.nb_frames or 0) > 0, "video stream has zero frames"

    system_track, mic_track = summary.audio_streams
    system_rms = inspector.measure_rms_db(output, system_track.index)
    mic_rms = inspector.measure_rms_db(output, mic_track.index)
    report = (
        f"system_rms_db={system_rms} mic_rms_db={mic_rms} "
        f"video_offset_s={stopped.first_video_offset_s} "
        f"system_offset_s={stopped.first_system_audio_offset_s} "
        f"mic_offset_s={stopped.first_mic_audio_offset_s}"
    )
    print(report)

    if stopped.first_video_offset_s is not None and stopped.first_system_audio_offset_s is not None:
        sync_error_ms = (
            abs(stopped.first_video_offset_s - stopped.first_system_audio_offset_s) * 1000
        )
        assert sync_error_ms < 250, f"A/V sync offset too large: {sync_error_ms:.1f} ms ({report})"

    if not is_audible(system_rms):
        pytest.fail(
            "System audio track is silent: WASAPI loopback audio was not delivered. "
            f"Check that system output is not muted. {report}"
        )
    if not is_audible(mic_rms):
        pytest.fail(
            "Microphone track is silent: check the default input device and that the "
            f"speaker and microphone are acoustically coupled (not headphones). {report}"
        )


def _system_stays_awake() -> bool:
    """True while some process asks Windows to keep both the system and display on."""
    state = ctypes.c_ulong()
    system_execution_state = 16
    status = ctypes.windll.powrprof.CallNtPowerInformation(  # type: ignore[attr-defined,unused-ignore]
        system_execution_state, None, 0, ctypes.byref(state), ctypes.sizeof(state)
    )
    assert status == 0, f"CallNtPowerInformation failed: {status:#x}"
    return state.value & 0b11 == 0b11


def test_video_covers_whole_screen_at_requested_rate(tmp_path: Path) -> None:
    """Colored squares in the screen's corners must all appear in the recording, the frame
    rate must respect ``fps``, and the PC must be kept awake while recording."""
    if sys.platform != "win32":
        pytest.skip("hardware capture test only runs on Windows")
    helper_path = resolve_helper_binary()
    if helper_path is None:
        pytest.skip("lmr-capture-helper.exe is not built; run scripts/build_helper_windows.ps1")
    tk = pytest.importorskip("tkinter")

    size = 200
    root = tk.Tk()
    root.withdraw()
    right, bottom = root.winfo_screenwidth() - size, root.winfo_screenheight() - size
    # (left?, top?) -> color; sampled well inside each square, clear of the taskbar
    corners = {
        (0.02, 0.06): ((255, 0, 0), 0, 0),
        (0.98, 0.06): ((0, 255, 0), right, 0),
        (0.02, 0.94): ((0, 0, 255), 0, bottom),
        (0.98, 0.94): ((255, 255, 0), right, bottom),
    }
    for color, x, y in corners.values():
        window = tk.Toplevel(root, bg="#{:02x}{:02x}{:02x}".format(*color))
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.geometry(f"{size}x{size}+{x}+{y}")
    mover = tk.Toplevel(root, bg="white")
    mover.overrideredirect(True)
    mover.attributes("-topmost", True)

    def animate(seconds: float) -> None:
        end = time.monotonic() + seconds
        step = 0
        while time.monotonic() < end:
            step += 1
            mover.geometry(f"80x80+{400 + step % 300}+300")
            root.update()
            time.sleep(0.004)

    animate(0.5)
    output = tmp_path / "recording.mp4"
    backend = WindowsCaptureBackend(helper_path=helper_path)
    try:
        backend.start(
            StartOptions(output_path=output, capture_microphone=False, fps=30), timeout=20
        )
        try:
            animate(6.0)
            kept_awake = _system_stays_awake()
            time.sleep(4.0)  # no animation: the last frame must be repeated
        finally:
            stopped = backend.stop(timeout=30)
    finally:
        root.destroy()

    assert stopped.finalized, f"recording did not finalize: {stopped.error}"
    # Count frames the helper wrote: the sink writer evens out the rate in the file itself.
    written_fps = stopped.video_frames / stopped.duration_s
    assert written_fps <= 32, f"helper wrote {written_fps:.1f} fps, requested 30"
    assert kept_awake, "the PC could go to sleep during a recording"

    video = MediaInspector().probe(output).video_streams[0]
    width, height = video.width, video.height
    assert width and height
    frame = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            "3",
            "-i",
            str(output),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    recorded = {}
    for fx, fy in corners:
        offset = (int(fy * height) * width + int(fx * width)) * 3
        recorded[fx, fy] = tuple(frame[offset : offset + 3])
    assert all(
        abs(a - e) < 60
        for corner, (expected, _, _) in corners.items()
        for a, e in zip(recorded[corner], expected, strict=True)
    ), f"corners are wrong (cropped, flipped or recolored): {recorded}"

    pts = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time",
            "-of",
            "csv=p=0",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    times = sorted(float(p.strip(",")) for p in pts)
    moving = [p for p in times if 1.0 <= p < 5.0]
    longest_gap = max(b - a for a, b in itertools.pairwise(times))
    print(f"size={width}x{height} fps={len(moving) / 4.0:.1f} longest_gap_s={longest_gap:.2f}")
    assert 20 <= len(moving) / 4.0 <= 32, f"frame rate {len(moving) / 4.0:.1f}, requested 30"
    assert longest_gap < 1.5, f"video track has a {longest_gap:.2f}s hole"


def _active_microphones() -> dict[str, str]:
    """Endpoint id -> name of every connected microphone, from the Windows registry."""
    winreg = pytest.importorskip("winreg")

    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Capture"
    name_value = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
    found = {}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
        for i in range(winreg.QueryInfoKey(root)[0]):
            guid = winreg.EnumKey(root, i)
            with winreg.OpenKey(root, guid) as device:
                if winreg.QueryValueEx(device, "DeviceState")[0] != 1:
                    continue
            with winreg.OpenKey(root, rf"{guid}\Properties") as props:
                name = winreg.QueryValueEx(props, name_value)[0]
            found[f"{{0.0.1.00000000}}.{guid}"] = name
    return found


def test_every_microphone_is_recorded_at_normal_speed(tmp_path: Path) -> None:
    """Microphones deliver different rates and channel counts. Whatever the device, one
    second of recording must hold one second of audio (silence is fine here)."""
    if sys.platform != "win32":
        pytest.skip("hardware capture test only runs on Windows")
    helper_path = resolve_helper_binary()
    if helper_path is None:
        pytest.skip("lmr-capture-helper.exe is not built; run scripts/build_helper_windows.ps1")
    microphones = _active_microphones()
    if not microphones:
        pytest.skip("no microphone connected")

    ratios = {}
    for number, (device_id, name) in enumerate(microphones.items()):
        output = tmp_path / f"mic{number}.mp4"
        backend = WindowsCaptureBackend(helper_path=helper_path)
        backend.start(
            StartOptions(
                output_path=output, capture_microphone=True, microphone_device_id=device_id
            ),
            timeout=20,
        )
        try:
            time.sleep(8.0)
        finally:
            stopped = backend.stop(timeout=30)
        assert stopped.finalized, f"{name}: recording did not finalize: {stopped.error}"
        packets = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:1",
                "-count_packets",
                "-show_entries",
                "stream=nb_read_packets",
                "-of",
                "csv=p=0",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        audio_s = int(packets.strip().strip(",")) * 1024 / 48_000  # AAC: 1024 samples a packet
        ratios[name] = round(audio_s / stopped.duration_s, 2)
    print(f"audio seconds per recorded second: {ratios}")
    assert all(0.9 <= ratio <= 1.1 for ratio in ratios.values()), ratios
