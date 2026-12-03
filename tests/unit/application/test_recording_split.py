"""Splitting a long recording into parts, against FakeCaptureBackend."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from local_meeting_recorder.application.recording_coordinator import (
    CoordinatorCallbacks,
    RecordingCoordinator,
)
from local_meeting_recorder.capture.fake import FakeCaptureBackend
from local_meeting_recorder.capture.protocols import CaptureCallbacks, WarningInfo
from local_meeting_recorder.config import Settings
from local_meeting_recorder.domain.errors import CaptureError
from local_meeting_recorder.domain.recording_state import RecordingState
from local_meeting_recorder.domain.session_id import SessionId, recording_file_name
from local_meeting_recorder.domain.session_metadata import SessionMetadata, SessionStatus
from local_meeting_recorder.storage.paths import StoragePaths
from local_meeting_recorder.storage.session_store import SessionStore


class _Harness:
    """A coordinator whose factory builds a new fake backend per part, like the real one."""

    def __init__(self, data_dir: Path, *, minutes: float = 35.0, overlap_s: float = 0.0) -> None:
        paths = StoragePaths(root=data_dir)
        paths.ensure()
        self.store = SessionStore(paths)
        self.backends: list[FakeCaptureBackend] = []
        self.configure: Callable[[FakeCaptureBackend], None] = lambda _backend: None
        self.states: list[RecordingState] = []
        self.saved: list[SessionMetadata] = []
        self.warnings: list[WarningInfo] = []
        self.coordinator = RecordingCoordinator(
            backend_factory=self._factory,
            session_store=self.store,
            settings=Settings(
                _env_file=None,
                data_dir=data_dir,
                max_recording_minutes=minutes,
                split_overlap_s=overlap_s,
            ),
            callbacks=CoordinatorCallbacks(
                on_state_changed=self.states.append,
                on_warning=self.warnings.append,
                on_part_saved=self.saved.append,
            ),
            recover_on_init=False,
        )

    def _factory(self, callbacks: CaptureCallbacks) -> FakeCaptureBackend:
        backend = FakeCaptureBackend(callbacks=callbacks)
        self.configure(backend)
        self.backends.append(backend)
        return backend

    def start(self) -> SessionMetadata:
        session = self.coordinator.start_recording(title="Weekly")
        assert session is not None
        self.states.clear()
        return session


def test_default_split_is_35_minutes(data_dir: Path) -> None:
    assert Settings(_env_file=None, data_dir=data_dir).max_recording_minutes == 35.0


def test_split_saves_the_part_and_keeps_recording(data_dir: Path) -> None:
    h = _Harness(data_dir)
    first = h.start()
    started_at = h.coordinator.recording_started_at
    running_when_old_stopped: list[bool] = []
    original_stop = h.backends[0].stop

    def stop(*, timeout: float = 30.0) -> object:
        running_when_old_stopped.append(h.backends[1].is_recording)
        return original_stop(timeout=timeout)

    h.backends[0].stop = stop  # type: ignore[method-assign, assignment]
    h.coordinator._split_recording()

    second = h.coordinator.current_session
    assert second is not None and second.session_id != first.session_id
    assert second.title == "Weekly"
    assert running_when_old_stopped == [True]  # overlap, so no gap
    assert [m.session_id for m in h.saved] == [first.session_id]
    assert h.store.read(first.session_id).status is SessionStatus.SAVED
    assert h.coordinator.state is RecordingState.RECORDING
    assert h.states == []  # the UI sees one uninterrupted recording
    assert h.warnings == []
    assert h.coordinator.recording_started_at == started_at

    h.coordinator.stop_recording()
    assert h.store.read(second.session_id).status is SessionStatus.SAVED
    assert h.coordinator.state is RecordingState.SAVED


def test_timer_splits_repeatedly_until_stopped(data_dir: Path) -> None:
    h = _Harness(data_dir, minutes=0.05 / 60)
    h.start()
    deadline = time.monotonic() + 5
    while len(h.saved) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(h.saved) >= 2
    h.coordinator.stop_recording()
    h.coordinator.shutdown()
    assert not any(backend.is_recording for backend in h.backends)


def test_stop_during_the_overlap_ends_both_recordings_at_once(data_dir: Path) -> None:
    h = _Harness(data_dir, overlap_s=10.0)
    first = h.start()
    split = threading.Thread(target=h.coordinator._split_recording)
    split.start()
    deadline = time.monotonic() + 5
    while h.coordinator.current_session is first and time.monotonic() < deadline:
        time.sleep(0.005)
    assert h.backends[0].is_recording  # overlapping
    h.coordinator.stop_recording()
    split.join(timeout=2)
    assert not split.is_alive()
    assert not any(backend.is_recording for backend in h.backends)
    assert [m.session_id for m in h.saved] == [first.session_id]


def test_zero_disables_splitting(data_dir: Path) -> None:
    h = _Harness(data_dir, minutes=0)
    h.start()
    assert h.coordinator._split_timer is None


def test_failed_next_part_keeps_the_current_recording(data_dir: Path) -> None:
    h = _Harness(data_dir)
    first = h.start()

    def fail(backend: FakeCaptureBackend) -> None:
        backend.fail_start_with = CaptureError("busy")

    h.configure = fail
    h.coordinator._split_recording()
    assert h.coordinator.current_session is first
    assert h.backends[0].is_recording
    assert h.coordinator.state is RecordingState.RECORDING
    assert h.coordinator._split_timer is not None  # tries again later
    h.coordinator.stop_recording()


def test_failed_save_is_reported_and_recording_continues(data_dir: Path) -> None:
    h = _Harness(data_dir)
    first = h.start()
    h.backends[0].fail_stop_with = CaptureError("disk error")
    h.coordinator._split_recording()
    assert h.store.read(first.session_id).status is SessionStatus.FAILED
    assert [w.code for w in h.warnings] == ["part_save_failed"]
    assert h.coordinator.state is RecordingState.RECORDING
    h.coordinator.stop_recording()


def test_only_the_active_backend_can_fail_the_recording(data_dir: Path) -> None:
    h = _Harness(data_dir)
    h.start()
    h.coordinator._split_recording()
    h.backends[0].simulate_crash()
    assert h.coordinator.state is RecordingState.RECORDING
    h.backends[1].simulate_crash()
    assert h.coordinator.state is RecordingState.ERROR


def test_split_after_stop_does_nothing(data_dir: Path) -> None:
    h = _Harness(data_dir)
    h.start()
    h.coordinator.stop_recording()
    h.coordinator._split_recording()
    assert len(h.backends) == 1


def test_every_part_is_named_by_its_date_and_time(data_dir: Path) -> None:
    h = _Harness(data_dir)
    first = h.start()
    h.coordinator._split_recording()
    second = h.coordinator.current_session
    assert second is not None
    for session in (first, second):
        stamp = datetime.strptime(session.session_id[4:19], "%Y%m%dT%H%M%S")
        assert session.recording_file == f"lmr_{stamp:%d_%m_%y_%H_%M}.mov"
        assert h.store.recording_path(session).is_file()
    h.coordinator.stop_recording()


def test_recording_file_name_puts_the_day_first() -> None:
    assert recording_file_name(SessionId("lmr_20261203T093005_a3f9")) == "lmr_03_12_26_09_30.mov"
