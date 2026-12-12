"""Call recording path policy and recorder-slot helpers.

Kept free of Home Assistant imports so the SIP core tests can load it.
"""

from __future__ import annotations

import datetime
import os
import re
import time
from typing import Any

# Home Assistant OS mounts that are not always in allowlist_external_dirs.
HAOS_RECORDING_ROOTS = ("/media", "/share")

RECORDING_SUFFIX = ".wav"
# .wav records the audio only, .mp4 audio and video (needs PyAV).
VIDEO_RECORDING_SUFFIX = ".mp4"
RECORDING_SUFFIXES = (RECORDING_SUFFIX, VIDEO_RECORDING_SUFFIX)


def resolve_recording_path(raw: str, base_dir: str) -> str:
    """Return an absolute recording path; relative names go under ``base_dir``."""
    path = os.path.expanduser(str(raw).strip())
    if not path:
        raise ValueError("recording path is empty")
    if not os.path.isabs(path):
        path = os.path.join(base_dir, path)
    return os.path.realpath(path)


def default_recording_dir(media_dirs: dict[str, str], fallback: str) -> str:
    """Directory relative recording paths resolve against.

    The ``local`` media dir (HA's default is ``/media`` when running in a
    container, i.e. HA OS, Supervised and the Docker image, and
    ``<config>/media`` for a Core/venv install)
    so recordings show up in the media browser; ``fallback`` only when no media
    dir is configured at all.
    """
    if media_dirs.get("local"):
        return media_dirs["local"]
    for path in media_dirs.values():
        if path:
            return path
    return fallback


def is_allowed_recording_path(path: str, roots: list[str]) -> bool:
    """True if ``path`` resolves inside one of ``roots``."""
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    for root in roots:
        try:
            root_real = os.path.realpath(root)
        except OSError:
            continue
        try:
            if os.path.commonpath([root_real, real]) == root_real:
                return True
        except ValueError:
            continue
    return False


def recording_allow_roots(extra: list[str] | None = None) -> list[str]:
    """Caller extras plus HA OS ``/media`` / ``/share`` when present.

    The config directory is deliberately not a root: it holds
    ``configuration.yaml``, ``secrets.yaml``, ``.storage`` and the recorder
    database, and opening a recording truncates the target immediately. Even
    when an allowlisted dir covers it, :func:`is_protected_config_path` keeps
    recordings out of it.
    """
    roots = list(extra or [])
    for well_known in HAOS_RECORDING_ROOTS:
        if os.path.isdir(well_known):
            roots.append(well_known)
    return roots


def is_wav_file(path: str) -> bool:
    """True if ``path`` starts with a RIFF/WAVE header."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(12)
    except OSError:
        return False
    return len(header) == 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"


def is_mp4_file(path: str) -> bool:
    """True if ``path`` starts like an MP4 file (``ftyp`` box)."""
    try:
        with open(path, "rb") as fh:
            header = fh.read(8)
    except OSError:
        return False
    return len(header) == 8 and header[4:8] == b"ftyp"


def is_video_recording(path: str) -> bool:
    """True when ``path`` asks for an audio and video (MP4) recording."""
    return str(path).lower().endswith(VIDEO_RECORDING_SUFFIX)


def recording_target_error(path: str) -> str | None:
    """Why ``path`` must not be opened for recording, or None if it is safe.

    Requires a ``.wav`` or ``.mp4`` suffix and never replaces an existing file
    unless it is already a recording of that kind or empty: the recorder creates its
    file before the first frame arrives, so a recording that never got audio
    (or crashed before the header was written) leaves a 0-byte file that a
    new recording must be able to reuse. Does blocking I/O.
    """
    if not path.lower().endswith(RECORDING_SUFFIXES):
        return "recording file must end in " + " or ".join(RECORDING_SUFFIXES)
    if os.path.lexists(path):
        if not os.path.isfile(path):
            return "recording path exists and is not a regular file"
        try:
            empty = os.path.getsize(path) == 0
        except OSError:
            empty = False
        previous = is_mp4_file(path) if is_video_recording(path) else is_wav_file(path)
        if not empty and not previous:
            return "refusing to overwrite an existing file that is not a recording"
    return None


def is_protected_config_path(path: str, config_dir: str, media_dirs: list[str]) -> bool:
    """True if ``path`` is inside the HA config dir but not inside a media dir.

    The config dir holds ``configuration.yaml``, ``secrets.yaml``,
    ``.storage``, the recorder database and the unauthenticated ``www``
    folder. It can still end up in ``allowlist_external_dirs`` (``<config>/www``
    is there by default, some installs allowlist the whole config dir), so
    recordings are kept out of it explicitly; only a media dir located under
    the config dir (``<config>/media``) is allowed. A media dir that *is* the
    config dir does not count. Paths are resolved with ``realpath``.
    """
    try:
        real = os.path.realpath(path)
        config_real = os.path.realpath(config_dir)
    except OSError:
        return True
    if not is_allowed_recording_path(real, [config_real]):
        return False
    for media_dir in media_dirs:
        if not media_dir:
            continue
        try:
            media_real = os.path.realpath(media_dir)
        except OSError:
            continue
        if media_real == config_real:
            continue
        if is_allowed_recording_path(real, [media_real]):
            return False
    return True


class RecordingPathError(ValueError):
    """A recording target was rejected; ``str(err)`` is the log message."""


def validate_recording_target(
    raw: str,
    base_dir: str,
    config_dir: str,
    extra_roots: list[str],
    media_dirs: list[str],
) -> str:
    """Resolve and vet a recording path; return the absolute path to record to.

    Raises :class:`RecordingPathError` when the target must not be used. Does
    blocking I/O (``realpath``, ``isdir``, ``stat``, ``open``): run it in the
    executor, never on the event loop.
    """
    try:
        path = resolve_recording_path(raw, base_dir)
    except ValueError as err:
        raise RecordingPathError("Recording path is empty") from err
    if not is_allowed_recording_path(path, recording_allow_roots(extra_roots)):
        raise RecordingPathError(
            f"Recording path {path} is outside allowed directories "
            "(allowlist_external_dirs, media_dirs, /media, /share)"
        )
    if is_protected_config_path(path, config_dir, media_dirs):
        raise RecordingPathError(
            f"Recording path {path} is inside the configuration directory; "
            "use a media directory instead"
        )
    # The recorder truncates its target as soon as it starts, call or no call,
    # so refuse anything that is not (already) a recording.
    if reason := recording_target_error(path):
        raise RecordingPathError(f"Recording path {path} rejected: {reason}")
    return path


def close_recorder_slot(data: dict[str, Any]) -> Any:
    """Pop and close ``data['recorder']``. Returns the sink, or None."""
    recorder = data.pop("recorder", None)
    if recorder is not None:
        recorder.close()
    return recorder


# Automatic recordings: "2026-12-12_18-30-05_in_00800000000.mp4". Only files
# with this exact shape are ever deleted by the clean-up.
_AUTO_NAME = re.compile(
    r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_(?:in|out)_[A-Za-z0-9._-]*\.(?:mp4|wav)$"
)


def auto_recording_name(
    when: datetime.datetime, incoming: bool, number: str, video: bool
) -> str:
    """File name of an automatic recording (date, direction, number)."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "", str(number or ""))[:40].strip(".")
    suffix = VIDEO_RECORDING_SUFFIX if video else RECORDING_SUFFIX
    direction = "in" if incoming else "out"
    return f"{when.strftime('%Y-%m-%d_%H-%M-%S')}_{direction}_{safe}{suffix}"


def is_auto_recording(name: str) -> bool:
    """True for a file name made by :func:`auto_recording_name`."""
    return bool(_AUTO_NAME.match(name))


def delete_old_recordings(
    folder: str, max_age_days: int, now: float | None = None
) -> list[str]:
    """Delete automatic recordings older than ``max_age_days`` in ``folder``.

    Only files whose name matches :func:`auto_recording_name` are touched,
    never sub-folders or other files. Returns the deleted paths. Does blocking
    I/O: run it in the executor.
    """
    if max_age_days <= 0 or not os.path.isdir(folder):
        return []
    limit = (time.time() if now is None else now) - max_age_days * 86400
    deleted: list[str] = []
    for entry in os.scandir(folder):
        if not entry.is_file(follow_symlinks=False) or not is_auto_recording(entry.name):
            continue
        try:
            if entry.stat(follow_symlinks=False).st_mtime < limit:
                os.remove(entry.path)
                deleted.append(entry.path)
        except OSError:
            continue
    return deleted
