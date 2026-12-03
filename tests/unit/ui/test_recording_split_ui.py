"""A split recording reaches transcription without changing what the tray shows."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from local_meeting_recorder.application.recording_coordinator import RecordingCoordinator
from local_meeting_recorder.capture.fake import FakeCaptureBackend
from local_meeting_recorder.config import Settings
from local_meeting_recorder.domain.recording_state import RecordingState
from local_meeting_recorder.domain.session_metadata import SessionMetadata
from local_meeting_recorder.storage.paths import StoragePaths
from local_meeting_recorder.storage.session_store import SessionStore
from local_meeting_recorder.ui.app_controller import AppController
from local_meeting_recorder.ui.coordinator_bridge import CoordinatorBridge
from local_meeting_recorder.ui.tray import TrayController
from tests.unit.ui.conftest import pump_until


class _FakeTranscriptionManager:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def transcribe_async(self, metadata: SessionMetadata) -> bool:
        self.calls.append(metadata.session_id)
        return True


def test_finished_part_is_transcribed_silently(qapp: QApplication, data_dir: Path) -> None:
    paths = StoragePaths(root=data_dir)
    paths.ensure()
    store = SessionStore(paths)
    settings = Settings(_env_file=None, data_dir=data_dir, split_overlap_s=0)
    bridge = CoordinatorBridge()
    coordinator = RecordingCoordinator(
        backend_factory=lambda callbacks: FakeCaptureBackend(callbacks=callbacks),
        session_store=store,
        settings=settings,
        callbacks=bridge.callbacks,
        recover_on_init=False,
    )
    bridge.attach(coordinator)
    tray = TrayController()
    notifications: list[str] = []
    tray.show_notification = lambda title, _message: notifications.append(title)  # type: ignore[method-assign]
    manager = _FakeTranscriptionManager()
    controller = AppController(
        coordinator=coordinator,
        bridge=bridge,
        tray=tray,
        session_store=store,
        settings=settings,
        transcription_manager=manager,  # type: ignore[arg-type]
    )
    first = coordinator.start_recording()
    assert first is not None
    assert pump_until(lambda: tray._current_state is RecordingState.RECORDING)

    coordinator._split_recording()
    assert pump_until(lambda: manager.calls == [first.session_id])
    assert tray._current_state is RecordingState.RECORDING  # the indicator stays on
    assert notifications == []
    coordinator.stop_recording()
    assert pump_until(lambda: len(manager.calls) == 2)
    assert controller is not None
