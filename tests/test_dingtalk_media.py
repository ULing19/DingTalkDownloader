from __future__ import annotations

import json
import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from typing import Optional
from unittest import mock
from urllib.parse import parse_qs, urlparse

import dingtalk_media as media


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + box_type + payload


def _mp4_extended_box(box_type: bytes, payload: bytes) -> bytes:
    return b"\0\0\0\1" + box_type + (len(payload) + 16).to_bytes(8, "big") + payload


def _test_mp4(video_ms: int, audio_ms: Optional[int]) -> bytes:
    timescale = 1000

    def track(handler: bytes, duration: int) -> bytes:
        tkhd = _mp4_box(b"tkhd", b"\0" * 20 + duration.to_bytes(4, "big"))
        mdhd = _mp4_box(
            b"mdhd",
            b"\0" * 12
            + timescale.to_bytes(4, "big")
            + duration.to_bytes(4, "big"),
        )
        hdlr = _mp4_box(b"hdlr", b"\0" * 8 + handler)
        return _mp4_box(b"trak", tkhd + _mp4_box(b"mdia", mdhd + hdlr))

    total = max(video_ms, audio_ms or 0)
    mvhd = _mp4_box(
        b"mvhd",
        b"\0" * 12 + timescale.to_bytes(4, "big") + total.to_bytes(4, "big"),
    )
    tracks = track(b"vide", video_ms)
    if audio_ms is not None:
        tracks += track(b"soun", audio_ms)
    return _mp4_box(b"ftyp", b"isom\0\0\2\0isom") + _mp4_box(b"moov", mvhd + tracks) + _mp4_box(b"mdat", b"media")


class _FakeProcess:
    def __init__(self, stdout=b"{}", stderr=b"", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.commands = []

    def communicate(self, timeout=None):
        return self.stdout, self.stderr

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


class _FakeResponse:
    def __init__(self, chunks, headers=None):
        self._chunks = list(chunks)
        self.headers = headers or {}

    def read(self, size=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self):
        return None


class _HangingProcess(_FakeProcess):
    def __init__(self):
        super().__init__()
        self.terminated = False

    def communicate(self, timeout=None):
        if self.terminated:
            return b"", b""
        raise media.subprocess.TimeoutExpired("tool", timeout)

    def terminate(self):
        self.terminated = True
        self.returncode = -15


class DingtalkMediaTests(unittest.TestCase):
    def test_ffmpeg_hls_command_preserves_and_normalizes_timestamps(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            ffmpeg = root_path / "ffmpeg.exe"
            output = root_path / "output.mp4.part"
            ffmpeg.write_bytes(b"placeholder")
            output.write_bytes(b"mp4")
            with mock.patch.object(
                media.subprocess, "Popen", return_value=_FakeProcess()
            ) as popen:
                media._run_ffmpeg(
                    ffmpeg,
                    str(root_path / "playlist.m3u8"),
                    output,
                    None,
                    True,
                )

            command = popen.call_args.args[0]
            self.assertLess(command.index("-copyts"), command.index("-i"))
            self.assertLess(command.index("-start_at_zero"), command.index("-i"))
            self.assertNotIn("+genpts", command)
            self.assertEqual(command[command.index("-rw_timeout") + 1], "30000000")
            self.assertIn("-protocol_whitelist", command)
            self.assertIn("0:v:0?", command)
            self.assertIn("0:a:0?", command)
            self.assertEqual(
                command[command.index("-avoid_negative_ts") + 1], "make_zero"
            )
            self.assertEqual(command[command.index("-movflags") + 1], "+faststart")

    def test_mp4_timeline_flags_a_video_track_that_ends_early(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            normal = root_path / "normal.mp4"
            abnormal = root_path / "abnormal.mp4"
            normal.write_bytes(_test_mp4(10_000, 10_040))
            abnormal.write_bytes(_test_mp4(7_000, 10_000))

            timeline = media.inspect_mp4_av_timeline(normal)
            self.assertIsNotNone(timeline)
            assert timeline is not None
            self.assertAlmostEqual(timeline.video_end, 10.0)
            self.assertAlmostEqual(timeline.audio_end, 10.04)
            self.assertEqual(media.media_av_sync_warning(normal), "")
            self.assertIn("视频轨比音频早结束", media.media_av_sync_warning(abnormal))

    def test_mp4_timeline_supports_version_one_extended_boxes_and_edit_start(self):
        timescale = 1000

        def track(handler: bytes, duration: int, start_delay: int) -> bytes:
            tkhd = _mp4_box(
                b"tkhd",
                b"\1\0\0\0" + b"\0" * 24 + duration.to_bytes(8, "big"),
            )
            mdhd = _mp4_box(
                b"mdhd",
                b"\1\0\0\0"
                + b"\0" * 16
                + timescale.to_bytes(4, "big")
                + duration.to_bytes(8, "big"),
            )
            hdlr = _mp4_box(b"hdlr", b"\0" * 8 + handler)
            edits = (
                b"\0" * 4
                + (2).to_bytes(4, "big")
                + start_delay.to_bytes(4, "big")
                + (-1).to_bytes(4, "big", signed=True)
                + b"\0\1\0\0"
                + (duration - start_delay).to_bytes(4, "big")
                + (0).to_bytes(4, "big", signed=True)
                + b"\0\1\0\0"
            )
            return _mp4_box(
                b"trak",
                tkhd
                + _mp4_box(b"edts", _mp4_box(b"elst", edits))
                + _mp4_box(b"mdia", mdhd + hdlr),
            )

        mvhd = _mp4_box(
            b"mvhd",
            b"\1\0\0\0" + b"\0" * 16 + timescale.to_bytes(4, "big") + (10_000).to_bytes(8, "big"),
        )
        payload = _mp4_extended_box(
            b"moov", mvhd + track(b"vide", 10_000, 300) + track(b"soun", 10_000, 0)
        )
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "version1.mp4"
            path.write_bytes(payload + _mp4_box(b"mdat", b"media"))
            timeline = media.inspect_mp4_av_timeline(path)
            self.assertIsNotNone(timeline)
            assert timeline is not None
            self.assertAlmostEqual(timeline.video_start, 0.3)
            self.assertAlmostEqual(timeline.video_end, 10.0)
            self.assertIn("音视频起点相差", media.media_av_sync_warning(path))

    def test_require_av_warns_for_unreadable_or_single_track_mp4(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            broken = root_path / "broken.mp4"
            broken.write_bytes(b"\0\0\0\x20moovtruncated")
            single = root_path / "single.mp4"
            single.write_bytes(_test_mp4(10_000, None))
            self.assertEqual(media.media_av_sync_warning(broken), "")
            self.assertIn(
                "无法确认音视频轨完整性",
                media.media_av_sync_warning(broken, require_av=True),
            )
            self.assertIn(
                "无法确认音视频轨完整性",
                media.media_av_sync_warning(single, require_av=True),
            )

    def test_replay_rejects_truncated_media_box_and_each_missing_or_short_track(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "replay.mp4"
            for payload, reason in (
                (_test_mp4(10_000, 10_000)[:-1], "缺少可验证"),
                (_test_mp4(10_000, None), "缺少可验证"),
                (_test_mp4(10_000, 6_000), "时长短于"),
                (_test_mp4(6_000, 10_000), "时长短于"),
                (_test_mp4(6_000, 6_000), "时长短于"),
            ):
                path.write_bytes(payload)
                with self.subTest(reason=reason), self.assertRaisesRegex(media.MediaDownloadError, reason):
                    media.validate_replay_timeline(path, 10.0)
            path.write_bytes(_test_mp4(10_048, 10_020))
            media.validate_replay_timeline(path, 10.0)

    def test_external_process_timeout_is_actionable(self):
        process = _HangingProcess()
        with mock.patch.object(media.time, "monotonic", side_effect=[0.0, 2.0]):
            with self.assertRaises(media.MediaDownloadError) as raised:
                media._communicate(
                    process,
                    None,
                    timeout_seconds=1.0,
                    timeout_message="媒体解析超时，请重试",
                )
        self.assertEqual(str(raised.exception), "媒体解析超时，请重试")
        self.assertTrue(process.terminated)

    def test_classify_supported_url_kinds_and_normalize_yunpan(self):
        shanji = media.classify_dingtalk_url(
            "https://shanji.dingtalk.com/app/transcribes/abc_123#fragment"
        )
        self.assertEqual(shanji.kind, media.KIND_SHANJI)
        self.assertEqual(shanji.label, "钉钉闪记")
        self.assertNotIn("#fragment", shanji.normalized_url)

        yunpan = media.classify_dingtalk_url(
            "https://qr.dingtalk.com/page/yunpan?route=previewDentry&spaceId=42&fileId=99&type=file"
        )
        self.assertEqual(yunpan.kind, media.KIND_YUNPAN)
        self.assertEqual(
            yunpan.normalized_url,
            "https://alidocs.dingtalk.com/?route=previewDentry&spaceId=42&fileId=99&type=file",
        )

        live = media.classify_dingtalk_url(
            "https://n.dingtalk.com/dingding/live-room/index.html?roomId=r&liveUuid=u"
        )
        self.assertEqual(live.kind, media.KIND_LIVE)
        self.assertEqual(media.classify_dingtalk_url("https://example.com/?roomId=r&liveUuid=u").kind, media.KIND_UNKNOWN)

    def test_alidocs_uni_preview_uses_qr_backend_and_keeps_file_context(self):
        url = ("https://alidocs.dingtalk.com/uni-preview?extension=xlsx&bizType=document"
               "&cloudSpaceDentryId=99&previewAtta=2&cloudSpaceSpaceId=42&version=1"
               "&scene=universalSpace&mainsiteOrigin=mainsite&spaceId=42&fileSize=14370"
               "&dentryUuid=ExampleNode123456&fileId=99&utm_source=not-needed#preview")
        info = media.classify_dingtalk_url(url)
        self.assertEqual(info.kind, media.KIND_YUNPAN)
        parsed = urlparse(info.normalized_url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path),
                         ("https", "alidocs.dingtalk.com", "/uni-preview"))
        query = parse_qs(parsed.query)
        self.assertEqual(query, {"route": ["previewDentry"], "spaceId": ["42"], "fileId": ["99"],
                                "type": ["file"], "dentryUuid": ["ExampleNode123456"], "version": ["1"],
                                "scene": ["universalSpace"], "extension": ["xlsx"], "bizType": ["document"],
                                "fileSize": ["14370"], "previewAtta": ["2"]})
        self.assertEqual(media.classify_dingtalk_url(info.normalized_url), info)

    def test_uni_preview_aliases_work_without_optional_uuid_or_route(self):
        for fields in ("spaceId=42&fileId=99", "cloudSpaceSpaceId=42&cloudSpaceDentryId=99",
                       "SPACEID=42&FILEID=99", "spaceId=42&spaceId=42&fileId=99"):
            with self.subTest(fields=fields):
                info = media.classify_dingtalk_url("https://alidocs.dingtalk.com/uni-preview?" + fields)
                self.assertEqual(info.kind, media.KIND_YUNPAN)
                query = parse_qs(urlparse(info.normalized_url).query)
                self.assertEqual(query["spaceId"], ["42"])
                self.assertEqual(query["fileId"], ["99"])
                self.assertEqual(query["scene"], ["universalSpace"])

    def test_uni_preview_rejects_conflicting_ids_invalid_urls_and_missing_ids(self):
        base = "https://alidocs.dingtalk.com/uni-preview?"
        for url in (base + "spaceId=42&fileId=99&cloudSpaceDentryId=100",
                    base + "spaceId=42&fileId=99&spaceId=43",
                    base + "spaceId=42", base + "spaceId=42&fileId=",
                    base + "spaceId=42&fileId=../file",
                    base.replace("dingtalk.com", "dingtalk.com.evil.test") + "spaceId=42&fileId=99",
                    base.replace("https://", "https://user:secret@") + "spaceId=42&fileId=99",
                    base.replace(".com/", ".com:9000/") + "spaceId=42&fileId=99"):
            with self.subTest(url=url):
                self.assertEqual(media.classify_dingtalk_url(url).kind, media.KIND_UNKNOWN)

    def test_qr_preserves_known_preview_metadata_too(self):
        info = media.classify_dingtalk_url("https://qr.dingtalk.com/page/yunpan?route=previewDentry"
                                          "&spaceId=42&fileId=99&dentryUuid=ExampleNode123456&version=2")
        query = parse_qs(urlparse(info.normalized_url).query)
        self.assertEqual(query["dentryUuid"], ["ExampleNode123456"])
        self.assertEqual(query["version"], ["2"])

    def test_uni_preview_downloads_xlsx_bytes_via_existing_group_file_pipeline(self):
        # The parser's CDN URL may have no filename; original MIME/title must
        # retain xlsx bytes instead of sending this file through FFmpeg.
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
            archive.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')
        original = buffer.getvalue()
        payload = {"title": "示例表格.xlsx", "streams": {"default": {
            "format": "binary", "urls": ["https://cdn.example.test/download?id=original"]}}}
        response = _FakeResponse([original[:50], original[50:]], {
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Length": str(len(original))})
        url = "https://alidocs.dingtalk.com/uni-preview?spaceId=42&fileId=99&dentryUuid=ExampleNode123456&version=3&extension=xlsx"
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            engine, ffmpeg = root_path / "mediago.exe", root_path / "ffmpeg.exe"
            engine.touch()
            ffmpeg.touch()
            with mock.patch.object(media, "_run_mediago", return_value=payload) as parse, \
                 mock.patch.object(media, "urlopen", return_value=response), \
                 mock.patch.object(media, "_run_ffmpeg", side_effect=AssertionError("original files must not be converted")):
                title, output = media.download_resolved(url, media.KIND_YUNPAN, engine, ffmpeg,
                                                        {"account": "local-test-only"}, root_path / "out")
            self.assertEqual(title, "示例表格.xlsx")
            self.assertEqual(output.name, "示例表格.xlsx")
            self.assertEqual(output.read_bytes(), original)
            with zipfile.ZipFile(output) as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn("xl/workbook.xml", archive.namelist())
            sent_query = parse_qs(urlparse(parse.call_args.args[1]).query)
            self.assertEqual(sent_query["dentryUuid"], ["ExampleNode123456"])
            self.assertEqual(sent_query["version"], ["3"])
            self.assertFalse(parse.call_args.args[2].exists())  # temporary cookie file cleaned

    def test_cookie_context_is_temporary_and_rejects_control_values(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "cookies.json"
            source.write_text(json.dumps({"account": "safe-value", "bad": "x\nleak"}), encoding="utf-8")
            with media.temporary_netscape_cookie_file(source) as cookie_file:
                self.assertIsNotNone(cookie_file)
                cookie_path = Path(cookie_file)
                self.assertTrue(cookie_path.exists())
                text = cookie_path.read_text(encoding="utf-8")
                self.assertIn("account", text)
                self.assertIn("safe-value", text)
                self.assertNotIn("bad", text)
            self.assertFalse(cookie_path.exists())

    def test_title_dots_do_not_become_media_extensions(self):
        self.assertEqual(
            media._extension_for_media("Python 3.10", "", "", "mp4"),
            ".mp4",
        )
        self.assertEqual(
            media._extension_for_media("2026.08.17", "video/mp4", "", "bin"),
            ".mp4",
        )
        self.assertEqual(
            media._extension_for_media("课件.pdf", "", "", "pdf"),
            ".pdf",
        )

    def test_find_mediago_checks_app_directory_before_path(self):
        with tempfile.TemporaryDirectory() as root:
            executable = Path(root) / "mediago.exe"
            executable.write_bytes(b"placeholder")
            self.assertEqual(media.find_mediago(root), executable)

    def test_process_errors_keep_actionable_cspace_hints(self):
        self.assertEqual(
            media._classify_process_text("status=13023000 文件不存在或已删除"),
            "文件不存在或已删除",
        )
        self.assertEqual(
            media._classify_process_text("errorCode=13020005 你没有权限进行此操作"),
            "没有访问该文件或回放的权限",
        )
        self.assertEqual(
            media._classify_process_text("no playable media url in preview response"),
            "没有可下载媒体（请确认当前钉钉账号有访问权限，且文件未删除；部分文件仅支持在线预览）",
        )
        self.assertEqual(
            media._classify_process_text("no playable media url; reason=参数错误"),
            "没有可下载媒体（请确认当前钉钉账号有访问权限，且文件未删除；部分文件仅支持在线预览）",
        )
        self.assertEqual(
            media._classify_process_text("code=13020000 参数错误"),
            "链接参数无效或钉钉文件状态无法读取",
        )

    def test_resolve_returns_redacted_summary(self):
        payload = {
            "title": "课程标题",
            "streams": {
                "default": {
                    "quality": "best",
                    "format": "mp4",
                    "urls": ["https://cdn.example.test/video.mp4?signature=secret"],
                }
            },
        }
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            executable = root_path / "mediago.exe"
            executable.write_bytes(b"placeholder")
            cookie_file = root_path / "cookies.json"
            cookie_file.write_text(json.dumps({"account": "cookie-secret"}), encoding="utf-8")
            fake = _FakeProcess(json.dumps(payload).encode("utf-8"))
            with mock.patch.object(media.subprocess, "Popen", return_value=fake) as popen:
                summary = media.resolve_with_mediago(
                    "https://shanji.dingtalk.com/app/transcribes/abc",
                    executable,
                    cookie_file,
                )
            self.assertEqual(summary.title, "课程标题")
            self.assertEqual(summary.candidate_count, 1)
            rendered = repr(summary) + json.dumps(summary.as_dict(), ensure_ascii=False)
            self.assertNotIn("signature=secret", rendered)
            self.assertNotIn("cookie-secret", rendered)
            command = popen.call_args.args[0]
            self.assertIn("--dump-json", command)
            self.assertIn("--cookies", command)
            self.assertNotIn("cookie-secret", " ".join(map(str, command)))

    def test_download_direct_file_keeps_extension_from_content_type(self):
        payload = {
            "title": "资料",
            "streams": {
                "default": {
                    "format": "binary",
                    "urls": ["https://cdn.example.test/download?id=1"],
                }
            },
        }
        response = _FakeResponse([b"hello", b" world"], {"Content-Type": "application/pdf", "Content-Length": "11"})
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            mediago = root_path / "mediago.exe"
            ffmpeg = root_path / "ffmpeg.exe"
            mediago.write_bytes(b"placeholder")
            ffmpeg.write_bytes(b"placeholder")
            with mock.patch.object(media, "_run_mediago", return_value=payload), mock.patch.object(media, "urlopen", return_value=response):
                title, output = media.download_resolved(
                    "https://qr.dingtalk.com/page/yunpan?route=previewDentry&spaceId=1&fileId=2&type=file",
                    media.KIND_YUNPAN,
                    mediago,
                    ffmpeg,
                    None,
                    root_path / "out",
                )
            self.assertEqual(title, "资料")
            self.assertEqual(output.suffix, ".pdf")
            self.assertEqual(output.read_bytes(), b"hello world")
            self.assertFalse(Path(str(output) + ".part").exists())

    def test_download_direct_rejects_early_eof_when_length_is_known(self):
        payload = {
            "title": "截断文件",
            "streams": {
                "default": {
                    "format": "binary",
                    "urls": ["https://cdn.example.test/file.bin"],
                }
            },
        }
        response = _FakeResponse(
            [b"short"],
            {"Content-Type": "application/octet-stream", "Content-Length": "10"},
        )
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            mediago = root_path / "mediago.exe"
            ffmpeg = root_path / "ffmpeg.exe"
            mediago.write_bytes(b"placeholder")
            ffmpeg.write_bytes(b"placeholder")
            with mock.patch.object(
                media, "_run_mediago", return_value=payload
            ), mock.patch.object(media, "urlopen", return_value=response):
                with self.assertRaises(media.MediaDownloadError) as raised:
                    media.download_resolved(
                        "https://qr.dingtalk.com/page/yunpan?route=previewDentry&spaceId=1&fileId=2&type=file",
                        media.KIND_YUNPAN,
                        mediago,
                        ffmpeg,
                        None,
                        root_path / "out",
                    )
            self.assertEqual(str(raised.exception), "文件下载不完整，请重试")
            self.assertEqual(list((root_path / "out").glob("*.part")), [])

    def test_m3u8_playlist_is_temporary_and_converted_to_mp4(self):
        signed = "https://cdn.example.test/seg.ts?token=secret"
        payload = {
            "title": "闪记视频",
            "streams": {"default": {"format": "m3u8", "urls": [signed]}},
            "extra": {"m3u8_content": "#EXTM3U\n#EXTINF:1,\n" + signed + "\n#EXT-X-ENDLIST\n"},
        }
        seen_playlist = []

        def fake_ffmpeg(_ffmpeg, input_value, output_part, _stop, local_playlist):
            self.assertTrue(local_playlist)
            seen_playlist.append(Path(input_value))
            output_part.write_bytes(b"mp4")

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            mediago = root_path / "mediago.exe"
            ffmpeg = root_path / "ffmpeg.exe"
            mediago.write_bytes(b"placeholder")
            ffmpeg.write_bytes(b"placeholder")
            with mock.patch.object(media, "_run_mediago", return_value=payload), mock.patch.object(media, "_run_ffmpeg", side_effect=fake_ffmpeg):
                _, output = media.download_resolved(
                    "https://shanji.dingtalk.com/app/transcribes/abc",
                    media.KIND_SHANJI,
                    mediago,
                    ffmpeg,
                    None,
                    root_path / "out",
                )
            self.assertEqual(output.suffix, ".mp4")
            self.assertEqual(output.read_bytes(), b"mp4")
            self.assertTrue(seen_playlist)
            self.assertFalse(seen_playlist[0].exists())
            self.assertNotIn("secret", repr(media.ResolvedMedia("闪记视频", "m3u8", "shanji", 1, True)))

    def test_stop_event_removes_part_file(self):
        payload = {
            "title": "可取消文件",
            "streams": {"default": {"format": "bin", "urls": ["https://cdn.example.test/file.bin"]}},
        }
        stop = threading.Event()
        response = _FakeResponse([b"first", b"second"], {"Content-Type": "application/octet-stream", "Content-Length": "11"})

        def callback(status, progress, _message):
            if status == "下载中" and progress > 0:
                stop.set()

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            mediago = root_path / "mediago.exe"
            ffmpeg = root_path / "ffmpeg.exe"
            mediago.write_bytes(b"placeholder")
            ffmpeg.write_bytes(b"placeholder")
            with mock.patch.object(media, "_run_mediago", return_value=payload), mock.patch.object(media, "urlopen", return_value=response):
                with self.assertRaises(media.MediaDownloadError) as raised:
                    media.download_resolved(
                        "https://qr.dingtalk.com/page/yunpan?route=previewDentry&spaceId=1&fileId=2&type=file",
                        media.KIND_YUNPAN,
                        mediago,
                        ffmpeg,
                        None,
                        root_path / "out",
                        stop,
                        callback,
                    )
            self.assertEqual(str(raised.exception), "已取消")
            self.assertEqual(list((root_path / "out").glob("*.part")), [])


if __name__ == "__main__":
    unittest.main()
