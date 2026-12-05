"""Fetch all parts of an authorized DingTalk MPEG-TS replay before remuxing."""

from __future__ import annotations

import math
import errno
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import Request, build_opener

from dingtalk_live_share import ROOM_PAGE, LiveShareError, _NoRedirect, _trusted_media_url


@dataclass(frozen=True)
class ReplaySegment:
    url: str = field(repr=False)
    duration: float
    discontinuity: bool
    sequence: int

    @property
    def identity(self) -> tuple[str, str, tuple[tuple[str, str], ...], float, bool, int]:
        # Only the CDN's signature can change. Other query fields can identify content.
        address = urlsplit(self.url)
        query = tuple(
            (key, value) for key, value in parse_qsl(address.query, keep_blank_values=True)
            if key != "auth_key"
        )
        return address.netloc, address.path, query, self.duration, self.discontinuity, self.sequence


class _SegmentAuthorizationError(Exception):
    pass


def parse_transport_stream_playlist(playlist: str) -> tuple[ReplaySegment, ...]:
    """Parse a vetted VOD playlist, or return no segments for other formats."""
    segments = []
    duration = None
    discontinuity = False
    first_sequence = 0
    for line in playlist.splitlines():
        line = line.strip()
        if line.startswith(("#EXT-X-KEY:", "#EXT-X-MAP:", "#EXT-X-BYTERANGE:")):
            return ()
        if line == "#EXT-X-GAP":
            raise LiveShareError("钉钉播放列表标记了缺失分片，无法保存完整回放")
        if line == "#EXT-X-DISCONTINUITY":
            discontinuity = True
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                first_sequence = int(line.split(":", 1)[1])
                if first_sequence < 0 or segments:
                    raise ValueError
            except ValueError:
                raise LiveShareError("钉钉播放列表的起始片序无效") from None
        elif line.startswith("#EXTINF:"):
            if duration is not None:
                raise LiveShareError("钉钉播放列表的分片顺序无效")
            try:
                duration = float(line[8:].split(",", 1)[0])
                if not 0 < duration <= 3600:
                    raise ValueError
            except ValueError:
                raise LiveShareError("钉钉播放列表的分片时长无效") from None
        elif line and not line.startswith("#"):
            if duration is None:
                raise LiveShareError("钉钉播放列表缺少分片时长")
            if Path(urlsplit(line).path).suffix.lower() != ".ts":
                return ()
            segments.append(ReplaySegment(line, duration, discontinuity, first_sequence + len(segments)))
            duration = None
            discontinuity = False
    if duration is not None:
        raise LiveShareError("钉钉播放列表缺少分片地址")
    return tuple(segments)


def _check_cancelled(stop_event) -> None:
    if stop_event is not None and stop_event.is_set():
        raise LiveShareError("已取消")


def _download_segment(segment: ReplaySegment, destination: Path, opener, stop_event) -> None:
    if not _trusted_media_url(segment.url):
        raise LiveShareError("钉钉播放列表返回了不受支持的分片地址")
    request = Request(segment.url, headers={"Referer": ROOM_PAGE, "Accept-Encoding": "identity"})
    part = destination.with_suffix(".part")
    for attempt in range(3):
        _check_cancelled(stop_event)
        try:
            with opener.open(request, timeout=25) as response, part.open("wb") as stream:
                if response.getcode() != 200 or response.headers.get("Content-Range"):
                    raise ValueError("incomplete HTTP response")
                length = int(response.headers.get("Content-Length") or "0")
                received = 0
                while chunk := response.read(256 * 1024):
                    _check_cancelled(stop_event)
                    stream.write(chunk)
                    received += len(chunk)
            with part.open("rb") as stream:
                header = stream.read(188 * 3)
            aligned = all(header[i] == 0x47 for i in range(0, len(header), 188))
            if received < 188 or received % 188 or not aligned or (length and received != length):
                raise ValueError("incomplete MPEG-TS segment")
            part.replace(destination)
            return
        except HTTPError as exc:
            with exc:
                headers = exc.headers or {}
                reason = (headers.get("X-Tengine-Error") or "").lower()
                if exc.code == 429 or headers.get("Retry-After") or any(
                    marker in reason for marker in ("rate limit", "too many requests", "quota exceeded")
                ):
                    raise LiveShareError("钉钉暂时限制下载请求，请稍后重试") from None
                if exc.code in (401, 403):
                    raise _SegmentAuthorizationError from None
                if 400 <= exc.code < 500 and exc.code != 408:
                    raise LiveShareError(f"钉钉分片暂不可用（HTTP {exc.code}）") from None
        except OSError as exc:
            if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112):
                raise LiveShareError("保存目录磁盘空间不足，无法下载完整回放") from None
        except (HTTPException, ValueError):
            pass
        finally:
            part.unlink(missing_ok=True)
        if attempt < 2:
            delay = attempt + 1
            if stop_event is None:
                time.sleep(delay)
            elif stop_event.wait(delay):
                _check_cancelled(stop_event)
    raise LiveShareError("分片传输不完整，已重试 3 次")


def stage_replay_periods(
    segments: tuple[ReplaySegment, ...],
    directory: Path,
    *,
    stop_event=None,
    workers: int = 4,
    refresh: Callable[[], str] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> list[tuple[Path, float]]:
    """Stage each segment exactly once; refresh only rejected media authorization."""
    total = len(segments)
    identity = tuple(segment.identity for segment in segments)
    pending = deque(range(total))
    finished = 0
    awaiting_renewal = set()
    parallel = max(1, min(workers, 4, total))
    opener = build_opener(_NoRedirect())
    with ThreadPoolExecutor(max_workers=parallel, thread_name_prefix="dingtalk-segment") as pool:
        while pending:
            _check_cancelled(stop_event)
            batch = [pending.popleft() for _ in range(min(parallel, len(pending)))]
            futures = {
                index: pool.submit(_download_segment, segments[index], directory / f"replay-{index:06d}.ts", opener, stop_event)
                for index in batch
            }
            rejected = []
            for index, future in futures.items():
                try:
                    future.result()
                except _SegmentAuthorizationError:
                    rejected.append(index)
                except LiveShareError as exc:
                    raise LiveShareError(f"回放第 {index + 1}/{total} 段：{exc}") from None
            completed = len(batch) - len(rejected)
            finished += completed
            if completed and progress is not None:
                progress(finished, total)
            if rejected:
                if refresh is None or awaiting_renewal.intersection(rejected):
                    raise LiveShareError("钉钉仍拒绝回放分片授权，请检查当前账号的观看权限")
                renewed = parse_transport_stream_playlist(refresh())
                if tuple(segment.identity for segment in renewed) != identity:
                    raise LiveShareError("钉钉返回的播放列表已变化，请重新下载该回放")
                segments = renewed
                pending.extendleft(reversed(rejected))
            # A segment rejected after its one authorized refresh stays rejected.
            # Success on a different segment cannot grant it extra retries.
            awaiting_renewal = set(rejected)

    groups: list[list[tuple[str, float]]] = []
    for index, segment in enumerate(segments):
        if not groups or (segment.discontinuity and groups[-1]):
            groups.append([])
        groups[-1].append((f"replay-{index:06d}.ts", segment.duration))

    result = []
    for index, group in enumerate(groups):
        manifest = directory / f"period-{index}.m3u8"
        target = math.ceil(max(duration for _, duration in group))
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0"]
        for filename, duration in group:
            lines.extend((f"#EXTINF:{duration:.9f},", filename))
        lines.append("#EXT-X-ENDLIST")
        manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result.append((manifest, math.fsum(duration for _, duration in group)))
    return result
