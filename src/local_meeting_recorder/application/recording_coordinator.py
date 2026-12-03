"""``RecordingCoordinator``: the recording state machine and session lifecycle owner.

Talks only to ``capture.protocols.CaptureBackend`` — never to the Swift helper, a
subprocess, or any macOS API directly — so it works identically with
``MacOSCaptureBackend`` and ``FakeCaptureBackend``.

States reuse ``domain.recording_state.RecordingState`` exactly (Idle, Preparing,
Recording, Finalizing, Saved, Error); ``start_recording``/``stop_recording`` raise on
failure (after persisting the failure and moving to Error) rather than returning a status
object, so a caller's ``try/except`` is also the state-machine contract.

Backend wiring: a ``CaptureBackend``'s event callbacks (``on_stats``/``on_warning``/
``on_crash``) are fixed at its own construction time (see ``capture/macos/backend.py``,
``capture/fake.py`` — Phase 2b, intentionally not touched here), so the coordinator cannot
attach itself to an already-built backend after the fact. Construct it with
``backend_factory``: a callable that receives the coordinator's own ``CaptureCallbacks``
and returns the backend to use. Example::

    coordinator = RecordingCoordinator(
        backend_factory=lambda callbacks: MacOSCaptureBackend(callbacks=callbacks),
        session_store=store,
        settings=settings,
    )

Long recordings are split: after ``Settings.max_recording_minutes`` the next recording
starts on a second backend before the current one is stopped, so nothing is lost at the
boundary. The state stays Recording throughout, so the recording indicator stays on.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from local_meeting_recorder.application.recovery import recover_incomplete_sessions
from local_meeting_recorder.capture.protocols import (
    CaptureBackend,
    CaptureCallbacks,
    PermissionsRequestResult,
    PermissionStatus,
    StartedInfo,
    StartOptions,
    StatsInfo,
    StoppedInfo,
    WarningInfo,
)
from local_meeting_recorder.config import Settings
from local_meeting_recorder.domain.errors import (
    InsufficientDiskSpaceError,
    MediaError,
    PermissionDeniedError,
)
from local_meeting_recorder.domain.recording_state import RecordingState, assert_transition
from local_meeting_recorder.domain.session_id import new_session_id, recording_file_name
from local_meeting_recorder.domain.session_metadata import AudioTrackInfo, SessionMetadata
from local_meeting_recorder.infrastructure.logging_setup import get_logger
from local_meeting_recorder.storage.session_store import SessionStore

log = get_logger(__name__)


@dataclass
class CoordinatorCallbacks:
    """UI-facing hooks. Plain callables — no Qt, no other framework dependency."""

    on_state_changed: Callable[[RecordingState], None] | None = None
    on_stats: Callable[[StatsInfo], None] | None = None
    on_warning: Callable[[WarningInfo], None] | None = None
    # A finished part of a recording that is still running (see ``_split_recording``).
    on_part_saved: Callable[[SessionMetadata], None] | None = None


class RecordingCoordinator:
    def __init__(
        self,
        *,
        backend_factory: Callable[[CaptureCallbacks], CaptureBackend],
        session_store: SessionStore,
        settings: Settings,
        callbacks: CoordinatorCallbacks | None = None,
        recover_on_init: bool = True,
    ) -> None:
        self._store = session_store
        self._settings = settings
        self._callbacks = callbacks or CoordinatorCallbacks()
        self._lock = threading.RLock()
        self._state = RecordingState.IDLE
        self._metadata: SessionMetadata | None = None
        self._stop_requested = False
        self._last_error: tuple[str, str] | None = None
        self._recording_started_at: datetime | None = None
        # Held while the next part starts, so a stop request always sees one active backend.
        self._split_lock = threading.Lock()
        self._split_timer: threading.Timer | None = None
        self._end_overlap = threading.Event()
        self._saving_part: threading.Thread | None = None
        self._backend_factory = backend_factory
        self._backend = self._create_backend()
        self.recovered_sessions: list[SessionMetadata] = (
            recover_incomplete_sessions(session_store) if recover_on_init else []
        )

    # -- read-only status -----------------------------------------------------------------

    @property
    def state(self) -> RecordingState:
        with self._lock:
            return self._state

    @property
    def current_session(self) -> SessionMetadata | None:
        with self._lock:
            return self._metadata

    @property
    def recording_started_at(self) -> datetime | None:
        """When the user started recording; unlike the session's, unaffected by splits."""
        with self._lock:
            return self._recording_started_at

    @property
    def last_error(self) -> tuple[str, str] | None:
        with self._lock:
            return self._last_error

    def check_permissions(self, *, timeout: float | None = None) -> PermissionStatus:
        """Query current permission status without starting a recording.

        Safe to call from any coordinator state (including while Recording); it never
        touches the state machine. The UI uses this to decide whether to show the
        permission guide before even offering the consent dialog.
        """
        return self._backend.check_permissions(
            timeout=timeout if timeout is not None else self._settings.helper_start_timeout_s
        )

    def request_permissions(self, *, timeout: float | None = None) -> PermissionsRequestResult:
        """Actively trigger the OS consent prompt for any not-yet-determined permission.

        Unlike ``check_permissions`` (a passive read of cached TCC state), this is the only
        path that calls ``AVCaptureDevice.requestAccess``/``CGPreflightScreenCaptureAccess``
        under the hood. A permission the user never answered has no entry in System
        Settings' privacy pane to toggle, so the UI must call this — not just
        ``check_permissions`` — before falling back to "open Settings" guidance.
        """
        return self._backend.request_permissions(
            timeout=timeout if timeout is not None else self._settings.helper_start_timeout_s
        )

    # -- commands ---------------------------------------------------------------------------

    def start_recording(
        self,
        *,
        display_id: int | None = None,
        capture_microphone: bool | None = None,
        title: str | None = None,
    ) -> SessionMetadata | None:
        """Begin a new recording. Returns the session, or ``None`` if cancelled by a
        concurrent ``stop_recording()`` before any media existed. Raises on failure
        (state moves to Error first)."""
        with self._lock:
            assert_transition(self._state, RecordingState.PREPARING)
            self._state = RecordingState.PREPARING
            self._metadata = None
            self._stop_requested = False
            self._last_error = None
        self._notify_state_changed()

        want_mic = (
            self._settings.capture_microphone if capture_microphone is None else capture_microphone
        )
        display = self._settings.display_id if display_id is None else display_id

        try:
            permissions = self._backend.check_permissions(
                timeout=self._settings.helper_start_timeout_s
            )
        except Exception as exc:
            self._fail_preparing(exc, code=getattr(exc, "code", "capture_error"), message=str(exc))

        if not permissions.screen.is_usable:
            self._fail_preparing(
                PermissionDeniedError(
                    "Screen Recording permission is not granted", permission="screen"
                ),
                code="permission_denied",
                message="Screen Recording permission is not granted",
            )
        if want_mic and not permissions.microphone.is_usable:
            self._fail_preparing(
                PermissionDeniedError(
                    "Microphone permission is not granted", permission="microphone"
                ),
                code="permission_denied",
                message="Microphone permission is not granted",
            )

        free_mb = self._store.paths.free_space_mb()
        if free_mb < self._settings.min_free_disk_mb:
            message = (
                f"only {free_mb:.0f} MB free; need at least {self._settings.min_free_disk_mb} MB"
            )
            self._fail_preparing(
                InsufficientDiskSpaceError(
                    message, free_mb=free_mb, required_mb=float(self._settings.min_free_disk_mb)
                ),
                code="insufficient_disk_space",
                message=message,
            )

        with self._lock:
            cancelled_early = self._stop_requested
        if cancelled_early:
            self._cancel_before_backend_start(None)
            return None

        metadata = self._new_session(display, want_mic, title)
        try:
            self._store.create(metadata)
        except OSError as exc:
            self._fail_preparing(exc, code="session_create_failed", message=str(exc))

        with self._lock:
            self._metadata = metadata
            cancelled_after_create = self._stop_requested
        if cancelled_after_create:
            self._cancel_before_backend_start(metadata)
            return None

        options = self._start_options(metadata)
        try:
            started = self._backend.start(options, timeout=self._settings.helper_start_timeout_s)
        except Exception as exc:
            self._fail_preparing(exc, code=getattr(exc, "code", "capture_error"), message=str(exc))

        with self._lock:
            cancelled_after_start = self._stop_requested
        if cancelled_after_start:
            return self._cancel_after_backend_started(metadata, started)

        with self._lock:
            self._write_started(metadata, started)
            self._recording_started_at = metadata.started_at
            self._state = RecordingState.RECORDING
            self._schedule_split()
        self._notify_state_changed()
        return metadata

    def stop_recording(self) -> SessionMetadata | None:
        """Stop the active recording. Raises on failure (state moves to Error first).

        If called while still Preparing, this only flags the cancellation and returns
        ``None`` immediately — the in-flight ``start_recording()`` call owns every
        transition out of Preparing, since only it knows how far the backend got.
        """
        with self._split_lock, self._lock:
            if self._state is RecordingState.PREPARING:
                self._stop_requested = True
                return None
            assert_transition(self._state, RecordingState.FINALIZING)
            self._cancel_split()
            self._end_overlap.set()
            self._state = RecordingState.FINALIZING
            metadata = self._metadata
        assert metadata is not None
        self._notify_state_changed()

        try:
            stopped = self._backend.stop(timeout=self._settings.helper_stop_timeout_s)
        except Exception as exc:
            self._fail_finalizing(
                metadata, exc, code=getattr(exc, "code", "capture_error"), message=str(exc)
            )

        return self._finalize_success(metadata, stopped)

    def reset(self) -> None:
        """Acknowledge Saved/Error and return to Idle. No-op if already Idle."""
        with self._lock:
            if self._state is RecordingState.IDLE:
                return
            assert_transition(self._state, RecordingState.IDLE)
            self._state = RecordingState.IDLE
            self._metadata = None
        self._notify_state_changed()

    def shutdown(self) -> None:
        """Best-effort stop for application exit. Never raises."""
        with self._lock:
            state = self._state
        if state is RecordingState.RECORDING:
            try:
                self.stop_recording()
            except Exception:
                log.exception("shutdown: stop_recording failed")
        try:
            self._backend.shutdown()
        except Exception:
            log.exception("shutdown: backend.shutdown failed")
        with self._lock:
            self._cancel_split()
            saving_part = self._saving_part
        if saving_part is not None:
            saving_part.join(timeout=self._settings.helper_stop_timeout_s + 10.0)

    # -- splitting long recordings ----------------------------------------------------------

    def _schedule_split(self) -> None:
        """Call with ``_lock`` held."""
        minutes = self._settings.max_recording_minutes
        if minutes <= 0:
            return
        self._split_timer = threading.Timer(minutes * 60, self._split_recording)
        self._split_timer.name = "lmr-split-recording"
        self._split_timer.daemon = True
        self._split_timer.start()

    def _cancel_split(self) -> None:
        """Call with ``_lock`` held."""
        if self._split_timer is not None:
            self._split_timer.cancel()
            self._split_timer = None

    def _split_recording(self) -> None:
        """Continue the active recording in a new session, then save the finished part.

        If the next part cannot start, the current one simply keeps recording.
        """
        with self._split_lock:
            with self._lock:
                if self._state is not RecordingState.RECORDING or self._metadata is None:
                    return
                finished, finished_backend = self._metadata, self._backend
            part = self._new_session(
                finished.display_id, finished.capture_microphone, finished.title
            )
            try:
                backend = self._create_backend()
                self._store.create(part)
                started = backend.start(
                    self._start_options(part), timeout=self._settings.helper_start_timeout_s
                )
            except Exception as exc:
                log.exception("could not start the next part; continuing the current recording")
                self._mark_part_failed(part, exc)
                with self._lock:
                    if self._state is RecordingState.RECORDING:
                        self._schedule_split()
                return

            with self._lock:
                self._write_started(part, started)
                if self.state is RecordingState.RECORDING:
                    self._metadata, self._backend = part, backend
                    self._end_overlap.clear()
                    self._schedule_split()
                else:  # the current recording crashed meanwhile; save what the new one has
                    finished, finished_backend = part, backend
                self._saving_part = threading.current_thread()
        # Stopping cuts off audio still being buffered, so let the new part cover that moment.
        self._end_overlap.wait(self._settings.split_overlap_s)
        self._save_part(finished, finished_backend)

    def _save_part(self, metadata: SessionMetadata, backend: CaptureBackend) -> None:
        try:
            stopped = backend.stop(timeout=self._settings.helper_stop_timeout_s)
            if not self._store.recording_path(metadata).is_file():
                raise MediaError("the recording file does not exist")
        except Exception as exc:
            log.exception("saving a part failed", extra={"session_id": metadata.session_id})
            self._mark_part_failed(metadata, exc)
            self._on_backend_warning(
                WarningInfo(
                    code="part_save_failed",
                    message=f"An earlier part of this recording could not be saved: {exc}",
                )
            )
            return
        metadata.mark_saved(duration_s=stopped.duration_s, video_frames=stopped.video_frames)
        self._store.write(metadata)
        log.info("recording part saved", extra={"session_id": metadata.session_id})
        if self._callbacks.on_part_saved is not None:
            self._callbacks.on_part_saved(metadata)

    def _mark_part_failed(self, metadata: SessionMetadata, exc: Exception) -> None:
        metadata.mark_failed(code=getattr(exc, "code", "capture_error"), message=str(exc))
        try:
            self._store.write(metadata)
        except OSError:
            log.exception("could not record the failure of a part")

    # -- outcome handlers -------------------------------------------------------------------

    def _fail_preparing(self, exc: Exception, *, code: str, message: str) -> NoReturn:
        with self._lock:
            if self._metadata is not None:
                self._metadata.mark_failed(code=code, message=message)
                self._store.write(self._metadata)
            self._last_error = (code, message)
            self._state = RecordingState.ERROR
        self._notify_state_changed()
        log.error("start_recording failed", extra={"code": code, "error_message": message})
        raise exc

    def _fail_finalizing(
        self, metadata: SessionMetadata, exc: Exception, *, code: str, message: str
    ) -> NoReturn:
        with self._lock:
            metadata.mark_failed(code=code, message=message)
            self._store.write(metadata)
            self._last_error = (code, message)
            self._state = RecordingState.ERROR
            self._metadata = metadata
        self._notify_state_changed()
        log.error(
            "stop_recording failed",
            extra={"session_id": metadata.session_id, "code": code, "error_message": message},
        )
        raise exc

    def _cancel_before_backend_start(self, metadata: SessionMetadata | None) -> None:
        with self._lock:
            if metadata is not None:
                metadata.mark_cancelled()
                self._store.write(metadata)
            self._state = RecordingState.IDLE
            self._metadata = None
            self._stop_requested = False
        self._notify_state_changed()
        log.info(
            "start_recording cancelled before backend start",
            extra={"session_id": metadata.session_id if metadata else None},
        )

    def _cancel_after_backend_started(
        self, metadata: SessionMetadata, started: StartedInfo
    ) -> SessionMetadata:
        with self._lock:
            self._write_started(metadata, started)
            self._state = RecordingState.FINALIZING
        self._notify_state_changed()
        log.info(
            "start_recording: stop requested mid-start; finalizing immediately",
            extra={"session_id": metadata.session_id},
        )
        try:
            stopped = self._backend.stop(timeout=self._settings.helper_stop_timeout_s)
        except Exception as exc:
            self._fail_finalizing(
                metadata, exc, code=getattr(exc, "code", "capture_error"), message=str(exc)
            )
        return self._finalize_success(metadata, stopped)

    def _finalize_success(self, metadata: SessionMetadata, stopped: StoppedInfo) -> SessionMetadata:
        output_path = self._store.recording_path(metadata)
        if not output_path.is_file():
            exc = MediaError(f"expected recording file at {output_path} but it does not exist")
            self._fail_finalizing(metadata, exc, code="missing_output_file", message=str(exc))
        with self._lock:
            metadata.mark_saved(duration_s=stopped.duration_s, video_frames=stopped.video_frames)
            self._store.write(metadata)
            self._metadata = metadata
            self._state = RecordingState.SAVED
        self._notify_state_changed()
        log.info(
            "recording saved",
            extra={"session_id": metadata.session_id, "duration_s": stopped.duration_s},
        )
        return metadata

    def _write_started(self, metadata: SessionMetadata, started: StartedInfo) -> None:
        metadata.mark_started()
        metadata.audio_tracks = self._tracks_from_started(started)
        self._store.write(metadata)

    @staticmethod
    def _tracks_from_started(started: StartedInfo) -> list[AudioTrackInfo]:
        return [
            AudioTrackInfo(index=t.index, role=t.role or "unknown", codec=t.codec)
            for t in started.tracks
            if t.kind == "audio"
        ]

    # -- backend callbacks (fire on the backend's own thread) -------------------------------

    def _on_backend_stats(self, stats: StatsInfo) -> None:
        if self._callbacks.on_stats is not None:
            self._callbacks.on_stats(stats)

    def _on_backend_warning(self, warning: WarningInfo) -> None:
        log.warning(
            "capture warning", extra={"code": warning.code, "warning_message": warning.message}
        )
        if self._callbacks.on_warning is not None:
            self._callbacks.on_warning(warning)

    def _create_backend(self) -> CaptureBackend:
        created: list[CaptureBackend] = []

        def on_crash(returncode: int | None, message: str) -> None:
            # A finished part's backend must not fail the recording that replaced it.
            if created and created[0] is self._backend:
                self._on_backend_crash(returncode, message)

        created.append(
            self._backend_factory(
                CaptureCallbacks(
                    on_stats=self._on_backend_stats,
                    on_warning=self._on_backend_warning,
                    on_crash=on_crash,
                )
            )
        )
        return created[0]

    @staticmethod
    def _new_session(
        display_id: int | None, capture_microphone: bool, title: str | None
    ) -> SessionMetadata:
        session_id = new_session_id()
        return SessionMetadata(
            session_id=session_id,
            recording_file=recording_file_name(session_id),
            display_id=display_id,
            capture_microphone=capture_microphone,
            title=title,
        )

    def _start_options(self, metadata: SessionMetadata) -> StartOptions:
        return StartOptions(
            output_path=self._store.recording_path(metadata),
            display_id=metadata.display_id,
            capture_microphone=metadata.capture_microphone,
            fps=self._settings.video_fps,
            video_bitrate_kbps=self._settings.video_bitrate_kbps,
            stats_interval_s=self._settings.stats_interval_s,
            min_free_mb=float(self._settings.min_free_disk_mb),
        )

    def _on_backend_crash(self, returncode: int | None, message: str) -> None:
        with self._lock:
            if self._state is not RecordingState.RECORDING:
                # Already finalizing/idle/error by some other path; nothing to reconcile.
                return
            self._cancel_split()
            metadata = self._metadata
            if metadata is not None:
                metadata.mark_failed(code="helper_crashed", message=message)
                self._store.write(metadata)
            self._last_error = ("helper_crashed", message)
            self._state = RecordingState.ERROR
        self._notify_state_changed()
        log.error(
            "capture backend crashed during recording",
            extra={"returncode": returncode, "error_message": message},
        )
        try:
            self._backend.shutdown()
        except Exception:
            log.exception("backend.shutdown after crash failed")

    # -- internals ----------------------------------------------------------------------------

    def _notify_state_changed(self) -> None:
        if self._callbacks.on_state_changed is not None:
            self._callbacks.on_state_changed(self.state)
