"""Serve XC catch-up from Dispatcharr's own DVR recordings.

When a channel has a DVR recording covering the requested catch-up start, the
archive is served locally (no provider connection, no M3U profile slot, no
live-channel start):

* in-progress recordings: the DVR's HLS EVENT working set
  (``.dvr_<id>_hls/index.m3u8`` + ``seg_NNNNN.ts``) is concatenated as MPEG-TS
  from the segment containing the offset, then followed to the live edge;
* completed recordings: the final file is re-muxed to MPEG-TS from the offset
  with ``ffmpeg -c copy`` (no re-encode).

Every path taken from ``Recording.custom_properties`` goes through
``confine_recording_path``. Pure helpers (playlist parsing, segment selection,
the HLS follower, ffmpeg argv) have no Django dependency; Django imports are
local to the functions that need them.
"""

import logging
import math
import os
import re
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone as dt_timezone

from apps.channels.recording_paths import confine_recording_path

logger = logging.getLogger(__name__)

STATUS_RECORDING = "recording"
STATUS_COMPLETED = "completed"
ELIGIBLE_STATUSES = (STATUS_RECORDING, STATUS_COMPLETED)

MAX_ARCHIVE_DAYS = 30
MIN_START_TOLERANCE_SECONDS = 120  # floor for "slightly before" the recording
CHUNK_SIZE = 64 * 1024
POLL_SECONDS = 1.0
IDLE_WHILE_RECORDING_SECONDS = 90  # survive provider reconnects during capture
IDLE_AFTER_FINISH_SECONDS = 8  # playlist is final once the capture stopped
STATUS_CHECK_SECONDS = 10
VIEWER_KEY_TTL_SECONDS = 20  # matches the DVR /hls/ endpoint's viewer key

_SEGMENT_NAME_RE = re.compile(r"^seg_\d{1,9}\.ts$")


# --------------------------------------------------------------------------
# Pure helpers (no Django)
# --------------------------------------------------------------------------

def parse_hls_playlist(text):
    """Return ``[(segment_name, duration_seconds), ...]`` from an HLS playlist.

    Only plain ``seg_NNNNN.ts`` names are accepted; any other URI (absolute,
    nested, ``..``) is dropped so the playlist cannot point outside its dir.
    """
    segments = []
    pending = None
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            value = line[len("#EXTINF:"):].split(",", 1)[0].strip()
            try:
                pending = float(value)
            except ValueError:
                pending = None
            continue
        if line.startswith("#"):
            continue
        if pending is not None and _SEGMENT_NAME_RE.match(line) and pending >= 0:
            segments.append((line, pending))
        pending = None
    return segments


def select_start_segment(segments, offset_seconds):
    """Return ``(index, segment_start_seconds)`` for the segment at the offset.

    Offsets past the end start at the last segment (live edge). Returns
    ``(None, 0.0)`` for an empty playlist.
    """
    if not segments:
        return None, 0.0
    offset = max(0.0, float(offset_seconds or 0))
    cursor = 0.0
    for index, (_name, duration) in enumerate(segments):
        if offset < cursor + duration:
            return index, cursor
        cursor += duration
    last = len(segments) - 1
    return last, cursor - segments[last][1]


def build_ffmpeg_args(path, offset_seconds, duration_seconds=None, ffmpeg_bin="ffmpeg"):
    """ffmpeg argv streaming *path* as MPEG-TS from *offset* without re-encoding."""
    args = [
        ffmpeg_bin, "-hide_banner", "-nostdin", "-loglevel", "error",
        "-ss", f"{max(0.0, float(offset_seconds or 0)):.3f}",
        "-i", path,
    ]
    if duration_seconds:
        args += ["-t", f"{float(duration_seconds):.3f}"]
    args += [
        "-map", "0:v?", "-map", "0:a?",
        "-c", "copy",
        "-f", "mpegts",
        "pipe:1",
    ]
    return args


def _read_text_nofollow(path, max_bytes=8 * 1024 * 1024):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = None
            return handle.read(max_bytes).decode("utf-8", "replace")
    finally:
        if fd is not None:
            os.close(fd)


def _read_playlist(hls_dir, root=None):
    path = confine_recording_path(os.path.join(hls_dir, "index.m3u8"), root=root)
    if path is None:
        return None
    try:
        text = _read_text_nofollow(path)
    except OSError:
        return None
    return None if text is None else parse_hls_playlist(text)


def _iter_segment_file(hls_dir, name, root=None):
    path = confine_recording_path(os.path.join(hls_dir, name), root=root)
    if path is None or os.path.dirname(path) != hls_dir:
        raise FileNotFoundError(name)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise FileNotFoundError(name)
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                return
            yield chunk


def iter_hls_recording(
    hls_dir,
    offset_seconds,
    *,
    max_media_seconds=None,
    is_finished=lambda: True,
    keepalive=None,
    root=None,
    poll_seconds=POLL_SECONDS,
    idle_while_recording=IDLE_WHILE_RECORDING_SECONDS,
    idle_after_finish=IDLE_AFTER_FINISH_SECONDS,
    sleep=time.sleep,
    clock=time.monotonic,
):
    """Yield MPEG-TS bytes from a DVR HLS working dir, following the live edge.

    *hls_dir* must already be confined. Segment selection uses ``#EXTINF``
    durations. Only segments listed in the playlist (i.e. closed by ffmpeg)
    are read. Stops when *max_media_seconds* of media (from the requested
    offset) has been sent, when no new segment appears for the idle limit
    (short once *is_finished()* is true), or when the dir disappears.
    """
    segments = _read_playlist(hls_dir, root=root)
    if not segments:
        return
    index, seg_start = select_start_segment(segments, offset_seconds)
    # Media budget counts from the segment boundary we actually start at.
    budget = None
    if max_media_seconds:
        budget = float(max_media_seconds) + max(0.0, float(offset_seconds or 0) - seg_start)
    sent_media = 0.0
    last_progress = clock()
    finished = False
    while True:
        if index < len(segments):
            name, duration = segments[index]
            try:
                for chunk in _iter_segment_file(hls_dir, name, root=root):
                    yield chunk
            except FileNotFoundError:
                # Working dir removed after remux: end cleanly.
                return
            except OSError as exc:
                logger.info("Local catch-up: segment %s unreadable (%s); ending", name, exc)
                return
            index += 1
            sent_media += duration
            last_progress = clock()
            if keepalive is not None:
                keepalive()
            if budget is not None and sent_media >= budget:
                return
            continue

        # Caught up with the live edge: wait for ffmpeg to close a new segment.
        if not finished:
            finished = bool(is_finished())
        idle_limit = idle_after_finish if finished else idle_while_recording
        if clock() - last_progress >= idle_limit:
            return
        if not os.path.isdir(hls_dir):
            return
        if keepalive is not None:
            keepalive()
        sleep(poll_seconds)
        refreshed = _read_playlist(hls_dir, root=root)
        if refreshed is None:
            return
        if len(refreshed) > len(segments):
            segments = refreshed


def iter_ffmpeg_output(args, *, popen=None):
    """Yield ffmpeg stdout; always terminate the process on exit/disconnect."""
    proc = (popen or subprocess.Popen)(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    try:
        while True:
            chunk = proc.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Recording lookup / eligibility (Django)
# --------------------------------------------------------------------------

def resolve_recording_source(recording):
    """Return ``("hls", dir)``, ``("file", path)`` or None for a recording.

    In-progress recordings need a confined HLS dir with a playlist. Completed
    recordings need a confined nonempty regular final file; when the remux
    failed and the HLS dir was kept, that dir is served (without following).
    """
    cp = recording.custom_properties or {}
    status = cp.get("status")

    def _hls():
        hls_dir = confine_recording_path(cp.get("_hls_dir"))
        if hls_dir and os.path.isdir(hls_dir):
            playlist = confine_recording_path(os.path.join(hls_dir, "index.m3u8"))
            if playlist and os.path.isfile(playlist):
                return hls_dir
        return None

    if status == STATUS_RECORDING:
        hls_dir = _hls()
        return ("hls", hls_dir) if hls_dir else None
    if status == STATUS_COMPLETED:
        path = confine_recording_path(cp.get("file_path"))
        if path:
            try:
                st = os.stat(path, follow_symlinks=False)
            except OSError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode) and st.st_size > 0:
                return ("file", path)
        hls_dir = _hls()
        return ("hls_done", hls_dir) if hls_dir else None
    return None


def eligible_recordings_for_user(user):
    """Recording queryset a user may use for local catch-up (fail closed).

    Same gates as the other recording surfaces: catch-up enabled (system and
    per-user, as upstream timeshift), DVR view access, channel scoping
    (user level, adult filter, channel profiles) and visible channels only.
    """
    from apps.channels.dvr_access import is_dvr_view_enabled, recordings_queryset_for_user
    from apps.channels.models import Recording
    from apps.channels.utils import is_catchup_enabled

    if user is None or not getattr(user, "is_authenticated", False):
        return Recording.objects.none()
    if not is_catchup_enabled(user=user) or not is_dvr_view_enabled(user=user):
        return Recording.objects.none()
    queryset = Recording.objects.filter(
        custom_properties__status__in=list(ELIGIBLE_STATUSES),
        channel__hidden_from_output=False,
    )
    return recordings_queryset_for_user(queryset, user)


# Lead allowed before a recording when the client gives no programme length.
DEFAULT_LEAD_SECONDS = 30 * 60


def _start_tolerance_seconds():
    try:
        from core.models import CoreSettings
        pre = int(CoreSettings.get_dvr_pre_offset_minutes()) * 60
    except Exception:
        pre = 0
    return max(pre, MIN_START_TOLERANCE_SECONDS)


def find_local_recording(user, channel, requested_start, window_seconds=None):
    """Return ``(recording, source)`` covering *requested_start*, else None.

    *requested_start* is an aware UTC datetime. Guide programmes rarely line
    up with the recording, so a request may start before the recording as
    long as the requested window overlaps it: the client's programme length
    when known, else ``DEFAULT_LEAD_SECONDS`` (never less than the DVR
    pre-roll / two minutes). The offset is then clamped to 0.
    """
    lead = max(_start_tolerance_seconds(), float(window_seconds or DEFAULT_LEAD_SECONDS))
    tolerance = timedelta(seconds=lead)
    candidates = (
        eligible_recordings_for_user(user)
        .filter(
            channel_id=channel.id,
            start_time__lte=requested_start + tolerance,
            end_time__gt=requested_start,
        )
        .order_by("-start_time", "-id")
    )
    for recording in candidates:
        source = resolve_recording_source(recording)
        if source is not None:
            return recording, source
    return None


def local_archive_days_by_channel(user, channel_ids=None, *, now=None):
    """``{channel_id: days}`` for channels with an eligible local recording.

    Days reach back to the oldest eligible recording (rounded up, 1..30).
    """
    from django.utils import timezone as dj_timezone

    now = now or dj_timezone.now()
    queryset = eligible_recordings_for_user(user).filter(
        end_time__gt=now - timedelta(days=MAX_ARCHIVE_DAYS),
        start_time__lte=now,
    )
    if channel_ids is not None:
        queryset = queryset.filter(channel_id__in=list(channel_ids))
    result = {}
    for recording in queryset.order_by("start_time", "id").only(
        "id", "channel_id", "start_time", "custom_properties",
    ):
        if recording.channel_id in result:
            continue
        if resolve_recording_source(recording) is None:
            continue
        age = (now - recording.start_time).total_seconds() / 86400.0
        result[recording.channel_id] = min(MAX_ARCHIVE_DAYS, max(1, math.ceil(age)))
    return result


def local_archive_windows(user, channel_id, *, now=None):
    """``[(start, end)]`` of eligible local recordings on one channel (for EPG)."""
    from django.utils import timezone as dj_timezone

    now = now or dj_timezone.now()
    queryset = eligible_recordings_for_user(user).filter(
        channel_id=channel_id,
        end_time__gt=now - timedelta(days=MAX_ARCHIVE_DAYS),
        start_time__lte=now,
    )
    return [
        (r.start_time, r.end_time)
        for r in queryset.only("id", "start_time", "end_time", "custom_properties")
        if resolve_recording_source(r) is not None
    ]


# --------------------------------------------------------------------------
# Response
# --------------------------------------------------------------------------

def _make_status_probe(recording_id):
    """Callable returning True once the capture is no longer running."""
    from django.db import close_old_connections
    from apps.channels.models import Recording

    state = {"checked": 0.0, "finished": False}

    def _probe():
        if state["finished"]:
            return True
        now = time.monotonic()
        if now - state["checked"] < STATUS_CHECK_SECONDS and state["checked"]:
            return False
        state["checked"] = now
        try:
            row = Recording.objects.filter(id=recording_id).values(
                "custom_properties", "end_time",
            ).first()
        except Exception:
            row = None
        finally:
            close_old_connections()
        if row is None:
            state["finished"] = True
        else:
            status = (row["custom_properties"] or {}).get("status")
            past_end = datetime.now(dt_timezone.utc) > row["end_time"] + timedelta(seconds=30)
            state["finished"] = status != STATUS_RECORDING or past_end
        return state["finished"]

    return _probe


def _make_viewer_keepalive(recording_id):
    """Refresh the DVR HLS viewer key so post-remux cleanup waits for us."""
    key = f"dvr:hls_viewer:{recording_id}"
    state = {"last": 0.0}

    def _keepalive():
        now = time.monotonic()
        if now - state["last"] < 5:
            return
        state["last"] = now
        try:
            from core.utils import RedisClient
            client = RedisClient.get_client(max_retries=1, retry_interval=0)
            if client is not None:
                client.set(key, "1", ex=VIEWER_KEY_TTL_SECONDS)
        except Exception:
            pass

    return _keepalive


def serve_local_catchup(request, user, channel, timestamp, client_duration_hint=None):
    """Return a streaming response from a local recording, or None to fall through.

    Callers must already have authorised *user* for *channel* (XC/native
    catch-up entry points do, via ``get_channel_for_user``).
    """
    from django.http import StreamingHttpResponse

    from .helpers import client_duration_to_window, parse_catchup_timestamp

    parsed = parse_catchup_timestamp(timestamp)
    if parsed is None:
        return None
    requested_start = parsed.replace(tzinfo=dt_timezone.utc)
    try:
        hint_window = client_duration_to_window(client_duration_hint)
        match = find_local_recording(
            user, channel, requested_start,
            window_seconds=hint_window * 60 if hint_window else None,
        )
    except Exception:
        logger.warning("Local catch-up lookup failed; falling through", exc_info=True)
        return None
    if match is None:
        return None
    recording, (kind, path) = match

    offset = max(0.0, (requested_start - recording.start_time).total_seconds())
    window_minutes = client_duration_to_window(client_duration_hint)
    duration = window_minutes * 60 if window_minutes else None

    logger.info(
        "Local catch-up: channel %s recording %s (%s) offset %.0fs user %s",
        channel.id, recording.id, kind, offset, getattr(user, "id", None),
    )
    if kind == "file":
        body = iter_ffmpeg_output(build_ffmpeg_args(path, offset, duration))
    else:
        following = kind == "hls"
        body = iter_hls_recording(
            path,
            offset,
            max_media_seconds=duration,
            is_finished=_make_status_probe(recording.id) if following else (lambda: True),
            keepalive=_make_viewer_keepalive(recording.id) if following else None,
            idle_after_finish=IDLE_AFTER_FINISH_SECONDS if following else 0,
        )
    response = StreamingHttpResponse(body, content_type="video/mp2t")
    response["Cache-Control"] = "no-store"
    response["X-Dispatcharr-Catchup-Source"] = "local-recording"
    return response
