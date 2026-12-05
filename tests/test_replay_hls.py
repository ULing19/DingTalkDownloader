from __future__ import annotations

import io
import math
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import dingtalk_media as media
import dingtalk_replay_hls as hls


CDN = "https://synthetic.alicdn.com"
PACKET = b"\x47" + b"\0" * 187


def playlist(signature: str = "old", *, numbers=(0, 1, 2), sequence=17, discontinuity=2) -> str:
    lines = ["#EXTM3U", f"#EXT-X-MEDIA-SEQUENCE:{sequence}"]
    for number in numbers:
        if number == discontinuity:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.extend(("#EXTINF:5.500,", f"{CDN}/part-{number}.ts?resource=full&auth_key={signature}"))
    return "\n".join(lines + ["#EXT-X-ENDLIST", ""])


class Response(io.BytesIO):
    def __init__(self, payload=PACKET * 3, *, length=None, content_range=None):
        super().__init__(payload)
        self.headers = {"Content-Length": str(len(payload) if length is None else length)}
        if content_range:
            self.headers["Content-Range"] = content_range

    def getcode(self):
        return 200


def http_error(code, headers=None):
    return HTTPError(CDN, code, "sample", headers or {}, None)


class ReplayHLSTests(unittest.TestCase):
    def test_only_retries_missing_segments_and_preserves_discontinuity(self):
        calls = Counter()

        def opener(request, **kwargs):
            parsed = urlsplit(request.full_url)
            signature = parse_qs(parsed.query)["auth_key"][0]
            segment = Path(parsed.path).stem
            calls[(segment, signature)] += 1
            self.assertNotIn("Cookie", request.headers)
            if segment != "part-0" and signature == "old":
                raise http_error(403)
            return Response()

        connection = mock.Mock()
        connection.open.side_effect = opener
        refresh = mock.Mock(return_value=playlist("new"))
        progress = mock.Mock()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(hls, "build_opener", return_value=connection):
            staging = Path(directory)
            periods = hls.stage_replay_periods(
                hls.parse_transport_stream_playlist(playlist()), staging, workers=2, refresh=refresh, progress=progress,
            )
            self.assertEqual([duration for _, duration in periods], [11.0, 5.5])
            self.assertEqual(sorted(p.name for p in staging.glob("*.ts")), [f"replay-{i:06}.ts" for i in range(3)])
            for manifest, _ in periods:
                self.assertNotIn("auth_key", manifest.read_text(encoding="utf-8"))
        refresh.assert_called_once_with()
        self.assertEqual(calls, {("part-0", "old"): 1, ("part-1", "old"): 1, ("part-1", "new"): 1, ("part-2", "new"): 1})
        self.assertEqual(progress.call_args_list, [mock.call(1, 3), mock.call(3, 3)])

    def test_playlist_changes_do_not_mix_sources(self):
        for modified in (
            playlist("new", numbers=(1, 0, 2)),
            playlist("new", sequence=18),
            playlist("new", discontinuity=1),
            playlist("new").replace("resource=full", "resource=preview"),
            playlist("new").replace("5.500", "5.499"),
        ):
            with self.subTest(modified=modified), tempfile.TemporaryDirectory() as directory, mock.patch.object(
                hls, "_download_segment", side_effect=hls._SegmentAuthorizationError,
            ) as download:
                with self.assertRaisesRegex(hls.LiveShareError, "播放列表已变化"):
                    hls.stage_replay_periods(
                        hls.parse_transport_stream_playlist(playlist()), Path(directory), workers=1,
                        refresh=lambda: modified,
                    )
                self.assertEqual(download.call_count, 1)

    def test_continued_denial_stops_even_when_other_parts_succeed(self):
        def download(segment, destination, opener, stop_event):
            if segment.sequence == 17:
                raise hls._SegmentAuthorizationError

        refresh = mock.Mock(return_value=playlist("new"))
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(hls, "_download_segment", side_effect=download):
            with self.assertRaisesRegex(hls.LiveShareError, "仍拒绝"):
                hls.stage_replay_periods(hls.parse_transport_stream_playlist(playlist()), Path(directory), workers=2, refresh=refresh)
        refresh.assert_called_once_with()

    def test_rate_limit_stops_without_refresh(self):
        for code, headers in ((429, {}), (403, {"Retry-After": "12"}), (403, {"X-Tengine-Error": "rate limited"})):
            with self.subTest(code=code, headers=headers), tempfile.TemporaryDirectory() as directory, mock.patch.object(
                hls, "build_opener",
            ) as factory:
                refresh = mock.Mock()
                factory.return_value.open.side_effect = http_error(code, headers)
                with self.assertRaisesRegex(hls.LiveShareError, "限制下载请求"):
                    hls.stage_replay_periods(hls.parse_transport_stream_playlist(playlist()), Path(directory), workers=1, refresh=refresh)
                refresh.assert_not_called()
                factory.return_value.open.assert_called_once()

    def test_retries_truncated_or_partial_http_and_never_saves_broken_ts(self):
        segment = hls.parse_transport_stream_playlist(playlist())[0]
        opener = mock.Mock()
        opener.open.side_effect = [Response(length=188 * 4), Response(content_range="bytes 0-563/752"), Response(b"x" * 188 * 3)]
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(hls.time, "sleep"):
            with self.assertRaisesRegex(hls.LiveShareError, "传输不完整"):
                hls._download_segment(segment, Path(directory) / "test.ts", opener, None)
            self.assertEqual(opener.open.call_count, 3)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_marked_gap_and_cancellation_do_not_write_manifests(self):
        with self.assertRaisesRegex(hls.LiveShareError, "缺失分片"):
            hls.parse_transport_stream_playlist(playlist().replace("#EXTINF:", "#EXT-X-GAP\n#EXTINF:", 1))
        event = threading.Event()
        event.set()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(hls, "_download_segment") as download:
            with self.assertRaisesRegex(hls.LiveShareError, "已取消"):
                hls.stage_replay_periods(hls.parse_transport_stream_playlist(playlist()), Path(directory), stop_event=event)
            self.assertEqual(list(Path(directory).iterdir()), [])
            download.assert_not_called()

    def test_discontinuous_ts_periods_remux_with_both_tracks(self):
        bundled = Path(__file__).resolve().parents[1] / "ffmpeg.exe"
        ffmpeg = bundled if bundled.is_file() else shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("FFmpeg is not available")
        ffmpeg = Path(ffmpeg)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            inputs = []
            for index, frequency in enumerate((880, 440)):
                clip = f"replay-{index}.ts"
                subprocess.run([
                    str(ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=128x72:rate=12", "-f", "lavfi", "-i", f"sine=frequency={frequency}",
                    "-t", "4", "-c:v", "libx264", "-c:a", "aac", "-f", "mpegts", str(target / clip),
                ], check=True, capture_output=True, timeout=30)
                manifest = target / f"playlist-{index}.m3u8"
                manifest.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n{clip}\n#EXT-X-ENDLIST\n", encoding="utf-8")
                inputs.append((manifest, 4.0))
            output = media._merge_replay_periods(inputs, ffmpeg, target, None)
            media.validate_replay_timeline(output, math.fsum(d for _, d in inputs))
            timeline = media.inspect_mp4_av_timeline(output)
            self.assertAlmostEqual(timeline.video_end, 8.0, delta=0.3)
            self.assertAlmostEqual(timeline.audio_end, 8.0, delta=0.3)
            subprocess.run([
                str(ffmpeg), "-v", "error", "-xerror", "-err_detect", "explode", "-i", str(output),
                "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough", "-enc_time_base:v", "demux",
                "-f", "null", "-",
            ], check=True, capture_output=True, timeout=30)
