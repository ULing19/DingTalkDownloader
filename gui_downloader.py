#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
钉钉媒体批量下载器 - 图形界面
支持：群直播回放、钉钉闪记、钉盘/群文件，以及文本/二维码批量导入。
群直播优先使用已授权的钉钉播放列表；闪记和钉盘/群文件继续使用 MediaGo。
"""

from __future__ import annotations

import hashlib
import errno
import os
import re
import sys
import queue
import shutil
import threading
import subprocess
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

from browser_support import (
    find_login_browser,
    launch_login_process,
    login_browser_from_path,
)
from dingtalk_media import (
    KIND_ALIDOCS,
    KIND_LIVE,
    KIND_LIVE_SHARE,
    KIND_SHANJI,
    KIND_UNKNOWN,
    KIND_YUNPAN,
    MediaDownloadError,
    classify_dingtalk_url,
    download_resolved,
    download_authorized_live,
    find_mediago,
    media_av_sync_warning,
    safe_output_stem,
    validate_replay_timeline,
)
from dingtalk_docs import DocumentBrowser, DocumentError, save_document_text
from dingtalk_live_share import (
    LiveShareCancelled, LiveShareError, LiveShareResolutionError, expand_live_share,
    fetch_live_share_info, is_live_share_url, resolve_live_share, validate_viewing_password,
)
from qr_support import qr_recovery_variants
from dingtalk_rpc import (
    DingTalkAuthenticationError,
    DingTalkRpcError,
    probe_dingtalk_session,
    get_live_record,
    list_live_records,
)
from dingtalk_titles import is_usable_replay_title
from dingtalk_replay_extractor import (
    DingTalkNotReadyError,
    IncompleteReplayListError,
    ReplayExtractionError,
    ReplayExtractionResult,
    atomic_write_links,
    extract_open_group_replays,
    find_open_group_renderers,
)
from replay_link_collector import (
    LINK_FILE_NAME,
    load_settings,
    remember_customer_root,
    resolve_customer_root,
    safe_group_folder_name,
    save_settings,
)
from session_support import (
    prepare_session_storage,
    resolve_session_paths,
    validate_dingtalk_session,
)
from updater import (
    CURRENT_VERSION,
    UpdateError,
    download_asset,
    fetch_latest_release,
    is_newer_version,
    launch_installer_update,
    spawn_portable_update,
)

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------

def _app_dir() -> Path:
    """开发环境用脚本目录；PyInstaller 打包后用 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _app_dir()
DEFAULT_SAVE = APP_DIR / "video"
SESSION_PATHS = resolve_session_paths(APP_DIR)
CONFIG_DIR = SESSION_PATHS.config_dir
CONFIG_FILE = SESSION_PATHS.config_file
COOKIES_FILE = SESSION_PATHS.cookies_file
COLLECTOR_SETTINGS = (
    Path(
        os.environ.get(
            "LOCALAPPDATA", str(Path.home() / "AppData" / "Local")
        )
    )
    / "DingTalkReplayLinkCollector"
    / "settings.json"
)
MAX_REPLAY_METADATA = 5000
_SINGLE_INSTANCE_HANDLE: Optional[int] = None


def _collection_io_error_message(error: OSError, stage: str) -> str:
    """Describe local storage failures without leaking paths or replay links."""

    winerror = getattr(error, "winerror", None)
    if isinstance(error, PermissionError) or winerror == 5:
        reason = "没有写入权限，请选择可写文件夹或关闭占用文件的程序。"
    elif error.errno == errno.ENOSPC or winerror in (39, 112):
        reason = "磁盘空间不足，请释放空间后重试。"
    elif error.errno == errno.EXDEV or winerror == 17:
        reason = "Windows 目录重定向导致跨磁盘替换失败，请反馈此错误码。"
    else:
        reason = "无法写入本地文件，请检查文件夹权限、磁盘状态或文件占用。"
    codes = []
    if isinstance(winerror, int):
        codes.append(f"WinError {winerror}")
    if isinstance(error.errno, int):
        codes.append(f"errno {error.errno}")
    suffix = f"（{'，'.join(codes)}）" if codes else ""
    return f"{stage}失败：{reason}{suffix}"


def _authorize_download_client() -> Tuple[bool, str]:
    """Run the potentially slow license request without leaking raw errors."""

    try:
        import license_client

        authorized, detail = license_client.authorize()
        return bool(authorized), str(detail or "授权校验失败")
    except Exception:
        return False, "授权校验发生错误，请稍后重试。"


def _activate_download_client(order_id: str) -> Tuple[bool, str]:
    try:
        import license_client

        authorized, detail = license_client.activate(order_id)
        detail = str(detail or "授权激活失败")
        if not authorized and any(
            marker in detail for marker in ("订单号", "兑换码", "闲鱼")
        ):
            detail = "激活码无效或尚未开通，请核对激活码或联系卖家。"
        return bool(authorized), detail
    except Exception:
        return False, "授权激活发生错误，请稍后重试。"


def _acquire_single_instance(
    name: str = r"Local\ULing19.DingTalkDownloader",
) -> bool:
    """Hold a Windows named mutex so two GUIs cannot race on one session."""

    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt":
        return True
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    handle = kernel32.CreateMutexW(None, False, name)
    last_error = ctypes.get_last_error()
    if not handle:
        return False
    if last_error == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _SINGLE_INSTANCE_HANDLE = int(handle)
    return True


def _release_single_instance() -> None:
    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt" or _SINGLE_INSTANCE_HANDLE is None:
        return
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_bool
    kernel32.CloseHandle(ctypes.c_void_p(_SINGLE_INSTANCE_HANDLE))
    _SINGLE_INSTANCE_HANDLE = None


def _terminate_process_tree(process: Any) -> None:
    """Terminate only the child process tree launched by this GUI."""

    try:
        if process.poll() is not None:
            return
    except Exception:
        return
    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                check=False,
            )
            if result.returncode == 0:
                return
        except Exception:
            pass
    try:
        process.terminate()
    except Exception:
        pass


def _probe_saved_session(cookies_path: Path) -> tuple[str, str]:
    """Return an actionable result without confusing network errors with logout."""

    try:
        probe_dingtalk_session(cookies_path)
    except DingTalkAuthenticationError as exc:
        return "authentication", str(exc)
    except DingTalkRpcError as exc:
        return "unavailable", str(exc)
    except Exception:
        return "unavailable", "无法连接钉钉登录校验接口"
    return "accepted", ""


def _resource_path(relative: str) -> Path:
    """Resolve a bundled resource in both source and PyInstaller one-file runs."""
    bundle_dir = Path(getattr(sys, "_MEIPASS", APP_DIR))
    return bundle_dir / relative


ICON_FILE = _resource_path("assets/download.ico")

DINGTALK_URL_RE = re.compile(
    r"https?://[^\s\"'<>\[\]()，。；！）】]*dingtalk\.com[^\s\"'<>\[\]()，。；！）】]*",
    re.IGNORECASE,
)
PROGRESS_RE = re.compile(
    r"Progress:.*?([\d.]+)%\s+Completed:\[\s*(\d+)\s*\]\s+Total:\[\s*(\d+)\s*\]",
    re.IGNORECASE,
)
TITLE_RE = re.compile(r"标题:\s*(.+)")
HANDLE_RE = re.compile(r"\[(\d+)\]\s*处理\s*URL:\s*(.+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
TASK_KIND_LABELS = {
    KIND_ALIDOCS: "文档",
    KIND_LIVE: "群回放",
    KIND_LIVE_SHARE: "直播分享",
    KIND_SHANJI: "闪记",
    KIND_YUNPAN: "群文件",
    KIND_UNKNOWN: "未知",
}


def find_godingtalk() -> Optional[Path]:
    patterns = [
        "GoDingtalk*.exe",
        "GoDingtalk*",
        "godingtalk*.exe",
    ]
    for pat in patterns:
        for p in sorted(APP_DIR.glob(pat), reverse=True):
            if p.is_file() and p.suffix.lower() in {".exe", ""}:
                return p
    return None


def find_ffmpeg() -> Optional[Path]:
    """在程序目录和 PATH 中查找 FFmpeg。"""
    for candidate in (APP_DIR / "ffmpeg.exe", APP_DIR / "ffmpeg"):
        if candidate.is_file():
            return candidate
    for name in ("ffmpeg.exe", "ffmpeg"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def _path_within(path: Path, root: Path) -> bool:
    """Return whether a resolved path stays below the configured root."""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False
    return True


def extract_urls_from_text(text: str) -> List[str]:
    found: List[str] = []
    seen: Set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for m in DINGTALK_URL_RE.finditer(line):
            u = m.group(0).rstrip(".,;\"'，。；！!：:）】")
            if u not in seen:
                seen.add(u)
                found.append(u)
    return found


def _try_decode_qr(detector, img) -> List[str]:
    """对单张图像尝试单码/多码识别，返回原始字符串列表。"""
    candidates: List[str] = []
    try:
        val, _, _ = detector.detectAndDecode(img)
        if val:
            candidates.append(val)
    except Exception:
        pass
    try:
        ok, decoded_info, _, _ = detector.detectAndDecodeMulti(img)
        if ok and decoded_info:
            candidates.extend([x for x in decoded_info if x])
    except Exception:
        pass
    return candidates


def _try_decode_pyzbar(img) -> List[str]:
    """Use the ZBar-backed decoder for screenshots with overlays or blur."""
    try:
        from pyzbar.pyzbar import decode as zbar_decode
    except Exception:
        return []

    try:
        decoded = zbar_decode(img)
    except Exception:
        return []

    values: List[str] = []
    for item in decoded or ():
        raw = getattr(item, "data", b"")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        raw = str(raw or "").strip()
        if raw:
            values.append(raw)
    return values


def decode_qr_images(paths: List[Path]) -> List[str]:
    """用 ZBar 和 OpenCV QRCodeDetector 识别图片中的二维码内容。"""
    import cv2
    import numpy as np

    detector = cv2.QRCodeDetector()
    urls: List[str] = []
    seen: Set[str] = set()

    for path in paths:
        try:
            data = np.fromfile(str(path), dtype=np.uint8)
            img = cv2.imdecode(data, cv2.IMREAD_COLOR)
            if img is None:
                continue

            # 过小二维码（尤其是钉钉分享卡片截图）放大后再识别。
            # 这类图片的二维码经常贴近截图内容边缘，实际静区不足；
            # 补一圈白边能让 OpenCV 的定位器稳定找到三个定位点。
            variants = [img]
            h, w = img.shape[:2]
            min_side = min(h, w)
            if min_side < 400:
                scaled = cv2.resize(img, None, fx=3, fy=3, interpolation=cv2.INTER_NEAREST)
                pad = max(4, int(round(min(scaled.shape[:2]) * 0.01)))
                variants.append(
                    cv2.copyMakeBorder(
                        scaled,
                        pad,
                        pad,
                        pad,
                        pad,
                        cv2.BORDER_CONSTANT,
                        value=(255, 255, 255),
                    )
                )
            if min(h, w) < 300:
                scale = max(2, int(400 / max(1, min(h, w))))
                variants.append(
                    cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
                )
            if min(h, w) < 800:
                variants.append(
                    cv2.resize(img, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
                )
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            variants.append(gray)
            variants.append(cv2.bitwise_not(gray))

            candidates: List[str] = []
            # ZBar is more tolerant of a play-button overlay in the middle of
            # a DingTalk live QR code. OpenCV remains the fallback for installs
            # where the optional ZBar DLL is unavailable.
            candidates.extend(_try_decode_pyzbar(img))
            for v in variants:
                if not candidates:
                    candidates.extend(_try_decode_pyzbar(v))
                candidates.extend(_try_decode_qr(detector, v))
                if candidates:
                    break

            if not candidates:
                for variant in qr_recovery_variants(img, detector):
                    candidates.extend(_try_decode_pyzbar(variant))
                    if not candidates:
                        candidates.extend(_try_decode_qr(detector, variant))
                    if candidates:
                        break

            for raw in candidates:
                raw = (raw or "").strip()
                if not raw:
                    continue
                extracted = extract_urls_from_text(raw)
                if extracted:
                    for u in extracted:
                        if u not in seen:
                            seen.add(u)
                            urls.append(u)
                elif raw.startswith("http") and raw not in seen:
                    seen.add(raw)
                    urls.append(raw)
        except Exception:
            print("二维码图片无法读取或识别", file=sys.stderr)
    return urls


def url_short_label(url: str) -> str:
    if classify_dingtalk_url(url).kind == KIND_ALIDOCS:
        return "钉钉文档（开始后读取标题，原文件优先）"
    if classify_dingtalk_url(url).kind == KIND_LIVE_SHARE:
        return "直播分享（开始下载时验证）"
    try:
        qs = parse_qs(urlparse(url).query)
        live = (qs.get("liveUuid") or [""])[0]
        room = (qs.get("roomId") or [""])[0]
        if live:
            return f"{room or '?'} / {live[:8]}…"
    except Exception:
        pass
    return url[:48] + ("…" if len(url) > 48 else "")


def compact_ui_text(value: str, limit: int) -> str:
    """Keep long titles and signed URLs inside fixed-width task rows."""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


GROUP_CID_RE = re.compile(r"[A-Za-z0-9_-]{1,160}")


def group_live_square_url(cid: str) -> str:
    """Build the DingTalk live-square URL for a remembered group CID."""

    value = str(cid or "").strip()
    if not GROUP_CID_RE.fullmatch(value):
        raise ValueError("群聊 ID 格式无效")
    return "https://n.dingtalk.com/dingding/group-live/index.html?" + urlencode(
        {"cid": value}
    )


# ---------------------------------------------------------------------------
# 任务模型
# ---------------------------------------------------------------------------

@dataclass
class TaskItem:
    url: str
    kind: str = KIND_UNKNOWN
    kind_label: str = TASK_KIND_LABELS[KIND_UNKNOWN]
    status: str = "等待中"  # 等待中 / 下载中 / 转换中 / 完成 / 需检查 / 失败 / 已取消
    title: str = ""
    progress: float = 0.0
    completed_seg: int = 0
    total_seg: int = 0
    message: str = ""
    index: int = 0
    group_name: str = ""
    replay_title: str = ""
    replay_timestamp: int = 0
    replay_cid: str = ""
    replay_title_verified: bool = False
    # 任务在解析列表中默认选中；取消选择只影响本次下载，不会删除链接。
    selected: bool = True


def make_task_item(
    url: str,
    index: int,
    group_name: str = "",
    replay_title: str = "",
    replay_timestamp: int = 0,
) -> TaskItem:
    info = classify_dingtalk_url(url)
    return TaskItem(
        url=url,
        group_name=str(group_name or "").strip(),
        replay_title=str(replay_title or "").strip(),
        replay_timestamp=int(replay_timestamp or 0),
        kind=info.kind,
        kind_label=TASK_KIND_LABELS.get(info.kind, info.label),
        index=index,
    )


def _task_output_title(task: TaskItem, title: str = "") -> str:
    """Prefer the exact DingTalk replay title for the downloaded file."""

    for candidate, from_metadata in ((task.replay_title, True), (title, False)):
        if _is_replay_title_for_task(task, candidate, from_metadata=from_metadata) or (
            task.kind not in {KIND_LIVE, KIND_LIVE_SHARE} and str(candidate or "").strip()
        ):
            return str(candidate).strip()
    if task.kind in {KIND_LIVE, KIND_LIVE_SHARE}:
        return "钉钉回放"
    return url_short_label(task.url)


def _is_replay_title_for_task(
    task: TaskItem, value: object, *, from_metadata: bool = False,
) -> bool:
    """Reject replay IDs and opaque link suffixes before using a video title."""
    if not is_usable_replay_title(value):
        return False
    text = str(value).strip()
    if task.kind not in {KIND_LIVE, KIND_LIVE_SHARE}:
        return True

    identity_text = re.sub(
        r"\.(?:mp4|mkv|ts|m3u8|mov|webm|m4v|flv|avi|wmv|m4a|mp3|aac|wav)$",
        "", text, flags=re.IGNORECASE,
    )
    compact = re.sub(r"[\s.…]+", "", identity_text).casefold()
    try:
        query = parse_qs(urlparse(_canonical_replay_url(task.url)).query)
        identifiers = {
            item.casefold()
            for item in (
                (query.get("roomId") or [""])[0],
                (query.get("liveUuid") or [""])[0],
            )
            if item
        }
        if compact in {re.sub(r"\s+", "", item).casefold() for item in identifiers}:
            return False
    except Exception:
        pass

    if compact == re.sub(r"[\s.…]+", "", url_short_label(task.url)).casefold():
        return False
    if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", identity_text):
        return False
    if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", identity_text):
        return False
    if not from_metadata and len(identity_text) >= 12 and re.fullmatch(r"[A-Za-z0-9_-]+", identity_text):
        transitions = sum(
            left.isdigit() != right.isdigit()
            for left, right in zip(identity_text, identity_text[1:])
        )
        if transitions >= 6:
            return False
    return True


def _task_display_title(task: TaskItem, title: str = "") -> str:
    """Show the discovered group in the task list without changing filenames."""

    base = _task_output_title(task, title)
    group = str(task.group_name or "").strip()
    return f"{group} - {base}" if group else base


def _retain_url_metadata(
    urls: Iterable[str], *metadata_maps: Dict[str, str]
) -> None:
    """Drop metadata for removed URLs while preserving current replay titles."""

    current_urls = {_canonical_replay_url(str(url)) for url in urls}
    for metadata in metadata_maps:
        for url in tuple(metadata):
            if _canonical_replay_url(url) not in current_urls:
                metadata.pop(url, None)


def _canonical_replay_url(url: str) -> str:
    """Normalize a live URL for local title metadata lookups.

    DingTalk copies may append ``cid``, tracking parameters, fragments, or use
    a different host casing.  The media URL itself is preserved for the
    downloader; only the metadata key is canonicalized so an extracted title
    cannot be lost when the user pastes the copied link later.
    """

    raw = str(url or "").strip()
    try:
        info = classify_dingtalk_url(raw)
        if info.kind != KIND_LIVE:
            return raw
        parsed = urlparse(info.normalized_url or raw)
        query = parse_qs(parsed.query, keep_blank_values=True)

        def first_value(name: str) -> str:
            wanted = name.casefold()
            for key, values in query.items():
                if key.casefold() == wanted and values:
                    value = str(values[0]).strip()
                    if value:
                        return value
            return ""

        room_id = first_value("roomId")
        live_uuid = first_value("liveUuid")
        if room_id and live_uuid:
            return (
                "https://n.dingtalk.com/dingding/live-room/index.html?"
                + urlencode({"roomId": room_id, "liveUuid": live_uuid})
            )
    except Exception:
        pass
    return raw.split("#", 1)[0]


def _replay_metadata_key(url: str) -> str:
    digest = hashlib.sha256(_canonical_replay_url(url).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _replay_group_cid(settings: Dict[str, object], url: str) -> str:
    metadata = settings.get("replay_metadata", {})
    item = metadata.get(_replay_metadata_key(url), {}) if isinstance(metadata, dict) else {}
    cid = str(item.get("cid") or "").strip() if isinstance(item, dict) else ""
    if not cid:
        for key, values in parse_qs(urlparse(url).query).items():
            if key.casefold() == "cid" and values:
                cid = str(values[0]).strip()
                break
    return cid if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", cid) else ""


def _metadata_value(metadata: Dict[str, str], url: str) -> str:
    """Return metadata for equivalent live-URL spellings.

    In-memory maps are populated by the collector and can therefore contain a
    URL copied before/after DingTalk appended a tracking query. Resolve the
    canonical form here instead of silently falling back to an engine title.
    """

    exact = str(metadata.get(url) or "").strip()
    if exact:
        return exact
    wanted = _canonical_replay_url(url)
    for candidate, value in metadata.items():
        if _canonical_replay_url(candidate) == wanted:
            text = str(value or "").strip()
            if text:
                return text
    return ""


def _set_metadata_value(metadata: Dict[str, str], url: str, value: str) -> None:
    """Replace all equivalent URL aliases so an old spelling cannot win later."""
    wanted = _canonical_replay_url(url)
    for candidate in tuple(metadata):
        if _canonical_replay_url(candidate) == wanted:
            metadata.pop(candidate, None)
    metadata[url] = value


def _replay_metadata_maps(
    settings: Dict[str, object], urls: Iterable[str] = (), include_dates: bool = False,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Resolve hashed local metadata for the supplied replay URLs."""

    group_names: Dict[str, str] = {}
    replay_titles: Dict[str, str] = {}
    replay_timestamps: Dict[str, int] = {}
    raw_metadata = settings.get("replay_metadata")
    if not isinstance(raw_metadata, dict):
        return (group_names, replay_titles, replay_timestamps) if include_dates else (group_names, replay_titles)
    for raw_url in dict.fromkeys(str(item or "").strip() for item in urls):
        if not raw_url or classify_dingtalk_url(raw_url).kind != KIND_LIVE:
            continue
        canonical_key = _replay_metadata_key(raw_url)
        raw_item = raw_metadata.get(canonical_key)
        if not isinstance(raw_item, dict):
            # 1.3.6 hashed the literal URL. Keep those entries readable after
            # upgrading to canonical keys (query order/casing may differ).
            legacy_digest = hashlib.sha256(raw_url.encode("utf-8")).hexdigest()
            raw_item = raw_metadata.get(f"sha256:{legacy_digest}")
        if not isinstance(raw_item, dict):
            # Read old plaintext-key settings once. A later collection save
            # rewrites current entries under non-reversible hash keys.
            raw_item = raw_metadata.get(_canonical_replay_url(raw_url))
            if not isinstance(raw_item, dict):
                raw_item = raw_metadata.get(raw_url)
        if not isinstance(raw_item, dict):
            continue
        group_name = str(raw_item.get("group_name") or "").strip()
        replay_title = str(raw_item.get("replay_title") or "").strip()
        if group_name and len(group_name) <= 256:
            group_names[raw_url] = group_name
        if replay_title and len(replay_title) <= 512:
            replay_titles[raw_url] = replay_title
        try:
            timestamp = int(raw_item.get("upload_timestamp") or 0)
        except (TypeError, ValueError):
            timestamp = 0
        if timestamp > 0:
            replay_timestamps[raw_url] = timestamp
    return (group_names, replay_titles, replay_timestamps) if include_dates else (group_names, replay_titles)


def _hydrate_replay_metadata(
    settings: Dict[str, object],
    urls: Iterable[str],
    group_names: Dict[str, str],
    replay_titles: Dict[str, str],
    replay_timestamps: Optional[Dict[str, int]] = None,
) -> None:
    """Merge persisted live metadata into the current in-memory maps."""

    current_urls = list(urls)
    if replay_timestamps is None:
        cached_groups, cached_titles = _replay_metadata_maps(settings, current_urls)
        cached_dates: Dict[str, int] = {}
    else:
        cached_groups, cached_titles, cached_dates = _replay_metadata_maps(
            settings, current_urls, include_dates=True
        )
    for url, value in cached_groups.items():
        if not _metadata_value(group_names, url):
            _set_metadata_value(group_names, url, value)
    for url, value in cached_titles.items():
        if not _metadata_value(replay_titles, url):
            _set_metadata_value(replay_titles, url, value)
    if replay_timestamps is not None:
        for url, value in cached_dates.items():
            replay_timestamps.setdefault(url, value)
        _retain_url_metadata(current_urls, group_names, replay_titles, replay_timestamps)
    else:
        _retain_url_metadata(current_urls, group_names, replay_titles)


def _remember_replay_metadata(
    settings: Dict[str, object],
    group_names: Dict[str, str],
    replay_titles: Dict[str, str],
    replay_timestamps: Optional[Dict[str, int]] = None,
    replay_cids: Optional[Dict[str, str]] = None,
) -> int:
    """Merge current replay metadata into the bounded local settings cache."""

    metadata: Dict[str, Dict[str, str]] = {}
    raw_metadata = settings.get("replay_metadata")
    if isinstance(raw_metadata, dict):
        for raw_key, raw_item in list(raw_metadata.items())[-MAX_REPLAY_METADATA:]:
            key = str(raw_key or "")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", key) or not isinstance(raw_item, dict):
                continue
            group_name = str(raw_item.get("group_name") or "").strip()
            replay_title = str(raw_item.get("replay_title") or "").strip()
            try:
                upload_timestamp = int(raw_item.get("upload_timestamp") or 0)
            except (TypeError, ValueError):
                upload_timestamp = 0
            item: Dict[str, str] = {}
            if group_name and len(group_name) <= 256:
                item["group_name"] = group_name
            if replay_title and len(replay_title) <= 512:
                item["replay_title"] = replay_title
            cid = str(raw_item.get("cid") or "").strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", cid):
                item["cid"] = cid
            if upload_timestamp > 0:
                item["upload_timestamp"] = upload_timestamp
            if item:
                metadata[key] = item

    ordered_urls = list(dict.fromkeys([
        *group_names,
        *replay_titles,
        *(replay_timestamps or {}),
        *(replay_cids or {}),
    ]))
    for url in ordered_urls:
        if classify_dingtalk_url(url).kind != KIND_LIVE:
            continue
        key = _replay_metadata_key(url)
        previous = metadata.pop(key, {})
        group_name = str(
            _metadata_value(group_names, url) or previous.get("group_name") or ""
        ).strip()
        replay_title = str(
            _metadata_value(replay_titles, url) or previous.get("replay_title") or ""
        ).strip()
        try:
            upload_timestamp = int(
                (replay_timestamps or {}).get(url)
                or previous.get("upload_timestamp")
                or 0
            )
        except (TypeError, ValueError):
            upload_timestamp = 0
        item: Dict[str, str] = {}
        if group_name and len(group_name) <= 256:
            item["group_name"] = group_name
        if replay_title and len(replay_title) <= 512:
            item["replay_title"] = replay_title
        cid = _metadata_value(replay_cids or {}, url) or str(previous.get("cid") or "")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,160}", cid):
            item["cid"] = cid
        if upload_timestamp > 0:
            item["upload_timestamp"] = upload_timestamp
        if item:
            metadata[key] = item
    if len(metadata) > MAX_REPLAY_METADATA:
        metadata = dict(list(metadata.items())[-MAX_REPLAY_METADATA:])
    settings["replay_metadata"] = metadata
    return len(metadata)


def _safe_output_stem(value: str, output_extension: str = "") -> str:
    return safe_output_stem(str(value or ""), output_extension)


_TITLE_DATE_RE = re.compile(
    r"(?<!\d)(20\d{2})[-年./_]?([01]\d)[-月./_]?([0-3]\d)(?:日)?(?!\d)"
)


def _format_replay_upload_date(timestamp: object, title: str = "") -> str:
    """Format the replay's source date; never substitute today's date."""

    try:
        value = int(str(timestamp or ""))
    except (TypeError, ValueError):
        value = 0
    if value:
        try:
            magnitude = abs(value)
            if magnitude >= 10**14:
                value //= 10**6
            elif magnitude >= 10**11:
                value //= 10**3
            date_value = datetime.fromtimestamp(value)
            if 2000 <= date_value.year <= 2100:
                return date_value.strftime("%Y%m%d")
        except (OverflowError, OSError, ValueError):
            pass
    match = _TITLE_DATE_RE.search(str(title or ""))
    if match:
        try:
            date_value = datetime.strptime("".join(match.groups()), "%Y%m%d")
            return date_value.strftime("%Y%m%d")
        except ValueError:
            pass
    return ""


def _metadata_timestamp(metadata: Dict[str, int], url: str) -> int:
    exact = metadata.get(url)
    if exact:
        return int(exact)
    wanted = _canonical_replay_url(url)
    for candidate, value in metadata.items():
        if _canonical_replay_url(candidate) == wanted:
            try:
                timestamp = int(value)
            except (TypeError, ValueError):
                continue
            if timestamp > 0:
                return timestamp
    return 0


@dataclass
class AppState:
    tasks: List[TaskItem] = field(default_factory=list)
    running: bool = False
    stop_flag: bool = False
    current_index: int = -1
    overall_done: int = 0
    overall_total: int = 0


# ---------------------------------------------------------------------------
# 下载工作线程：群回放优先 GoDingtalk 完整源，MediaGo 作为兼容回退
# ---------------------------------------------------------------------------

class DownloadWorker(threading.Thread):
    def __init__(
        self,
        godingtalk: Optional[Path],
        mediago: Optional[Path],
        ffmpeg: Optional[Path],
        tasks: List[TaskItem],
        save_dir: Path,
        cookies: Path,
        thread_count: int,
        event_q: queue.Queue,
        stop_event: threading.Event,
        video_workers: int = 1,
        config_file: Optional[Path] = None,
        login_browser_path: Optional[Path] = None,
        prefix_index: bool = False,
        prefix_date: bool = False,
        replay_metadata: Optional[Dict[str, object]] = None,
    ):
        super().__init__(daemon=True)
        self.godingtalk = godingtalk
        self.mediago = mediago
        self.ffmpeg = ffmpeg
        self.tasks = tasks
        self.save_dir = save_dir
        self.cookies = cookies
        self.thread_count = thread_count
        self.event_q = event_q
        self.stop_event = stop_event
        self.video_workers = max(1, min(8, int(video_workers or 1)))
        self.config_file = config_file
        self.login_browser_path = login_browser_path
        self.prefix_index = bool(prefix_index)
        self.prefix_date = bool(prefix_date)
        self.replay_metadata = replay_metadata or {}
        self._title_lock = threading.Lock()
        self._group_titles: Dict[str, Future] = {}
        # 多个视频可并行，但限制单个回放的并发分片数，减少超时和限流。
        self.live_thread_count = max(1, min(4, int(thread_count or 1)))
        self.godingtalk_http_timeout = 300
        self.godingtalk_max_attempts = 3
        self._process_lock = threading.Lock()
        self._current_process: Optional[subprocess.Popen] = None
        self._active_processes: Set[Any] = set()
        self._output_lock = threading.Lock()
        self._password_lock = threading.Lock()
        # MediaGo keeps a small amount of process-level state while resolving
        # CSpace/QR links. Running several qr.dingtalk.com jobs through the
        # parser at once can make earlier jobs fail while the last succeeds.
        self._yunpan_media_lock = threading.Lock()
        self._docs_lock = threading.Lock()
        self._docs_reader: Optional[DocumentBrowser] = None

    def emit(self, kind: str, **payload):
        self.event_q.put({"kind": kind, **payload})

    def cancel_current(self):
        """停止当前 GoDingtalk 进程；MediaGo/FFmpeg 由 stop_event 负责。"""
        self.stop_event.set()
        with self._process_lock:
            processes = list(self._active_processes)
            if self._current_process is not None:
                processes.append(self._current_process)
        seen: Set[int] = set()
        for proc in processes:
            if id(proc) in seen:
                continue
            seen.add(id(proc))
            _terminate_process_tree(proc)

    def _set_current_process(self, proc: Optional[subprocess.Popen]):
        with self._process_lock:
            self._current_process = proc

    def _register_process(self, proc: Any) -> None:
        with self._process_lock:
            self._active_processes.add(proc)
            self._current_process = proc

    def _unregister_process(self, proc: Any) -> None:
        with self._process_lock:
            self._active_processes.discard(proc)
            if self._current_process is proc:
                self._current_process = next(iter(self._active_processes), None)

    def run(self):
        try:
            self._run_downloads()
        finally:
            reader = getattr(self, "_docs_reader", None)
            if reader is not None:
                reader.close()

    def _run_downloads(self):
        self.save_dir.mkdir(parents=True, exist_ok=True)
        # Keep the original list positions so GUI progress events still update
        # the correct row when the user selects a non-contiguous subset.
        active_tasks = [
            (index, task) for index, task in enumerate(self.tasks) if task.selected
        ]
        total = len(active_tasks)
        done = 0
        warnings = 0
        if not active_tasks:
            self.emit("finished", done=0, total=0, warnings=0)
            return

        workers = min(self.video_workers, total)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dingtalk-video") as pool:
            futures: Dict[Future, int] = {
                pool.submit(self._run_task, index, task): index
                for index, task in active_tasks
            }
            for future in as_completed(futures):
                index = futures[future]
                task = self.tasks[index]
                try:
                    ok, title, message, needs_check = future.result()
                except LiveShareCancelled:
                    self.emit("task_update", index=index, status="已取消", message="已取消观看密码输入")
                    continue
                except Exception:
                    ok, title, message, needs_check = (
                        False,
                        "",
                        "任务执行失败，请查看日志",
                        False,
                    )
                if not ok and self.stop_event.is_set():
                    self.emit("task_update", index=index, status="已取消", message="用户停止")
                    continue
                if ok:
                    done += 1
                    if needs_check:
                        warnings += 1
                    self.emit(
                        "task_update",
                        index=index,
                        status="需检查" if needs_check else "完成",
                        progress=100.0,
                        title=title or task.title,
                        message=message or "下载完成",
                    )
                else:
                    self.emit(
                        "task_update",
                        index=index,
                        status="失败",
                        message=message or "未知错误",
                    )
                self.emit("overall", done=done, total=total, warnings=warnings)

        self.emit("finished", done=done, total=total, warnings=warnings)

    def _run_task(self, index: int, task: TaskItem):
        if self.stop_event.is_set():
            return False, "", "用户停止", False
        self.emit(
            "task_update",
            index=index,
            status="解析中",
            progress=0.0,
            message=f"正在解析{task.kind_label}…",
        )
        naming_warning = self._refresh_replay_title(index, task)
        if self.stop_event.is_set():
            return False, "", "用户停止", False
        self.emit("current", index=index)
        ok, title, message, needs_check = self._run_one(index, task)
        if task.replay_title_verified:
            naming_warning = ""
        elif ok and task.kind in {KIND_LIVE, KIND_LIVE_SHARE} and _task_output_title(task, title) == "钉钉回放":
            naming_warning = "；".join(part for part in (
                naming_warning, "未能获取实际回放名称，已用“钉钉回放”保存，可重新采集后重试",
            ) if part)
        if ok and naming_warning:
            message = "；".join(part for part in (message, naming_warning) if part)
            needs_check = True
        return ok, title, message, needs_check

    def _titles_for_group(self, cid: str):
        # Share one read-only list request between parallel videos in a group.
        with self._title_lock:
            future = self._group_titles.get(cid)
            owner = future is None
            if owner:
                future = Future()
                self._group_titles[cid] = future
        if owner:
            try:
                records = list_live_records(cid, self.cookies, timeout=8.0)
                future.set_result({record.live_uuid: record for record in records})
            except Exception:
                future.set_result({})
        return future.result()

    def _refresh_replay_title(self, index: int, task: TaskItem) -> str:
        """Prefer the current group-list name, matched by replay and room IDs."""
        task.replay_title_verified = False
        if task.kind != KIND_LIVE or not self.cookies.is_file():
            return ""
        query = parse_qs(urlparse(_canonical_replay_url(task.url)).query)
        room_id = (query.get("roomId") or [""])[0]
        live_uuid = (query.get("liveUuid") or [""])[0]
        if not room_id or not live_uuid:
            return ""
        self.emit("task_update", index=index, message="正在核对群内回放名称…")
        cid = task.replay_cid or _replay_group_cid(self.replay_metadata, task.url)
        room_record = None
        record = None
        if not cid:
            try:
                room_record = get_live_record(room_id, live_uuid, self.cookies)
                cid = room_record.cid
            except DingTalkRpcError:
                pass
        if cid and not self.stop_event.is_set():
            candidate = self._titles_for_group(cid).get(live_uuid)
            if candidate is not None and candidate.room_id == room_id:
                record = candidate
        if record is not None and _is_replay_title_for_task(task, record.title, from_metadata=True):
            title = record.title
        elif not _is_replay_title_for_task(task, task.replay_title, from_metadata=True):
            if room_record is None and not self.stop_event.is_set():
                try:
                    room_record = get_live_record(room_id, live_uuid, self.cookies)
                except DingTalkRpcError:
                    pass
            title = (
                room_record.title
                if room_record is not None and _is_replay_title_for_task(task, room_record.title, from_metadata=True)
                else ""
            )
        else:
            # A room's original broadcast title must not replace a known
            # group-list title when the current list could not be read.
            title = ""
        if is_usable_replay_title(title):
            task.replay_title = title.strip()
            task.replay_cid = cid
            task.replay_title_verified = record is not None and _is_replay_title_for_task(
                task, record.title, from_metadata=True,
            )
            self.emit(
                "task_update", index=index, replay_title=task.replay_title,
                replay_cid=cid, title=task.replay_title, message="已核对回放名称",
            )
            return "" if task.replay_title_verified else "群列表名称未能核对，已使用此回放的详情标题"
        return "群内名称核对失败，已保留已有标题；可重新采集群链接后重试"

    def _run_one(self, index: int, task: TaskItem):
        if task.kind == KIND_ALIDOCS:
            ok, title, message = self._run_alidocs(index, task)
            return ok, title, message, ok and bool(message)
        if task.kind == KIND_UNKNOWN:
            return False, "", "无法识别链接类型，请确认链接完整", False

        if task.kind == KIND_LIVE_SHARE:
            ok, title, message = self._run_live_share(index, task)
            return ok, title, message, ok and bool(message)

        if task.kind in {KIND_SHANJI, KIND_YUNPAN}:
            ok, title, message = self._run_mediago(index, task)
            return ok, title, message, ok and bool(message)

        if task.kind == KIND_LIVE:
            official_lookup_error = ""
            if self.ffmpeg is not None and self.ffmpeg.is_file():
                try:
                    ok, title, message = self._run_live_share(index, task, allow_legacy_resolver=True)
                    return ok, title, message, ok and bool(message)
                except LiveShareResolutionError as exc:
                    official_lookup_error = str(exc)
            if self.stop_event.is_set():
                return False, "", "已取消", False
            godingtalk_error = ""
            if self.godingtalk is not None and self.godingtalk.is_file():
                ok, title, godingtalk_error = self._run_godingtalk(index, task)
                if ok:
                    return True, title, godingtalk_error, bool(godingtalk_error)

                if any(marker in godingtalk_error for marker in ("19116", "19117", "观看密码")):
                    ok, title, message = self._run_live_share(index, task)
                    return ok, title, message, ok and bool(message)

                self.emit(
                    "task_update",
                    index=index,
                    status="解析中",
                    progress=0.0,
                    message="完整回放源不可用，正在尝试兼容引擎…",
                )

            if (
                self.mediago is not None
                and self.mediago.is_file()
                and self.ffmpeg is not None
                and self.ffmpeg.is_file()
            ):
                ok, title, media_error = self._run_mediago(index, task)
                if not ok and "观看密码" in media_error:
                    ok, title, message = self._run_live_share(index, task)
                    return ok, title, message, ok and bool(message)
                if ok or self.stop_event.is_set():
                    return ok, title, media_error, ok and bool(media_error)
                if godingtalk_error:
                    return False, title, f"完整引擎：{godingtalk_error}；兼容引擎：{media_error}", False
                return False, title, media_error, False

            return False, "", godingtalk_error or official_lookup_error or "未找到可用的群回放下载引擎", False

        return False, "", "该钉钉链接暂不支持", False

    def _request_viewing_password(self, index: int, message: str) -> Optional[str]:
        # Serialize dialogs for concurrent downloads. Stopping also releases
        # workers that are waiting for the dialog lock or for user input.
        while not self.stop_event.is_set():
            if self._password_lock.acquire(timeout=0.1):
                break
        else:
            raise LiveShareCancelled("已取消")
        replies: queue.Queue = queue.Queue(maxsize=1)
        try:
            if self.stop_event.is_set():
                raise LiveShareCancelled("已取消")
            self.emit("password_request", index=index, message=message, replies=replies)
            while not self.stop_event.is_set():
                try:
                    return replies.get(timeout=0.1)
                except queue.Empty:
                    continue
            raise LiveShareCancelled("已取消")
        finally:
            self._password_lock.release()

    def _run_live_share(self, index: int, task: TaskItem, *, allow_legacy_resolver: bool = False):
        from dingtalk_media import _load_flat_cookies

        password = ""
        may_use_legacy = False

        def request_password(message):
            nonlocal password
            value = self._request_viewing_password(index, message)
            password = value or ""
            return value

        try:
            replay_url = task.url
            if task.kind == KIND_LIVE:
                # Use the already-recognized room/UUID for older DingTalk URL
                # aliases, without sending the input URL or its extra fields.
                source = urlparse(task.url)
                query = parse_qs(source.query)
                room, uuid = (query.get("roomId") or [""])[0], (query.get("liveUuid") or [""])[0]
                replay_url = "https://n.dingtalk.com/dingding/live-room/index.html?" + urlencode(
                    {"roomId": room, "liveUuid": uuid},
                )
                if not uuid or not is_live_share_url(replay_url, include_complete=True):
                    raise LiveShareError("回放链接缺少有效直播间或回放标识")
            cookies = _load_flat_cookies(self.cookies) if self.cookies.exists() else {}
            try:
                media = resolve_live_share(
                    replay_url, cookies, password_prompt=request_password, stop_event=self.stop_event,
                )
            except LiveShareResolutionError:
                may_use_legacy = allow_legacy_resolver and not password
                raise

            def refresh_media():
                room_id, live_uuid = expand_live_share(media.canonical_url, stop_event=self.stop_event)
                return fetch_live_share_info(room_id, live_uuid, password, cookies)

            # Short/password shares may resolve to a replay with a newer group
            # name than the room's original title. Use the same naming path.
            naming_warning = ""
            if task.kind == KIND_LIVE_SHARE and classify_dingtalk_url(media.canonical_url).kind == KIND_LIVE:
                resolved_task = make_task_item(
                    media.canonical_url, task.index, task.group_name,
                    task.replay_title, task.replay_timestamp,
                )
                resolved_task.replay_cid = task.replay_cid or media.cid
                naming_warning = self._refresh_replay_title(index, resolved_task)
                if is_usable_replay_title(resolved_task.replay_title):
                    task.replay_title = resolved_task.replay_title
                    task.replay_cid = resolved_task.replay_cid
                    task.replay_title_verified = resolved_task.replay_title_verified
                if not self.cookies.is_file():
                    naming_warning = "未登录群列表，已使用分享详情标题或已有名称"
            self.emit("task_update", index=index, title=task.replay_title or media.title, message="已取得播放授权，正在读取回放分片…")
            title, output = download_authorized_live(
                media, self.ffmpeg or Path("__missing_ffmpeg__"), self.save_dir,
                self.stop_event,
                lambda status, progress, message: self.emit(
                    "task_update", index=index, status=status, progress=progress, message=message,
                ),
                refresh_media=refresh_media,
                segment_workers=self.live_thread_count,
            )
            output = self._apply_group_name(output, task, title)
            warning = media_av_sync_warning(output, require_av=True)
            return True, title, "；".join(part for part in (warning, naming_warning) if part)
        except LiveShareCancelled:
            raise
        except LiveShareResolutionError as exc:
            if may_use_legacy:
                raise
            return False, "", str(exc)
        except (LiveShareError, MediaDownloadError) as exc:
            return False, "", str(exc)
        except Exception:
            return False, "", "回放下载失败，请检查网络后重试"
        finally:
            password = ""

    def _run_alidocs(self, index: int, task: TaskItem):
        try:
            with self._docs_lock:
                if self._docs_reader is None:
                    browser = find_login_browser(self.login_browser_path)
                    if browser is None:
                        return False, "", "文档解析需要已安装 Microsoft Edge 或 Chrome，请通过软件打开浏览器登录"
                    self._docs_reader = DocumentBrowser(browser)
                reader = self._docs_reader
            result = reader.read(task.url, self.stop_event,
                lambda status, progress, message: self.emit(
                    "task_update", index=index, status=status, progress=progress, message=message))
            if self.stop_event.is_set():
                return False, "", "已取消"
            if result.file_url:
                # Exactly the same backend used by qr.dingtalk.com previews;
                # it preserves the original file's name, MIME, and extension.
                resolved = make_task_item(result.file_url, task.index, task.group_name)
                self.emit("task_update", index=index, message="已提取钉盘文件标识，开始获取原文件")
                original = self._run_mediago(index, resolved, session_cookies=result.session_cookies, original_document=True)
                if original[0] or not result.text:
                    return original
                if self.stop_event.is_set():
                    return False, "", "已取消"
                # Text is an explicitly requested fallback, never renamed as
                # an original office/PDF file or reported as an original file.
                self.emit("task_update", index=index, message="原文件未能取得，保存已读取的正文文本")
            self.emit("task_update", index=index, title=result.title, message="已读取在线文档正文")
            with self._output_lock:
                output = save_document_text(result, self.save_dir)
            self._apply_group_name(output, task, result.title)
            message = "已保存正文文本（非原始文件）；此节点未能取得原文件"
            if result.warning:
                message += "；" + result.warning
            return True, result.title, message
        except DocumentError as exc:
            return False, "", str(exc)
        except Exception:
            return False, "", "文档提取失败，请确认浏览器内能打开此链接后重试"

    def _run_mediago(self, index: int, task: TaskItem, *, session_cookies=None, original_document: bool = False):
        if self.mediago is None or not self.mediago.is_file():
            return False, "", "未找到 MediaGo 解析器"
        if self.ffmpeg is None or not self.ffmpeg.is_file():
            return False, "", "未找到 FFmpeg 转换工具"

        def progress_callback(status: str, progress: float, message: str):
            if self.stop_event.is_set():
                return
            display_status = (
                status if status in {"解析中", "下载中", "转换中", "完成"} else "下载中"
            )
            self.emit(
                "task_update",
                index=index,
                status=display_status,
                progress=progress,
                message=message,
            )

        # QR/钉盘 links are short-lived previews. Serialize only this parser
        # and retry transient parser/network failures so multiple QR tasks do
        # not collapse into the last successful task.
        attempts = 3 if task.kind == KIND_YUNPAN and not original_document else 1
        cookie_source = session_cookies if session_cookies is not None else (self.cookies if self.cookies.exists() else None)
        retry_markers = (
            "网络连接失败",
            "媒体解析超时",
            "文件下载请求失败",
            "解析结果中没有可下载媒体",
            "没有可下载媒体",
        )
        for attempt in range(1, attempts + 1):
            try:
                if task.kind == KIND_YUNPAN:
                    with self._yunpan_media_lock:
                        title, output = download_resolved(
                            url=task.url,
                            kind=task.kind,
                            mediago=self.mediago,
                            ffmpeg=self.ffmpeg,
                            cookies_json=cookie_source,
                            save_dir=self.save_dir,
                            stop_event=self.stop_event,
                            progress_cb=progress_callback,
                        )
                else:
                    title, output = download_resolved(
                        url=task.url,
                        kind=task.kind,
                        mediago=self.mediago,
                        ffmpeg=self.ffmpeg,
                        cookies_json=cookie_source,
                        save_dir=self.save_dir,
                        stop_event=self.stop_event,
                        progress_cb=progress_callback,
                    )
                output = self._apply_group_name(output, task, title)
                return True, title, media_av_sync_warning(
                    output,
                    require_av=task.kind == KIND_LIVE,
                )
            except MediaDownloadError as exc:
                message = str(exc)
                if (
                    task.kind != KIND_YUNPAN
                    or attempt >= attempts
                    or not any(marker in message for marker in retry_markers)
                    or self.stop_event.is_set()
                ):
                    return False, "", message
                self.emit(
                    "task_update",
                    index=index,
                    status="解析中",
                    progress=0.0,
                    message=f"二维码/群文件解析失败，正在重试（{attempt + 1}/{attempts}）…",
                )
                time.sleep(attempt)
            except Exception:
                return False, "", "媒体下载失败，请稍后重试"

        return False, "", "媒体下载失败，请稍后重试"

    def _next_output_path(self, source: Path, title: Optional[str] = None) -> Path:
        """Choose a non-destructive destination for an engine-produced file."""
        suffix = source.suffix
        stem = _safe_output_stem(
            title if title is not None else source.stem,
            suffix,
        )
        index = 0
        while True:
            if title is None and index == 0:
                candidate = self.save_dir / source.name
            else:
                numbered = stem if index == 0 else f"{stem} ({index})"
                candidate = self.save_dir / f"{numbered}{suffix}"
            try:
                if candidate.resolve() == source.resolve():
                    return source
            except OSError:
                pass
            if not candidate.exists() and not Path(str(candidate) + ".part").exists():
                return candidate
            index += 1

    def _prefixed_title(self, task: Optional[TaskItem], title: str) -> str:
        value = str(title or "").strip()
        if task is None:
            return value
        parts = []
        if self.prefix_index:
            parts.append(f"{task.index + 1:03d}")
        if self.prefix_date:
            upload_date = _format_replay_upload_date(
                task.replay_timestamp,
                value,
            )
            if upload_date:
                parts.append(upload_date)
        return "_".join(parts + [value]) if parts else value

    def _apply_group_name(self, source: Path, task: TaskItem, title: str = "") -> Path:
        """Apply discovered DingTalk naming metadata without overwriting."""

        group = str(task.group_name or "").strip()
        replay_title = str(task.replay_title or "").strip()
        if not (
            group or replay_title or self.prefix_index or self.prefix_date
            or task.kind in {KIND_LIVE, KIND_LIVE_SHARE}
        ) or not source.is_file():
            return source
        grouped_title = self._prefixed_title(task, _task_output_title(task, title or source.stem))
        with self._output_lock:
            destination = self._next_output_path(source, grouped_title)
            if destination == source:
                return source
            shutil.move(str(source), str(destination))
        return destination

    @staticmethod
    def _godingtalk_outputs(staging_dir: Path) -> List[Path]:
        return sorted(path for path in staging_dir.rglob("*") if path.suffix.lower() == ".mp4" and path.is_file())

    def _promote_godingtalk_outputs(
        self, staging_dir: Path, task: Optional[TaskItem] = None, title: str = ""
    ) -> List[Path]:
        """Move one GoDingtalk result out of its private staging directory."""
        moved: List[Path] = []
        for source in self._godingtalk_outputs(staging_dir):
            # Reserve and move while holding the worker-wide lock. Parallel
            # GoDingtalk processes must not select the same ``title.mp4``.
            with self._output_lock:
                grouped_title = None
                if task is not None and (
                    task.group_name or task.replay_title or self.prefix_index or self.prefix_date
                    or task.kind in {KIND_LIVE, KIND_LIVE_SHARE}
                ):
                    grouped_title = self._prefixed_title(task, _task_output_title(task, title or source.stem))
                destination = self._next_output_path(source, grouped_title)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(destination))
            moved.append(destination)
        return moved

    def _run_godingtalk(self, index: int, task_or_url: Any):
        if self.godingtalk is None:
            return False, "", "未找到 GoDingtalk 可执行文件"
        task = task_or_url if isinstance(task_or_url, TaskItem) else None
        url = task.url if task is not None else str(task_or_url)
        title = ""
        last_err = ""
        for attempt in range(1, self.godingtalk_max_attempts + 1):
            try:
                self.save_dir.mkdir(parents=True, exist_ok=True)
                staging_dir = Path(
                    tempfile.mkdtemp(prefix=".dingtalk-task-", dir=str(self.save_dir))
                )
            except OSError:
                return False, title, "无法创建临时保存目录"

            cmd = [
                str(self.godingtalk),
                "-url",
                url,
                "-saveDir",
                str(staging_dir),
                "-thread",
                str(self.live_thread_count),
                "-httpTimeout",
                str(self.godingtalk_http_timeout),
            ]
            if self.config_file is not None:
                cmd.extend(["-config", str(self.config_file)])
            # Always pass the same stable session path. If the file disappears,
            # GoDingtalk will write the replacement to this exact location.
            cmd.extend(["-cookies", str(self.cookies)])
            if self.login_browser_path is not None:
                cmd.extend(["-chromePath", str(self.login_browser_path)])

            proc = None
            cleanup_staging = True
            attempt_err = ""
            progress_seen = False
            progress_completed = 0
            progress_total = 0
            try:
                # Windows: 不弹黑窗
                creationflags = 0
                if sys.platform == "win32":
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(APP_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                )
            except Exception as exc:
                shutil.rmtree(staging_dir, ignore_errors=True)
                if attempt == self.godingtalk_max_attempts:
                    return False, title, f"启动失败: {exc}"
                last_err = f"启动失败: {exc}"
                continue

            self._register_process(proc)
            assert proc.stdout is not None
            buffer = ""
            try:
                while True:
                    if self.stop_event.is_set():
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return False, title, "已取消"

                    chunk = proc.stdout.read(256)
                    if not chunk:
                        if proc.poll() is not None:
                            break
                        continue

                    # 进度行用 \r 刷新
                    buffer += chunk
                    parts = re.split(r"[\r\n]+", buffer)
                    buffer = parts[-1]
                    lines = parts[:-1]

                    for raw_line in lines:
                        line = ANSI_RE.sub("", raw_line).strip()
                        if not line:
                            continue

                        m_title = TITLE_RE.search(line)
                        if m_title:
                            title = m_title.group(1).strip()
                            self.emit("task_update", index=index, title=title)
                            continue

                        m_prog = PROGRESS_RE.search(line)
                        if m_prog:
                            progress_seen = True
                            pct = float(m_prog.group(1))
                            progress_completed = int(m_prog.group(2))
                            progress_total = int(m_prog.group(3))
                            self.emit(
                                "task_update",
                                index=index,
                                status="下载中",
                                progress=pct,
                                completed_seg=progress_completed,
                                total_seg=progress_total,
                                message=f"分片 {progress_completed}/{progress_total}",
                            )
                            continue

                        if "正在转换" in line or "转换ts" in line.lower():
                            self.emit(
                                "task_update",
                                index=index,
                                status="转换中",
                                progress=100.0,
                                message="TS → MP4 转换中…",
                            )
                            continue

                        if "下载成功" in line or "转换完成" in line:
                            continue

                        if any(
                            k in line
                            for k in ("失败", "错误", "error", "Error", "登录", "cookie", "Cookie")
                        ):
                            # 过滤掉无害提示
                            if "警告" in line and "配置" in line:
                                continue
                            attempt_err = line

                        if line.startswith("[") and "处理 URL" in line:
                            continue

                code = proc.wait()
                incomplete = progress_seen and progress_total > 0 and progress_completed < progress_total
                if code == 0 and not incomplete:
                    try:
                        outputs = self._godingtalk_outputs(staging_dir)
                        if not outputs:
                            return False, title, "下载引擎未生成可校验的 MP4"
                        for output in outputs:
                            validate_replay_timeline(output)
                        moved = self._promote_godingtalk_outputs(staging_dir, task, title)
                    except MediaDownloadError as exc:
                        return False, title, str(exc)
                    except OSError:
                        cleanup_staging = False
                        return (
                            False,
                            title,
                            f"保存下载文件失败，未搬出的文件保留在：{staging_dir}",
                        )
                    if moved:
                        return True, title, "已保存，但兼容引擎无法核对完整播放列表，请按钉钉原播放时长确认"
                    attempt_err = "下载引擎未生成输出文件"
                elif incomplete:
                    attempt_err = f"分片下载不完整（{progress_completed}/{progress_total}）"

                last_err = attempt_err or f"进程退出码 {code}"
                lower = last_err.lower()
                non_retryable = any(
                    marker in lower
                    for marker in ("登录", "cookie", "权限", "unauthorized", "forbidden", "参数错误", "19116", "19117", "观看密码")
                )
                if attempt < self.godingtalk_max_attempts and not non_retryable:
                    self.emit(
                        "task_update",
                        index=index,
                        status="解析中",
                        progress=0.0,
                        message=f"第 {attempt} 次下载未完成，正在重试（最多 {self.godingtalk_max_attempts} 次）…",
                    )
                    continue
                return False, title, last_err
            finally:
                self._unregister_process(proc)
                if cleanup_staging:
                    shutil.rmtree(staging_dir, ignore_errors=True)

        return False, title, last_err or "下载失败"


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

def build_gui():
    import customtkinter as ctk
    from tkinter import BooleanVar, filedialog, messagebox, simpledialog

    global SESSION_PATHS, CONFIG_DIR, CONFIG_FILE, COOKIES_FILE

    # Opt into per-monitor DPI awareness before Tk creates any windows. This
    # keeps text and hit targets crisp on 125%/150%/200% displays while Tk and
    # CustomTkinter continue to scale their widgets normally.
    if sys.platform == "win32":
        try:
            import ctypes

            user32 = ctypes.windll.user32
            set_context = getattr(user32, "SetProcessDpiAwarenessContext", None)
            if set_context is not None:
                set_context(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
            else:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            # Older Windows builds may not expose either API; Tk still starts
            # with its compatible system-DPI behavior in that case.
            pass

    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")

    app = ctk.CTk()
    app.title("钉钉媒体批量下载器")
    scale = app._get_window_scaling()
    available_width = max(220, int(app.winfo_screenwidth() / scale) - 24)
    available_height = max(140, int(app.winfo_screenheight() / scale) - 80)
    app.geometry(f"{min(1120, available_width)}x{min(760, available_height)}")
    # Keep the logical minimum compact enough for 125%/150%/200% scaling and
    # small laptop displays. The action area wraps and the content scrolls,
    # so no control depends on fitting the entire form on screen at once.
    app.minsize(min(640, available_width), min(440, available_height))
    app.grid_columnconfigure(0, weight=1)
    app.grid_rowconfigure(0, weight=1)
    class ContentScrollFrame(ctk.CTkScrollableFrame):
        def _mouse_wheel_all(self, event):
            widget = event.widget
            while widget is not None and widget is not self:
                if isinstance(widget, (ctk.CTkScrollableFrame, ctk.CTkTextbox)):
                    return
                widget = getattr(widget, "master", None)
            super()._mouse_wheel_all(event)

    page = ContentScrollFrame(app, fg_color="transparent")
    page.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
    page.grid_columnconfigure(0, weight=1)
    try:
        if ICON_FILE.exists():
            app.iconbitmap(default=str(ICON_FILE))
    except Exception:
        # Some Tk builds do not support .ico; the executable icon still applies.
        pass

    session_migrated: tuple[str, ...] = ()
    session_fallback_used = False
    session_storage_error = ""
    try:
        session_preparation = prepare_session_storage(APP_DIR)
        # ``prepare_session_storage`` may select a per-user fallback when an
        # installed directory or redirected LOCALAPPDATA is not writable.
        # All subsequent login, probe, collection and download operations must
        # use the exact paths that were actually prepared.
        SESSION_PATHS = session_preparation.paths
        CONFIG_DIR = SESSION_PATHS.config_dir
        CONFIG_FILE = SESSION_PATHS.config_file
        COOKIES_FILE = SESSION_PATHS.cookies_file
        session_migrated = session_preparation.migrated_files
        session_fallback_used = session_preparation.fallback_used
    except OSError as exc:
        session_storage_error = str(exc)

    exe_path = find_godingtalk()
    mediago_path = find_mediago(APP_DIR)
    ffmpeg_path = find_ffmpeg()
    state = AppState()
    event_q: queue.Queue = queue.Queue()
    stop_event = threading.Event()
    worker: Optional[DownloadWorker] = None
    collector_running = False
    login_running = False
    license_check_running = False
    session_check_running = False
    update_running = False
    qr_running = False
    login_process: Optional[Any] = None
    closing = False
    url_group_names: Dict[str, str] = {}
    url_replay_titles: Dict[str, str] = {}
    url_replay_timestamps: Dict[str, int] = {}

    # ---------- 顶部工具栏 ----------
    top = ctk.CTkFrame(page, fg_color="transparent")
    top.grid(row=0, column=0, sticky="ew", padx=16, pady=(8, 4))

    title_lbl = ctk.CTkLabel(
        top,
        text="钉钉媒体批量下载",
        font=ctk.CTkFont(size=22, weight="bold"),
    )
    title_lbl.pack(side="left")

    available_engines = [
        name
        for name, path in (
            ("GoDingtalk", exe_path),
            ("MediaGo", mediago_path),
            ("FFmpeg", ffmpeg_path),
        )
        if path is not None
    ]
    exe_status = ctk.CTkLabel(
        top,
        text=("已找到: " + " / ".join(available_engines)) if available_engines else "未找到下载引擎",
        text_color="#7ddea0" if (exe_path or (mediago_path and ffmpeg_path)) else "#f07178",
        font=ctk.CTkFont(size=13),
    )
    exe_status.pack(side="right")

    # ---------- 配置区：分两行，避免窄屏/高缩放时控件互相挤压 ----------
    conf = ctk.CTkFrame(page)
    conf.grid(row=1, column=0, sticky="ew", padx=16, pady=4)

    ctk.CTkLabel(conf, text="保存目录").grid(row=0, column=0, padx=(12, 6), pady=10, sticky="w")
    save_var = ctk.StringVar(value=str(DEFAULT_SAVE))
    save_entry = ctk.CTkEntry(conf, textvariable=save_var, width=320)
    save_entry.grid(row=0, column=1, columnspan=4, padx=4, pady=10, sticky="ew")

    def browse_save():
        d = filedialog.askdirectory(initialdir=save_var.get() or str(DEFAULT_SAVE))
        if d:
            save_var.set(d)

    ctk.CTkButton(conf, text="浏览…", width=88, command=browse_save).grid(
        row=0, column=5, padx=(4, 12), pady=10
    )

    thread_label = ctk.CTkLabel(conf, text="分片线程")
    thread_label.grid(row=1, column=0, padx=(12, 6), pady=(0, 10), sticky="w")
    thread_var = ctk.StringVar(value="10")
    thread_entry = ctk.CTkEntry(conf, textvariable=thread_var, width=72)
    thread_entry.grid(row=1, column=1, padx=4, pady=(0, 10), sticky="w")

    video_label = ctk.CTkLabel(conf, text="同时下载")
    video_label.grid(row=1, column=2, padx=(24, 6), pady=(0, 10), sticky="w")
    video_var = ctk.StringVar(value="2")
    video_entry = ctk.CTkEntry(conf, textvariable=video_var, width=72)
    video_entry.grid(row=1, column=3, padx=4, pady=(0, 10), sticky="w")
    tuning_hint = ctk.CTkLabel(
        conf,
        text="数字越大占用的网络和磁盘资源越多",
        text_color="gray65",
        font=ctk.CTkFont(size=11),
    )
    tuning_hint.grid(row=1, column=4, columnspan=2, padx=(12, 12), pady=(0, 10), sticky="w")

    prefix_index_var = BooleanVar(value=False)
    prefix_date_var = BooleanVar(value=False)
    index_checkbox = ctk.CTkCheckBox(
        conf, text="文件名前附加序号", variable=prefix_index_var
    )
    index_checkbox.grid(row=2, column=0, columnspan=2, padx=(12, 6), pady=(0, 10), sticky="w")
    date_checkbox = ctk.CTkCheckBox(
        conf, text="文件名前附加日期", variable=prefix_date_var
    )
    date_checkbox.grid(row=2, column=2, columnspan=2, padx=(24, 6), pady=(0, 10), sticky="w")
    prefix_hint = ctk.CTkLabel(
        conf, text="示例：001_YYYYMMDD_课程标题.mp4（取回放上传日期）", text_color="gray65",
        font=ctk.CTkFont(size=11),
    )
    prefix_hint.grid(row=2, column=4, columnspan=2, padx=(12, 12), pady=(0, 10), sticky="w")

    conf.grid_columnconfigure(1, weight=1)
    conf.grid_columnconfigure(4, weight=1)

    # ---------- 主体：左输入 / 右任务 ----------
    body = ctk.CTkFrame(page, fg_color="transparent", height=380)
    body.grid(row=2, column=0, sticky="nsew", padx=16, pady=4)
    body.grid_propagate(False)
    body.grid_columnconfigure(0, weight=2)
    body.grid_columnconfigure(1, weight=3)
    body.grid_rowconfigure(0, weight=1)

    left = ctk.CTkFrame(body)
    left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
    left.grid_columnconfigure(0, weight=1)
    left.grid_rowconfigure(2, weight=1)

    ctk.CTkLabel(
        left,
        text="导入链接 / 二维码",
        font=ctk.CTkFont(size=15, weight="bold"),
    ).grid(row=0, column=0, sticky="w", padx=12, pady=(12, 4))

    hint = ctk.CTkLabel(
        left,
        text="支持群回放、直播分享、闪记、群文件和钉钉文档；alidocs 文件预览按群文件下载。",
        text_color="gray70",
        font=ctk.CTkFont(size=12),
        wraplength=360,
        justify="left",
        anchor="w",
    )
    hint.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))

    textbox = ctk.CTkTextbox(left, font=ctk.CTkFont(family="Consolas", size=13))
    textbox.grid(row=2, column=0, sticky="nsew", padx=12, pady=4)

    btn_row = ctk.CTkFrame(left, fg_color="transparent")
    btn_row.grid(row=3, column=0, sticky="ew", padx=12, pady=10)

    def add_urls(urls: List[str], source: str = "") -> int:
        existing = set(extract_urls_from_text(textbox.get("1.0", "end")))
        added = 0
        lines_to_append = []
        for u in urls:
            u = u.strip()
            if not u or u in existing:
                continue
            existing.add(u)
            lines_to_append.append(u)
            added += 1
        if lines_to_append:
            cur = textbox.get("1.0", "end").rstrip()
            prefix = ("\n" if cur else "") + ("\n".join(lines_to_append)) + "\n"
            textbox.insert("end", prefix)
        if source:
            log(f"从{source}导入 {added} 条新链接（去重后）")
        return added

    def import_txt():
        paths = filedialog.askopenfilenames(
            title="选择链接文本文件",
            filetypes=[("文本", "*.txt"), ("全部", "*.*")],
        )
        all_urls: List[str] = []
        for p in paths:
            try:
                content = Path(p).read_text(encoding="utf-8", errors="replace")
            except Exception:
                content = Path(p).read_text(encoding="gbk", errors="replace")
            all_urls.extend(extract_urls_from_text(content))
        n = add_urls(all_urls, "文本文件")
        if n == 0 and paths:
            messagebox.showinfo("导入", "未发现新的钉钉链接（可能已全部存在）")

    def import_qr():
        nonlocal qr_running
        if qr_running or state.running or collector_running or login_running or session_check_running or update_running:
            messagebox.showinfo("操作进行中", "请等待当前操作完成后再导入二维码。")
            return
        paths = filedialog.askopenfilenames(
            title="选择二维码图片",
            filetypes=[
                ("图片", "*.png;*.jpg;*.jpeg;*.bmp;*.webp;*.gif"),
                ("全部", "*.*"),
            ],
        )
        if not paths:
            return
        qr_running = True
        qr_button.configure(state="disabled", text="识别中…")
        refresh_action_states()

        def finish_qr(urls):
            nonlocal qr_running
            qr_running = False
            qr_button.configure(state="normal", text="导入二维码")
            refresh_action_states()
            n = add_urls(urls, f"二维码（{len(paths)} 张图）")
            if n == 0:
                messagebox.showinfo("二维码", "未识别到新链接。请确认图片清晰，且二维码指向支持的钉钉页面。")
            else:
                messagebox.showinfo("二维码", f"成功识别并添加 {n} 条链接；有观看密码的分享会在下载时提示输入。")

        def qr_worker():
            try:
                urls = decode_qr_images([Path(p) for p in paths])
            except Exception:
                urls = []
            schedule_ui(lambda: finish_qr(urls))

        threading.Thread(target=qr_worker, name="dingtalk-qr-import", daemon=True).start()

    def clear_input():
        textbox.delete("1.0", "end")

    import_button = ctk.CTkButton(btn_row, text="导入文本", command=import_txt, width=100)
    qr_button = ctk.CTkButton(btn_row, text="导入二维码", command=import_qr, width=100)
    clear_button = ctk.CTkButton(
        btn_row,
        text="清空",
        command=clear_input,
        width=70,
        fg_color="#444",
        hover_color="#555",
    )

    group_action_row = ctk.CTkFrame(left, fg_color="transparent")
    group_action_row.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 10))
    collector_btn = ctk.CTkButton(
        group_action_row,
        text="一键获取已打开群回放",
        width=190,
        fg_color="#2f7d67",
        hover_color="#256653",
    )
    collector_btn.pack(fill="x")
    collector_hint = ctk.CTkLabel(
        group_action_row,
        text="自动识别已加载群直播页，按群名保存",
        text_color="gray65",
        font=ctk.CTkFont(size=11),
        justify="left",
        anchor="w",
    )
    collector_hint.pack(fill="x", pady=(4, 0))

    # ---------- 右侧任务列表 ----------
    right = ctk.CTkFrame(body)
    right.grid(row=0, column=1, sticky="nsew")

    head = ctk.CTkFrame(right, fg_color="transparent")
    head.pack(fill="x", padx=12, pady=(12, 4))
    ctk.CTkLabel(
        head,
        text="下载任务",
        font=ctk.CTkFont(size=15, weight="bold"),
    ).pack(anchor="w")
    selection_tools = ctk.CTkFrame(head, fg_color="transparent")
    selection_tools.pack(anchor="w")
    select_all_btn = ctk.CTkButton(
        selection_tools,
        text="全选",
        width=54,
        height=24,
    )
    select_all_btn.pack(side="left", padx=(0, 4))
    select_none_btn = ctk.CTkButton(
        selection_tools,
        text="全不选",
        width=62,
        height=24,
        fg_color="#555",
        hover_color="#666",
    )
    select_none_btn.pack(side="left", padx=(0, 8))
    task_count_lbl = ctk.CTkLabel(head, text="0 项", text_color="gray70")
    task_count_lbl.pack(anchor="w")

    # 可滚动任务区
    task_scroll = ctk.CTkScrollableFrame(right, label_text="")
    task_scroll.pack(fill="both", expand=True, padx=8, pady=4)

    # 每行 UI 缓存
    row_widgets = []  # list of dicts

    def update_selection_summary() -> None:
        selected_count = sum(1 for task in state.tasks if task.selected)
        task_count_lbl.configure(
            text=f"{len(state.tasks)} 项，已选 {selected_count}"
        )

    def on_task_selection(index: int, variable: Any) -> None:
        if 0 <= index < len(state.tasks):
            state.tasks[index].selected = bool(variable.get())
            update_selection_summary()

    def set_all_selected(selected: bool) -> None:
        for index, task in enumerate(state.tasks):
            task.selected = bool(selected)
            if index < len(row_widgets):
                row_widgets[index]["selected_var"].set(task.selected)
        update_selection_summary()

    select_all_btn.configure(command=lambda: set_all_selected(True))
    select_none_btn.configure(command=lambda: set_all_selected(False))

    def rebuild_task_rows():
        for w in row_widgets:
            w["frame"].destroy()
        row_widgets.clear()
        for i, t in enumerate(state.tasks):
            fr = ctk.CTkFrame(task_scroll)
            fr.pack(fill="x", pady=4, padx=4)

            top_r = ctk.CTkFrame(fr, fg_color="transparent")
            top_r.pack(fill="x", padx=8, pady=(8, 2))

            selected_var = BooleanVar(value=bool(t.selected))
            selected_box = ctk.CTkCheckBox(
                top_r,
                text="",
                width=24,
                variable=selected_var,
                command=lambda index=i, variable=selected_var: on_task_selection(
                    index, variable
                ),
            )
            selected_box.pack(side="left", padx=(0, 2))

            idx_lbl = ctk.CTkLabel(
                top_r, text=f"#{i+1}", width=36, font=ctk.CTkFont(weight="bold")
            )
            idx_lbl.pack(side="left")

            kind_lbl = ctk.CTkLabel(
                top_r,
                text=t.kind_label,
                width=58,
                text_color="#8ab4f8" if t.kind != KIND_UNKNOWN else "#f07178",
                font=ctk.CTkFont(size=12, weight="bold"),
            )
            kind_lbl.pack(side="left", padx=(2, 4))

            name = _task_display_title(t, t.title)
            name_lbl = ctk.CTkLabel(
                fr, text=name, anchor="w", justify="left", wraplength=260, font=ctk.CTkFont(size=13)
            )
            name_lbl.pack(fill="x", padx=8, pady=(2, 4))
            def wrap_task_title(event, label=name_lbl):
                wrap = max(80, int(event.width / label._get_widget_scaling()) - 32)
                if label.cget("wraplength") != wrap:
                    label.configure(wraplength=wrap)

            fr.bind("<Configure>", wrap_task_title)

            status_lbl = ctk.CTkLabel(
                top_r, text=t.status, width=70, font=ctk.CTkFont(size=12)
            )
            status_lbl.pack(side="right")

            bar = ctk.CTkProgressBar(fr, height=10)
            bar.pack(fill="x", padx=8, pady=2)
            bar.set(max(0.0, min(1.0, t.progress / 100.0)))

            msg_lbl = ctk.CTkLabel(
                fr,
                text=compact_ui_text(t.message or t.url, 52),
                text_color="gray65",
                font=ctk.CTkFont(size=11),
                anchor="w",
            )
            msg_lbl.pack(fill="x", padx=8, pady=(0, 8))

            row_widgets.append(
                {
                    "frame": fr,
                    "selected": selected_box,
                    "selected_var": selected_var,
                    "kind": kind_lbl,
                    "name": name_lbl,
                    "status": status_lbl,
                    "bar": bar,
                    "msg": msg_lbl,
                }
            )
        update_selection_summary()

    def refresh_task_row(i: int):
        if i < 0 or i >= len(state.tasks) or i >= len(row_widgets):
            return
        t = state.tasks[i]
        w = row_widgets[i]
        w["selected_var"].set(bool(t.selected))
        name = _task_display_title(t, t.title)
        w["kind"].configure(
            text=t.kind_label,
            text_color="#8ab4f8" if t.kind != KIND_UNKNOWN else "#f07178",
        )
        w["name"].configure(text=name)
        color = {
            "等待中": "gray70",
            "解析中": "#e5c07b",
            "下载中": "#61afef",
            "转换中": "#c678dd",
            "完成": "#7ddea0",
            "需检查": "#e5c07b",
            "失败": "#f07178",
            "已取消": "gray55",
        }.get(t.status, "gray70")
        w["status"].configure(text=t.status, text_color=color)
        w["bar"].set(max(0.0, min(1.0, t.progress / 100.0)))
        detail = t.message
        if t.total_seg and t.status == "下载中":
            detail = f"{t.progress:.1f}%  ·  分片 {t.completed_seg}/{t.total_seg}"
        w["msg"].configure(text=compact_ui_text(detail or t.url, 52))

    # ---------- 底部控制 + 总进度 ----------
    bottom = ctk.CTkFrame(page)
    bottom.grid(row=3, column=0, sticky="ew", padx=16, pady=(4, 8))

    overall_lbl = ctk.CTkLabel(bottom, text="总进度: 就绪")
    overall_lbl.pack(anchor="w", padx=12, pady=(10, 2))
    overall_bar = ctk.CTkProgressBar(bottom, height=14)
    overall_bar.pack(fill="x", padx=12, pady=4)
    overall_bar.set(0)

    log_box = ctk.CTkTextbox(bottom, height=48, font=ctk.CTkFont(family="Consolas", size=12))
    log_box.pack(fill="x", padx=12, pady=6)

    def log(msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        log_box.insert("end", f"[{ts}] {msg}\n")
        log_box.see("end")

    ctrl = ctk.CTkFrame(app)
    ctrl.grid(row=1, column=0, sticky="ew", padx=12, pady=(4, 10))
    ctrl.grid_columnconfigure(0, weight=1, uniform="action-row")
    ctrl.grid_columnconfigure(1, weight=1, uniform="action-row")
    ctrl.grid_rowconfigure(0, weight=1)
    ctrl.grid_rowconfigure(1, weight=1)
    primary_ctrl = ctk.CTkFrame(ctrl, fg_color="transparent")
    secondary_ctrl = ctk.CTkFrame(ctrl, fg_color="transparent")

    start_btn = ctk.CTkButton(primary_ctrl, text="开始下载", width=120, height=36)
    stop_btn = ctk.CTkButton(
        primary_ctrl,
        text="停止",
        width=90,
        height=36,
        fg_color="#a33",
        hover_color="#c44",
        state="disabled",
    )
    parse_btn = ctk.CTkButton(primary_ctrl, text="解析到任务列表", width=130, height=36)
    open_btn = ctk.CTkButton(secondary_ctrl, text="打开保存目录", width=120, height=36)
    login_btn = ctk.CTkButton(
        secondary_ctrl, text="重新登录", width=100, height=36, fg_color="#555", hover_color="#666"
    )
    update_btn = ctk.CTkButton(
        secondary_ctrl,
        text="检查更新",
        width=100,
        height=36,
        fg_color="#0f766e",
        hover_color="#115e59",
    )

    def schedule_ui(callback, delay: int = 0) -> None:
        """Send worker results through the queue; only the GUI thread calls Tk."""

        if closing:
            return
        event_q.put(
            {
                "kind": "ui_callback",
                "callback": callback,
                "delay": max(0, int(delay)),
            }
        )

    def refresh_action_states() -> None:
        if closing:
            return
        busy = (
            state.running
            or collector_running
            or login_running
            or license_check_running
            or session_check_running
            or update_running
        )
        normal_or_disabled = "disabled" if busy or qr_running else "normal"
        start_btn.configure(state=normal_or_disabled)
        parse_btn.configure(state=normal_or_disabled)
        login_btn.configure(state=normal_or_disabled)
        collector_btn.configure(state=normal_or_disabled)
        update_btn.configure(state=normal_or_disabled)
        select_all_btn.configure(state=normal_or_disabled)
        select_none_btn.configure(state=normal_or_disabled)
        for row in row_widgets:
            row["selected"].configure(state=normal_or_disabled)
        stop_btn.configure(state="normal" if state.running else "disabled")

    def on_close() -> None:
        nonlocal closing, login_process
        if closing:
            return
        closing = True
        stop_event.set()
        if worker is not None:
            worker.cancel_current()
        process = login_process
        login_process = None
        if process is not None:
            _terminate_process_tree(process)
        try:
            app.destroy()
        except Exception:
            pass

    def _format_update_size(size: int) -> str:
        if size >= 1024 * 1024:
            return f"{size / (1024 * 1024):.1f} MB"
        return f"{max(1, size // 1024)} KB"

    def _update_kind() -> str:
        if not getattr(sys, "frozen", False):
            return "Setup"
        installed_marker = any(APP_DIR.glob("unins*.exe"))
        return "Setup" if installed_marker else "Portable"

    def _finish_update_download(asset_kind: str, downloaded: Path) -> None:
        nonlocal update_running
        try:
            if asset_kind == "Setup":
                launch_installer_update(downloaded)
                log("更新安装包已校验并启动；安装程序将保留视频和登录配置。")
                messagebox.showinfo("更新已启动", "安装程序已启动，关闭当前软件后按向导完成更新。")
            else:
                spawn_portable_update(
                    downloaded,
                    APP_DIR,
                    application_exe=Path(sys.executable),
                    wait_pid=os.getpid(),
                )
                log("绿色版更新已启动，程序退出后会自动替换文件并重启。")
                messagebox.showinfo("更新已启动", "软件将退出并完成绿色版更新，完成后自动重启。")
            schedule_ui(on_close, 300)
        except (UpdateError, OSError) as exc:
            update_running = False
            update_btn.configure(state="normal", text="检查更新")
            refresh_action_states()
            log(f"更新启动失败：{exc}")
            messagebox.showerror("更新失败", str(exc))

    def _download_update(info) -> None:
        nonlocal update_running
        asset_kind = _update_kind()
        try:
            asset = info.asset(asset_kind)
        except UpdateError as exc:
            update_running = False
            update_btn.configure(state="normal", text="检查更新")
            refresh_action_states()
            log(f"更新资产不可用：{exc}")
            messagebox.showerror("更新失败", str(exc))
            return

        log(f"正在下载 v{info.version} {asset_kind}（{_format_update_size(asset.size)}）…")
        last_percent = [-1]

        def progress(done: int, total: int) -> None:
            percent = int(done * 100 / max(1, total))
            if percent >= last_percent[0] + 5 or percent == 100:
                last_percent[0] = percent
                schedule_ui(lambda p=percent: update_btn.configure(text=f"更新 {p}%"))

        def worker() -> None:
            try:
                downloaded = download_asset(asset, progress=progress)
            except Exception as exc:
                schedule_ui(lambda error=exc: _update_download_failed(error))
                return
            schedule_ui(
                lambda path=downloaded, kind=asset_kind: _finish_update_download(kind, path)
            )

        threading.Thread(target=worker, name="dingtalk-update-download", daemon=True).start()

    def _update_download_failed(error: Exception) -> None:
        nonlocal update_running
        update_running = False
        update_btn.configure(state="normal", text="检查更新")
        refresh_action_states()
        log(f"更新下载失败：{error}")
        messagebox.showerror("更新失败", str(error))

    def check_updates(user_initiated: bool = True) -> None:
        nonlocal update_running
        if update_running:
            return
        if state.running:
            log("下载任务进行中，已跳过更新检查。")
            if user_initiated:
                messagebox.showwarning("任务进行中", "请先完成或停止当前下载，再检查更新。")
            return
        if collector_running or session_check_running:
            log("采集或登录会话校验进行中，已跳过更新检查。")
            if user_initiated:
                messagebox.showwarning("操作进行中", "请先等待当前操作完成，再检查更新。")
            return
        if login_running:
            log("登录授权进行中，已跳过更新检查。")
            if user_initiated:
                messagebox.showwarning("正在登录", "请先完成或取消登录授权，再检查更新。")
            return
        update_running = True
        update_btn.configure(state="disabled", text="检查中…")
        refresh_action_states()
        log("正在检查新版…")

        def worker() -> None:
            try:
                info = fetch_latest_release()
            except Exception as exc:
                schedule_ui(lambda error=exc: _update_check_failed(error, user_initiated))
                return
            schedule_ui(
                lambda release=info: _update_check_finished(release, user_initiated)
            )

        threading.Thread(target=worker, name="dingtalk-update-check", daemon=True).start()

    def _update_check_failed(error: Exception, user_initiated: bool) -> None:
        nonlocal update_running
        update_running = False
        update_btn.configure(state="normal", text="检查更新")
        refresh_action_states()
        log(f"更新检查失败：{error}")
        if user_initiated:
            messagebox.showerror("检查更新失败", str(error))

    def _update_check_finished(info, user_initiated: bool) -> None:
        nonlocal update_running
        update_running = False
        update_btn.configure(state="normal", text="检查更新")
        refresh_action_states()
        if not is_newer_version(info.version, CURRENT_VERSION):
            log(f"当前已是最新版本 v{CURRENT_VERSION}。")
            if user_initiated:
                messagebox.showinfo("检查更新", f"当前已是最新版本 v{CURRENT_VERSION}。")
            return
        asset_kind = _update_kind()
        try:
            asset = info.asset(asset_kind)
        except UpdateError as exc:
            log(f"发现 v{info.version}，但更新资产不可用：{exc}")
            if user_initiated:
                messagebox.showerror("更新失败", str(exc))
            return
        summary = info.name or f"DingTalkDownloader v{info.version}"
        prompt = (
            f"发现新版本 v{info.version}：{summary}\n\n"
            f"更新方式：{asset_kind}\n文件大小：{_format_update_size(asset.size)}\n\n"
            "是否下载并更新？（下载前会校验 SHA-256）"
        )
        log(f"发现新版本 v{info.version}，可更新资产：{asset.name}")
        if messagebox.askyesno("发现新版本", prompt):
            update_running = True
            update_btn.configure(state="disabled", text="准备更新…")
            refresh_action_states()
            _download_update(info)

    update_btn.configure(command=lambda: check_updates(True))

    # Use two independent button rows.  Each button expands inside its cell,
    # allowing Tk/CustomTkinter to reflow cleanly at high DPI and narrow widths.
    # The primary actions stay on the first row; utility actions stay together
    # on the second row instead of being clipped off the right edge.
    for column in range(3):
        primary_ctrl.grid_columnconfigure(column, weight=1, uniform="primary")
    for column in range(3):
        secondary_ctrl.grid_columnconfigure(column, weight=1, uniform="secondary")
    primary_ctrl.grid(row=0, column=0, columnspan=2, sticky="ew", padx=(0, 8), pady=(0, 6))
    secondary_ctrl.grid(row=1, column=0, columnspan=2, sticky="ew", padx=(0, 8))
    start_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
    stop_btn.grid(row=0, column=1, sticky="ew", padx=4)
    parse_btn.grid(row=0, column=2, sticky="ew", padx=(4, 0))
    open_btn.grid(row=0, column=0, sticky="ew", padx=(0, 4))
    login_btn.grid(row=0, column=1, sticky="ew", padx=4)
    update_btn.grid(row=0, column=2, sticky="ew", padx=(4, 0))

    layout_signature = None
    layout_pending = None

    def responsive_layout():
        nonlocal layout_signature, layout_pending
        layout_pending = None
        scaling = page._get_widget_scaling()
        width = max(260, int(app.winfo_width() / scaling) - 48)
        height = int(app.winfo_height() / scaling)
        signature = (width, height, scaling)
        if signature == layout_signature:
            return
        layout_signature = signature
        compact = width < 1000
        narrow = width < 520
        stacked = width < 820

        # Reflow descriptions rather than letting their requested widths
        # force the input fields and buttons beyond the right edge.
        title_lbl.pack_forget()
        exe_status.pack_forget()
        title_lbl.pack(anchor="w", side="top" if compact else "left")
        exe_status.pack(side="top" if compact else "right", anchor="w")
        exe_status.configure(wraplength=max(200, width - 24), justify="left")
        save_entry.configure(width=120)
        if compact:
            video_label.grid(row=2 if narrow else 1, column=0 if narrow else 2, columnspan=1, padx=(12, 6))
            video_entry.grid(row=2 if narrow else 1, column=1 if narrow else 3, columnspan=1)
            tuning_hint.grid(row=3 if narrow else 2, column=0, columnspan=6, sticky="ew")
            index_checkbox.grid(row=4 if narrow else 3, column=0, columnspan=6 if narrow else 2)
            date_checkbox.grid(row=5 if narrow else 3, column=0 if narrow else 2, columnspan=6 if narrow else 4, padx=(12, 6))
            prefix_hint.grid(row=6 if narrow else 4, column=0, columnspan=6, sticky="ew")
        else:
            video_label.grid(row=1, column=2, columnspan=1, padx=(24, 6))
            video_entry.grid(row=1, column=3, columnspan=1)
            tuning_hint.grid(row=1, column=4, columnspan=2, sticky="w")
            index_checkbox.grid(row=2, column=0, columnspan=2)
            date_checkbox.grid(row=2, column=2, columnspan=2, padx=(24, 6))
            prefix_hint.grid(row=2, column=4, columnspan=2, sticky="w")
        for label in (tuning_hint, prefix_hint):
            label.configure(wraplength=max(160, width - 48) if compact else 330, justify="left", anchor="w")
        overall_lbl.configure(wraplength=max(160, width - 48), justify="left")

        left.grid(row=0, column=0, columnspan=2 if stacked else 1, padx=(0, 0 if stacked else 8))
        right.grid(row=1 if stacked else 0, column=0 if stacked else 1, columnspan=2 if stacked else 1, pady=(8 if stacked else 0, 0))
        body.grid_rowconfigure(1, weight=1 if stacked else 0)
        # Reserve enough height for the import controls and their wrapped
        # descriptions; the outer content scrolls on shorter displays.
        body.configure(height=800 if stacked else max(380, height - 380))
        input_width = width - 36 if stacked else int(width * 0.4) - 40
        hint.configure(wraplength=max(160, input_width))
        collector_hint.configure(wraplength=max(160, input_width))
        import_columns = 2 if input_width < 310 else 3
        for column in range(3):
            btn_row.grid_columnconfigure(column, weight=1 if column < import_columns else 0, uniform="import" if column < import_columns else "")
        for index, button in enumerate((import_button, qr_button, clear_button)):
            button.configure(width=80)
            button.grid(row=index // import_columns, column=index % import_columns, sticky="ew", padx=3, pady=3)

        for frame, buttons, columns in (
            (primary_ctrl, (start_btn, stop_btn, parse_btn), 2 if width < 560 else 3),
            (secondary_ctrl, (open_btn, login_btn, update_btn), 2 if width < 600 else 3),
        ):
            action_font = ctk.CTkFont(size=11 if width < 340 else 13)
            for column in range(4):
                frame.grid_columnconfigure(column, weight=1 if column < columns else 0, uniform="actions" if column < columns else "", minsize=0)
            for index, button in enumerate(buttons):
                button.configure(width=110, height=24 if height < 300 else 36, font=action_font)
                button.grid(row=index // columns, column=index % columns, sticky="ew", padx=4, pady=2 if height < 300 else 3)
        primary_ctrl.grid_configure(padx=4, pady=(4, 0))
        secondary_ctrl.grid_configure(padx=4, pady=(0, 4))

    def request_layout(event=None):
        nonlocal layout_pending
        if event is not None and event.widget is not app:
            return
        if layout_pending is not None:
            app.after_cancel(layout_pending)
        layout_pending = app.after(40, responsive_layout)

    app.bind("<Configure>", request_layout, add="+")
    app.after_idle(responsive_layout)

    def parse_to_tasks():
        if (
            state.running
            or collector_running
            or login_running
            or session_check_running
            or update_running
        ):
            log("当前操作进行中，暂不能重新解析任务列表。")
            return
        urls = extract_urls_from_text(textbox.get("1.0", "end"))
        if not urls:
            messagebox.showwarning("提示", "未找到有效的钉钉链接")
            return
        _hydrate_replay_metadata(
            load_settings(COLLECTOR_SETTINGS),
            urls,
            url_group_names,
            url_replay_titles,
            url_replay_timestamps,
        )
        previous_selection = {task.url: task.selected for task in state.tasks}
        state.tasks = [
            make_task_item(
                u,
                i,
                _metadata_value(url_group_names, u),
                _metadata_value(url_replay_titles, u),
                _metadata_timestamp(url_replay_timestamps, u),
            )
            for i, u in enumerate(urls)
        ]
        for task in state.tasks:
            if task.url in previous_selection:
                task.selected = previous_selection[task.url]
        rebuild_task_rows()
        overall_lbl.configure(text=f"总进度: 0 / {len(state.tasks)}")
        overall_bar.set(0)
        counts = {
            label: sum(1 for task in state.tasks if task.kind_label == label)
            for label in TASK_KIND_LABELS.values()
        }
        summary = "、".join(f"{label} {count}" for label, count in counts.items() if count)
        log(f"已解析 {len(urls)} 条任务（{summary}）")

    def _collector_error_message(error: Exception, stage: str) -> str:
        if isinstance(error, DingTalkNotReadyError):
            return "请先在钉钉登录并打开需要采集的群直播页，切换到“全部”后重试。"
        if isinstance(error, IncompleteReplayListError):
            return str(error)
        if isinstance(error, ReplayExtractionError):
            return str(error)
        if isinstance(error, OSError):
            return _collection_io_error_message(error, stage)
        return "程序处理采集结果时发生错误，请重试；若仍出现请反馈日志时间。"

    def _collector_failed(error: Exception, stage: str = "处理采集结果") -> None:
        nonlocal collector_running
        collector_running = False
        collector_btn.configure(state="normal")
        refresh_action_states()
        message = _collector_error_message(error, stage)
        log(f"一键获取群链接失败：{message}（{type(error).__name__}）")
        messagebox.showerror("一键获取群链接失败", message)

    def _auto_collection_finished(
        results: List[ReplayExtractionResult], errors: List[str]
    ) -> None:
        nonlocal collector_running
        if not results:
            collector_running = False
            collector_btn.configure(state="normal")
            refresh_action_states()
            detail = "\n".join(errors[:5]) if errors else "没有找到仍打开的群直播广场。"
            log(f"一键采集未得到结果：{detail}")
            messagebox.showerror("一键采集失败", detail)
            return

        stage = "读取保存目录"
        try:
            settings = load_settings(COLLECTOR_SETTINGS)
            initial_directory = resolve_customer_root(settings) or Path.home()
            stage = "选择保存目录"
            selected = filedialog.askdirectory(
                parent=app,
                title="选择已打开群回放的保存根目录",
                initialdir=str(initial_directory),
                mustexist=True,
            )
            if not selected:
                raise ReplayExtractionError("已取消选择保存根目录，没有覆盖任何链接文件")
            stage = "保存采集配置"
            root_directory = remember_customer_root(
                Path(selected),
                settings,
                settings_path=COLLECTOR_SETTINGS,
            )

            saved = 0
            added = 0
            used_names: Dict[str, str] = {}
            for result in results:
                folder_name = safe_group_folder_name(result.group_name, result.cid)
                key = folder_name.casefold()
                previous_cid = used_names.get(key)
                if previous_cid and previous_cid != result.cid:
                    folder_name = f"{folder_name}（{result.cid}）"
                used_names[key] = result.cid
                group_directory = root_directory / folder_name
                stage = "创建群回放文件夹"
                group_directory.mkdir(parents=True, exist_ok=True)
                destination = group_directory / LINK_FILE_NAME
                stage = "保存回放链接"
                atomic_write_links(destination, result.urls)
                saved += 1
                label = result.group_name or f"群 {result.cid}"
                for link in result.links:
                    _set_metadata_value(url_group_names, link.url, label)
                    if link.title:
                        _set_metadata_value(url_replay_titles, link.url, link.title)
                    if link.upload_timestamp or link.timestamp:
                        url_replay_timestamps[link.url] = (
                            link.upload_timestamp or link.timestamp
                        )
                added += add_urls(result.urls, f"{label}回放")
                log(f"已保存“{label}”的 {len(result.links)} 条链接：{destination}")

            _remember_replay_metadata(
                settings,
                url_group_names,
                url_replay_titles,
                url_replay_timestamps,
                {link.url: result.cid for result in results for link in result.links},
            )
            stage = "保存回放名称配置"
            save_settings(settings, COLLECTOR_SETTINGS)
            collector_running = False
            collector_btn.configure(state="normal")
            refresh_action_states()
            parse_to_tasks()
            error_hint = f"；另有 {len(errors)} 个群失败" if errors else ""
            log(
                f"一键采集完成：成功 {saved} 个群、{sum(len(item.links) for item in results)} 条链接，"
                f"新增任务 {added}{error_hint}。"
            )
            messagebox.showinfo(
                "一键采集完成",
                f"成功采集 {saved} 个群，共 {sum(len(item.links) for item in results)} 条回放链接。\n"
                f"已按群名称保存到：{root_directory}"
                + (f"\n有 {len(errors)} 个群未完成，请查看日志。" if errors else ""),
            )
        except Exception as exc:
            _collector_failed(exc, stage)

    def auto_collect_open_groups() -> None:
        nonlocal collector_running
        if collector_running:
            return
        if state.running:
            messagebox.showwarning("任务进行中", "请先停止当前下载任务，再开始自动采集。")
            return
        if login_running or update_running or session_check_running:
            messagebox.showwarning("操作进行中", "请先完成登录、会话校验或更新，再开始自动采集。")
            return

        collector_running = True
        collector_btn.configure(state="disabled")
        refresh_action_states()
        log("正在自动发现当前登录态中已加载的群直播页；不会切换群聊或修改钉钉内容…")

        def worker() -> None:
            results: List[ReplayExtractionResult] = []
            errors: List[str] = []
            try:
                targets = find_open_group_renderers()
            except Exception as exc:
                schedule_ui(lambda error=exc: _auto_collection_finished([], [str(error)]))
                return

            seen_cids: Set[str] = set()
            for target in targets:
                if target.cid in seen_cids:
                    continue
                seen_cids.add(target.cid)
                try:
                    results.append(
                        extract_open_group_replays(
                            target,
                            cookies_path=COOKIES_FILE,
                        )
                    )
                except Exception as exc:
                    errors.append(f"群 {target.cid}：{exc}")
            schedule_ui(lambda: _auto_collection_finished(results, errors))

        threading.Thread(target=worker, name="dingtalk-auto-collector", daemon=True).start()

    def open_save_dir():
        d = Path(save_var.get() or DEFAULT_SAVE)
        d.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(d))  # type: ignore
        else:
            subprocess.Popen(["xdg-open", str(d)])

    def do_login(
        resume_download: bool = False,
        *,
        browser_override: Optional[Any] = None,
        attempted_browser_paths: Tuple[Path, ...] = (),
        force_cdp: bool = False,
    ):
        global SESSION_PATHS, CONFIG_DIR, CONFIG_FILE, COOKIES_FILE
        nonlocal login_running, login_process
        if not exe_path:
            messagebox.showerror("错误", "未找到 GoDingtalk 可执行文件")
            return
        if login_running:
            log("登录授权仍在进行，请在已打开的浏览器中完成授权。")
            return
        if state.running:
            messagebox.showwarning("任务进行中", "请先停止当前下载任务，再重新登录。")
            return
        if collector_running or session_check_running:
            messagebox.showwarning("操作进行中", "请先完成当前采集或会话校验，再重新登录。")
            return
        if update_running:
            messagebox.showwarning("更新进行中", "请先完成或取消更新，再重新登录。")
            return

        try:
            preparation = prepare_session_storage(APP_DIR)
            SESSION_PATHS = preparation.paths
            CONFIG_DIR = SESSION_PATHS.config_dir
            CONFIG_FILE = SESSION_PATHS.config_file
            COOKIES_FILE = SESSION_PATHS.cookies_file
        except OSError as exc:
            messagebox.showerror(
                "登录失败",
                "无法创建或写入登录会话目录。\n\n"
                f"{exc}\n\n"
                "请确认用户目录和磁盘空间可写后重试。",
            )
            return

        settings = load_settings(COLLECTOR_SETTINGS)
        configured_path = settings.get("login_browser_path")
        browser = browser_override
        if browser is None:
            browser = find_login_browser(
                configured_path if isinstance(configured_path, str) else None
            )
        if browser is None:
            messagebox.showinfo(
                "选择登录浏览器",
                "未自动找到 Microsoft Edge 或其他 Chromium 浏览器。\n\n"
                "请选择 Edge、Chrome 或其他 Chromium 内核浏览器的可执行文件。"
                "第三方浏览器是否可用取决于具体版本；Firefox 不支持此登录方式。",
            )
            initial_dir = (
                os.environ.get("PROGRAMFILES(X86)")
                or os.environ.get("PROGRAMFILES")
                or os.environ.get("LOCALAPPDATA")
                or str(APP_DIR)
            )
            selected = filedialog.askopenfilename(
                title="选择 Chromium 登录浏览器",
                initialdir=initial_dir,
                filetypes=[("浏览器程序", "*.exe"), ("所有文件", "*.*")],
            )
            if not selected:
                log("登录已取消：没有可用的 Chromium 浏览器。")
                return
            browser = login_browser_from_path(selected)
            if browser is None:
                messagebox.showerror(
                    "登录失败",
                    "所选程序不存在、无法访问，或不是受支持的 Chromium 浏览器。",
                )
                return

        can_fallback = not attempted_browser_paths
        attempted_with_current = (*attempted_browser_paths, browser.executable)

        def retry_with_fallback(detail: str) -> bool:
            if not can_fallback:
                return False
            fallback = find_login_browser(
                excluded_paths=attempted_with_current,
            )
            if fallback is None:
                return False
            log(
                f"{browser.display_name} 登录未能完成：{detail}；"
                f"将仅重试一次 {fallback.display_name}。"
            )
            do_login(
                resume_download,
                browser_override=fallback,
                attempted_browser_paths=attempted_with_current,
            )
            return True

        def remember_working_browser() -> None:
            settings["login_browser_path"] = str(browser.executable)
            try:
                save_settings(settings, COLLECTOR_SETTINGS)
            except OSError as exc:
                log(f"浏览器路径记忆失败，下次可能需要重新选择：{exc}")

        log(f"正在使用 {browser.display_name} 打开钉钉登录…")
        previous_cdp = os.environ.get("DTD_LOGIN_CDP")
        if force_cdp:
            os.environ["DTD_LOGIN_CDP"] = "1"
        try:
            login_process = launch_login_process(
                exe_path,
                browser,
                cwd=APP_DIR,
                config_file=CONFIG_FILE,
                cookies_file=COOKIES_FILE,
            )
        except Exception as exc:
            login_process = None
            if retry_with_fallback(str(exc) or "浏览器无法启动"):
                return
            messagebox.showerror("登录失败", str(exc))
            return
        finally:
            if previous_cdp is None:
                os.environ.pop("DTD_LOGIN_CDP", None)
            else:
                os.environ["DTD_LOGIN_CDP"] = previous_cdp

        process = login_process
        login_running = True
        login_btn.configure(state="disabled", text="登录中…")
        start_btn.configure(state="disabled")
        refresh_action_states()
        log("请在软件唤起的浏览器中完成授权；授权完成前无需再次点击下载。")

        def finish_login(return_code: int, probe_result: tuple[str, str]) -> None:
            nonlocal login_running, login_process
            login_running = False
            login_process = None
            login_btn.configure(state="normal", text="重新登录")
            refresh_action_states()
            if not state.running:
                start_btn.configure(state="normal")
            status = validate_dingtalk_session(COOKIES_FILE)
            if return_code == 0 and status.valid:
                remember_working_browser()
            if return_code == 0 and status.valid and probe_result[0] == "accepted":
                log("登录授权完成，会话已保存；后续下载会复用该会话。")
                if resume_download:
                    log("正在继续刚才的下载任务…")
                    schedule_ui(lambda: start_download(session_checked=True), 50)
                else:
                    messagebox.showinfo("登录成功", "授权状态已保存，可以开始下载。")
                return

            process_detail = str(getattr(process, "error", "") or "").strip()
            if process_detail:
                detail = process_detail
            elif not status.valid:
                detail = status.reason
            elif return_code != 0:
                detail = f"登录引擎退出码 {return_code}"
            else:
                detail = probe_result[1]
            if return_code != 0 and not force_cdp:
                log("原生登录窗口未完成，正在自动切换备用授权窗口…")
                do_login(
                    resume_download,
                    browser_override=browser,
                    attempted_browser_paths=attempted_with_current,
                    force_cdp=True,
                )
                return
            if return_code != 0 and retry_with_fallback(detail):
                return
            log(f"登录未完成：{detail}")
            if probe_result[0] == "unavailable":
                messagebox.showerror(
                    "登录状态暂无法校验",
                    f"会话已写入，但{detail}。\n\n请检查网络后再点“开始下载”；软件不会循环要求登录。",
                )
            else:
                messagebox.showerror(
                    "登录未完成",
                    f"{detail}。\n\n请在软件唤起的授权窗口内完成登录；其他已打开的浏览器无需关闭。",
                )

        def wait_for_login() -> None:
            try:
                return_code = int(process.wait()) if process is not None else -1
            except Exception:
                return_code = -1
            status = validate_dingtalk_session(COOKIES_FILE)
            process_error = str(getattr(process, "error", "") or "").strip()
            probe_result = (
                _probe_saved_session(COOKIES_FILE)
                if return_code == 0 and status.valid
                else ("invalid", process_error or status.reason)
            )
            try:
                schedule_ui(
                    lambda code=return_code, result=probe_result: finish_login(code, result)
                )
            except Exception:
                pass

        threading.Thread(
            target=wait_for_login,
            name="dingtalk-login-monitor",
            daemon=True,
        ).start()

    def start_download(*, session_checked: bool = False, license_checked: bool = False):
        nonlocal worker, license_check_running, session_check_running
        if state.running:
            return
        if qr_running:
            log("二维码正在识别，请稍候。")
            return
        if login_running:
            messagebox.showinfo("正在登录", "请先在软件唤起的浏览器中完成授权。")
            return
        if license_check_running:
            log("正在校验下载授权，请稍候…")
            return
        if update_running:
            messagebox.showwarning("正在检查更新", "请等待更新检查或下载完成后再开始任务。")
            return
        if collector_running:
            messagebox.showwarning("正在采集", "请等待一键采集完成后再开始下载。")
            return

        urls = extract_urls_from_text(textbox.get("1.0", "end"))
        if not urls:
            messagebox.showwarning("提示", "请先输入或导入钉钉链接")
            return

        # Users may restart the GUI and click "开始下载" directly, without
        # pressing "解析到任务列表" first. Restore cached group/title metadata
        # so that direct starts keep the same names as the collection flow.
        _hydrate_replay_metadata(
            load_settings(COLLECTOR_SETTINGS),
            urls,
            url_group_names,
            url_replay_titles,
            url_replay_timestamps,
        )

        current_task_urls = [task.url for task in state.tasks]
        if current_task_urls != urls:
            state.tasks = [
                make_task_item(
                    u,
                    i,
                    _metadata_value(url_group_names, u),
                    _metadata_value(url_replay_titles, u),
                    _metadata_timestamp(url_replay_timestamps, u),
                )
                for i, u in enumerate(urls)
            ]
            rebuild_task_rows()
        else:
            # A title cache can be refreshed after the list was parsed. Apply
            # only non-empty metadata so a temporary engine label never
            # overwrites a verified DingTalk title.
            for task in state.tasks:
                group_name = _metadata_value(url_group_names, task.url)
                replay_title = _metadata_value(url_replay_titles, task.url)
                if group_name:
                    task.group_name = group_name
                if replay_title:
                    task.replay_title = replay_title
                replay_timestamp = _metadata_timestamp(url_replay_timestamps, task.url)
                if replay_timestamp:
                    task.replay_timestamp = replay_timestamp
            for index in range(len(state.tasks)):
                refresh_task_row(index)

        tasks = list(state.tasks)
        selected_tasks = [task for task in tasks if task.selected]
        if not selected_tasks:
            messagebox.showwarning("未选择任务", "请先在右侧任务列表勾选至少一个视频。")
            log("未开始下载：当前没有勾选任务。")
            return

        unknown_count = sum(1 for task in selected_tasks if task.kind == KIND_UNKNOWN)
        if unknown_count:
            messagebox.showerror(
                "不支持的链接",
                f"有 {unknown_count} 条链接无法识别。\n"
                "目前支持群回放、直播分享短链、钉钉闪记、QR/钉盘群文件、alidocs 文件预览和文档节点链接。",
            )
            return

        has_live = any(task.kind == KIND_LIVE for task in selected_tasks)
        has_media_tasks = any(
            task.kind in {KIND_SHANJI, KIND_YUNPAN} for task in selected_tasks
        )
        godingtalk_ready = bool(exe_path and exe_path.is_file())
        mediago_ready = bool(mediago_path and mediago_path.is_file())
        ffmpeg_ready = bool(ffmpeg_path and ffmpeg_path.is_file())
        missing = []
        if any(task.kind == KIND_LIVE_SHARE for task in selected_tasks) and not ffmpeg_ready:
            missing.append("FFmpeg（直播分享下载）")
        if has_media_tasks:
            if not mediago_ready:
                missing.append("MediaGo（闪记/群文件解析）")
            if not ffmpeg_ready:
                missing.append("FFmpeg（媒体下载与合并）")
        if has_live and not godingtalk_ready and not ffmpeg_ready:
            missing.append("FFmpeg 或 GoDingtalk（群回放）")
        if missing:
            messagebox.showerror(
                "缺少下载引擎",
                "当前任务缺少以下组件：\n\n" + "\n".join(f"• {item}" for item in missing),
            )
            return

        # DNS/TLS or a regional edge can delay authorization for tens of
        # seconds. Keep that request off the Tk thread so Start responds
        # immediately and the window remains usable while it is checked.
        if not license_checked:
            license_check_running = True
            refresh_action_states()
            start_btn.configure(text="授权校验中…")
            log("正在校验下载授权，界面可继续响应…")

            def check_license_worker() -> None:
                result = _authorize_download_client()

                def finish_license_check() -> None:
                    nonlocal license_check_running
                    license_check_running = False
                    start_btn.configure(text="开始下载")
                    authorized, license_detail = result
                    if not authorized:
                        network_error = any(
                            marker in license_detail
                            for marker in (
                                "无法连接授权服务器",
                                "连接授权服务器超时",
                                "DNS解析失败",
                                "TLS证书校验失败",
                                "授权服务器暂时不可用",
                                "授权校验发生错误",
                            )
                        )
                        if network_error:
                            messagebox.showerror("授权服务器不可用", license_detail)
                            log(f"授权校验失败：{license_detail}，下载未启动。")
                            refresh_action_states()
                            return
                        if license_detail != "尚未激活" and not messagebox.askyesno(
                            "授权校验未通过",
                            f"{license_detail}\n\n是否重新输入激活码？",
                        ):
                            log("授权校验未通过，下载未启动。")
                            refresh_action_states()
                            return
                        order_id = simpledialog.askstring(
                            "激活下载器",
                            "请输入激活码：",
                            parent=app,
                        )
                        if not order_id:
                            log("已取消授权输入，下载未启动。")
                            refresh_action_states()
                            return
                        license_check_running = True
                        refresh_action_states()
                        start_btn.configure(text="正在激活…")
                        log("正在连接授权服务器激活，请稍候…")

                        def activate_worker() -> None:
                            activation_result = _activate_download_client(order_id)

                            def finish_activation() -> None:
                                nonlocal license_check_running
                                license_check_running = False
                                start_btn.configure(text="开始下载")
                                refresh_action_states()
                                activated, detail = activation_result
                                if not activated:
                                    messagebox.showerror("授权失败", detail)
                                    log(f"授权失败：{detail}")
                                    return
                                messagebox.showinfo(
                                    "激活成功", "本机已绑定此激活码，可以开始下载。"
                                )
                                log("激活成功，本机已绑定激活码。")
                                start_download(
                                    session_checked=session_checked,
                                    license_checked=True,
                                )

                            schedule_ui(finish_activation)

                        try:
                            threading.Thread(
                                target=activate_worker, name="license-activation", daemon=True
                            ).start()
                        except RuntimeError:
                            license_check_running = False
                            start_btn.configure(text="开始下载")
                            refresh_action_states()
                            log("无法启动授权激活，请重试。")
                            messagebox.showerror("授权失败", "无法启动授权激活，请重试。")
                        return
                    else:
                        log(f"下载授权校验通过：{license_detail}")
                    start_download(
                        session_checked=session_checked,
                        license_checked=True,
                    )

                schedule_ui(finish_license_check)

            threading.Thread(
                target=check_license_worker,
                name="license-check",
                daemon=True,
            ).start()
            return

        session_status = validate_dingtalk_session(COOKIES_FILE)
        public_shares_only = all(task.kind in {KIND_LIVE_SHARE, KIND_ALIDOCS} for task in selected_tasks)
        if not session_status.valid and not public_shares_only:
            if not godingtalk_ready:
                messagebox.showerror(
                    "需要登录",
                    f"{session_status.reason}，且未找到 GoDingtalk 登录引擎。",
                )
                return
            if not messagebox.askyesno(
                "需要登录",
                f"{session_status.reason}，需要重新授权。\n\n"
                "是否现在登录？授权完成后软件会自动继续下载。",
            ):
                return
            do_login(resume_download=True)
            return

        if not session_checked and not public_shares_only:
            if session_check_running:
                log("正在校验钉钉登录会话，请稍候…")
                return

            session_check_running = True
            refresh_action_states()
            log("正在校验钉钉登录会话，不读取群数据…")

            def check_worker() -> None:
                result = _probe_saved_session(COOKIES_FILE)

                def finish_probe() -> None:
                    nonlocal session_check_running
                    session_check_running = False
                    if result[0] == "accepted":
                        log("钉钉已接受当前登录会话，开始下载。")
                        start_download(session_checked=True, license_checked=True)
                        return
                    if result[0] == "authentication":
                        log(f"钉钉拒绝当前登录会话：{result[1]}")
                        if messagebox.askyesno(
                            "登录已失效",
                            "钉钉拒绝了当前登录会话，需要重新授权。\n\n"
                            "是否现在登录？授权完成后软件会自动继续下载。",
                        ):
                            do_login(resume_download=True)
                        else:
                            refresh_action_states()
                        return
                    log(f"登录会话校验失败：{result[1]}")
                    messagebox.showerror(
                        "无法校验登录",
                        f"{result[1]}。\n\n网络不可用时不会自动要求重新登录，请联网后重试。",
                    )
                    refresh_action_states()

                schedule_ui(finish_probe)

            threading.Thread(
                target=check_worker,
                name="dingtalk-session-probe",
                daemon=True,
            ).start()
            return

        try:
            threads = max(1, min(32, int(thread_var.get().strip() or "10")))
        except ValueError:
            threads = 10
            thread_var.set("10")

        try:
            video_workers = max(1, min(8, int(video_var.get().strip() or "2")))
        except ValueError:
            video_workers = 2
            video_var.set("2")

        save_dir = Path(save_var.get().strip() or str(DEFAULT_SAVE))
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
            settings = load_settings(COLLECTOR_SETTINGS)
            configured_browser = settings.get("login_browser_path")
            download_browser = find_login_browser(
                configured_browser if isinstance(configured_browser, str) else None
            )
        except OSError as exc:
            detail = _collection_io_error_message(exc, "准备下载目录")
            log(f"下载未启动：{detail}")
            messagebox.showerror("无法开始下载", detail)
            refresh_action_states()
            return

        prepared_worker = DownloadWorker(
            godingtalk=exe_path,
            mediago=mediago_path,
            ffmpeg=ffmpeg_path,
            # Pass the complete parsed list; the worker filters unchecked
            # rows while retaining their original indices for GUI updates.
            tasks=list(state.tasks),
            save_dir=save_dir,
            cookies=COOKIES_FILE,
            thread_count=threads,
            event_q=event_q,
            stop_event=stop_event,
            video_workers=video_workers,
            config_file=CONFIG_FILE,
            login_browser_path=(download_browser.executable if download_browser else None),
            prefix_index=prefix_index_var.get(),
            prefix_date=prefix_date_var.get(),
            replay_metadata=settings,
        )
        state.tasks = tasks
        state.running = True
        state.stop_flag = False
        state.overall_done = 0
        state.overall_total = len(selected_tasks)
        stop_event.clear()
        rebuild_task_rows()
        refresh_action_states()

        start_btn.configure(state="disabled")
        stop_btn.configure(state="normal")
        parse_btn.configure(state="disabled")
        overall_lbl.configure(text=f"总进度: 0 / {len(selected_tasks)}")
        overall_bar.set(0)
        log(
            f"开始下载 {len(selected_tasks)} / {len(tasks)} 个已选任务 → {save_dir}"
        )

        worker = prepared_worker
        try:
            worker.start()
        except (OSError, RuntimeError):
            worker = None
            state.running = False
            refresh_action_states()
            log("下载未启动：无法创建后台下载任务。")
            messagebox.showerror(
                "无法开始下载", "无法创建后台下载任务，请关闭软件后重试。"
            )

    def stop_download():
        if not state.running:
            return
        stop_event.set()
        if worker is not None:
            worker.cancel_current()
        log("正在停止当前任务并取消后续任务…")
        stop_btn.configure(state="disabled")

    def show_viewing_password(ev):
        replies = ev["replies"]
        if closing or stop_event.is_set():
            replies.put_nowait(None)
            return
        index = ev["index"]
        dialog = ctk.CTkToplevel(app)
        dialog.title("输入观看密码")
        dialog.geometry("440x240")
        dialog.resizable(False, False)
        dialog.transient(app)
        finished = False
        ctk.CTkLabel(dialog, text=f"任务 {index + 1} · 直播分享", font=ctk.CTkFont(size=16, weight="bold")).pack(pady=(18, 6))
        ctk.CTkLabel(dialog, text=ev["message"], wraplength=400).pack(padx=16)
        entry = ctk.CTkEntry(dialog, show="•", width=260)
        entry.pack(pady=10)
        tip = ctk.CTkLabel(dialog, text="请输入分享者提供的 6 位密码，仅用于本次验证。", wraplength=405)
        tip.pack()

        def finish(value=None):
            nonlocal finished
            if finished:
                return
            finished = True
            entry.delete(0, "end")
            if not stop_event.is_set():
                replies.put_nowait(value)
            dialog.destroy()

        def submit(_event=None):
            try:
                value = validate_viewing_password(entry.get())
            except LiveShareError as exc:
                tip.configure(text=str(exc), text_color="#f07178")
                return
            finish(value)

        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(pady=12)
        ctk.CTkButton(buttons, text="验证并继续", command=submit, width=130).pack(side="left", padx=8)
        ctk.CTkButton(buttons, text="取消此任务", command=finish, width=130, fg_color="#555").pack(side="left", padx=8)
        entry.bind("<Return>", submit)
        dialog.protocol("WM_DELETE_WINDOW", finish)

        def watch_stop():
            if finished:
                return
            if closing or stop_event.is_set():
                finish()
                return
            dialog.after(100, watch_stop)

        # Non-modal: the main Stop button remains available during a prompt.
        dialog.after(150, entry.focus_set)
        watch_stop()

    def poll_events():
        def run_ui_callback(callback) -> None:
            try:
                callback()
            except Exception as exc:
                log(f"启动下载流程时发生错误（{type(exc).__name__}），请重试。")
                messagebox.showerror(
                    "无法开始下载",
                    "程序处理下载启动流程时发生错误，请检查保存目录后重试。",
                )
                refresh_action_states()

        try:
            while True:
                ev = event_q.get_nowait()
                kind = ev.get("kind")
                if kind == "password_request":
                    show_viewing_password(ev)
                elif kind == "task_update":
                    i = ev["index"]
                    if 0 <= i < len(state.tasks):
                        t = state.tasks[i]
                        for key in (
                            "status",
                            "title",
                            "progress",
                            "completed_seg",
                            "total_seg",
                            "message",
                            "replay_title",
                            "replay_cid",
                        ):
                            if key in ev and ev[key] is not None:
                                setattr(t, key, ev[key])
                        if ev.get("replay_title"):
                            _set_metadata_value(url_replay_titles, t.url, t.replay_title)
                        refresh_task_row(i)
                elif kind == "overall":
                    done = ev.get("done", 0)
                    total = ev.get("total", 1) or 1
                    overall_lbl.configure(text=f"总进度: {done} / {total}")
                    overall_bar.set(done / total)
                elif kind == "current":
                    i = ev.get("index", -1)
                    if 0 <= i < len(state.tasks):
                        t = state.tasks[i]
                        log(
                            f"[{i+1}/{len(state.tasks)}] {t.kind_label}: "
                            f"{_task_display_title(t, t.title)}"
                        )
                elif kind == "ui_callback":
                    callback = ev.get("callback")
                    delay = max(0, int(ev.get("delay", 0) or 0))
                    if callable(callback) and not closing:
                        if delay:
                            app.after(
                                delay,
                                lambda fn=callback: (
                                    run_ui_callback(fn) if not closing else None
                                ),
                            )
                        else:
                            run_ui_callback(callback)
                elif kind == "finished":
                    settings = load_settings(COLLECTOR_SETTINGS)
                    _remember_replay_metadata(
                        settings, url_group_names, url_replay_titles,
                        url_replay_timestamps,
                        {task.url: task.replay_cid for task in state.tasks if task.replay_cid},
                    )
                    try:
                        save_settings(settings, COLLECTOR_SETTINGS)
                    except OSError:
                        log("回放名称缓存未能保存，本次下载文件不受影响。")
                    state.running = False
                    refresh_action_states()
                    done = ev.get("done", 0)
                    total = ev.get("total", 0)
                    warnings = ev.get("warnings", 0)
                    suffix = f"（{warnings} 项需检查）" if warnings else ""
                    overall_lbl.configure(text=f"完成: {done} / {total}{suffix}")
                    if total:
                        overall_bar.set(done / total)
                    log(f"全部结束：成功 {done} / {total}，需检查 {warnings}")
                    if stop_event.is_set():
                        log(f"任务已停止：停止前成功 {done} / {total}")
                    elif done == total and total > 0 and warnings:
                        messagebox.showwarning(
                            "完成（需检查）",
                            f"全部 {total} 个任务已保存，其中 {warnings} 个需要检查任务提示",
                        )
                    elif done == total and total > 0:
                        messagebox.showinfo("完成", f"全部 {total} 个任务已下载完成")
                    elif total > 0:
                        messagebox.showwarning(
                            "部分完成",
                            f"成功 {done} / {total}，其中 {warnings} 个需检查；请查看任务日志",
                        )
        except queue.Empty:
            pass
        if not closing:
            app.after(120, poll_events)

    start_btn.configure(command=start_download)
    stop_btn.configure(command=stop_download)
    parse_btn.configure(command=parse_to_tasks)
    open_btn.configure(command=open_save_dir)
    login_btn.configure(command=lambda: do_login(False))
    collector_btn.configure(command=auto_collect_open_groups)

    # 启动时预填：若剪贴板/常用目录有 链接.txt 不自动导入，只提示
    log("就绪。支持群回放、钉钉闪记、钉盘/群文件和钉钉文档链接。")
    log(
        f"一键获取会自动识别已加载群直播页，按群名称保存 {LINK_FILE_NAME}；"
        "不会依赖已记忆群映射。"
    )
    if session_storage_error:
        log("警告：当前 Windows 用户的登录会话目录不可写，请检查用户目录权限。")
    elif session_fallback_used:
        log(f"默认登录目录不可写，已切换到可写目录：{CONFIG_DIR}")
    elif session_migrated:
        log("已将旧版登录会话迁移到当前 Windows 用户目录，旧文件仍保留。")
    if not exe_path:
        log("提示：未找到 GoDingtalk，群回放将尝试使用 MediaGo。")
    if not mediago_path:
        log("警告：未找到 MediaGo，闪记和群文件任务暂不可用。")
    if not ffmpeg_path:
        log("警告：未找到 FFmpeg，MediaGo 媒体任务暂不可用。")
    session_status = validate_dingtalk_session(COOKIES_FILE)
    if session_status.valid:
        log("已检测到有效的本机登录会话。")
    else:
        log(f"{session_status.reason}，首次使用请点「重新登录」。")

    # 快捷：把 video 下各科目 链接.txt 做成菜单提示
    sample = APP_DIR / "video" / "英语-强化" / "链接.txt"
    if sample.exists():
        log(f"提示: 可导入 {sample}")

    log(f"当前版本：v{CURRENT_VERSION}；可点击“检查更新”获取新版。")
    schedule_ui(lambda: check_updates(False), 3500)

    app.protocol("WM_DELETE_WINDOW", on_close)
    poll_events()
    app.mainloop()


def verify_file_download(job_file: str) -> int:
    """Run one real file task from the packaged EXE, without GUI automation.

    This diagnostic uses the normal license gate, saved DingTalk session,
    DownloadWorker, parser and downloader. It never activates a new order or
    clears/replaces existing credentials. The report contains no URL/cookies.
    """
    import json
    import zipfile
    import license_client

    try:
        job = json.loads(Path(job_file).read_text(encoding="utf-8-sig"))
        if not isinstance(job, dict) or set(job) != {"url", "save_dir", "report"}:
            return 2
        if not all(isinstance(job[key], str) and job[key].strip() for key in job):
            return 2
        save_dir, report_path = Path(job["save_dir"]), Path(job["report"])
        if not save_dir.is_absolute() or not report_path.is_absolute() or report_path.exists():
            return 2
        task = make_task_item(job["url"], 0)
        if task.kind != KIND_YUNPAN:
            return 2
    except (OSError, ValueError, TypeError):
        return 2

    report = {
        "application": "DingTalkDownloader",
        "version": CURRENT_VERSION,
        "build_feature": "alidocs-original-files",
        "tested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "task_kind": task.kind,
        "success": False,
        "stage": "authorization",
        "files": [],
    }
    try:
        authorized, detail = license_client.authorize()
        if not authorized:
            report["message"] = detail
            return 1
        report["authorization"] = "accepted"
        report["stage"] = "session"
        session = validate_dingtalk_session(COOKIES_FILE)
        if not session.valid:
            report["message"] = session.reason
            return 1
        status, detail = _probe_saved_session(COOKIES_FILE)
        if status != "accepted":
            report["message"] = detail
            return 1
        report["session"] = "accepted"
        report["stage"] = "engines"
        mediago, ffmpeg = find_mediago(APP_DIR), find_ffmpeg()
        if mediago is None or ffmpeg is None:
            report["message"] = "缺少 MediaGo 或 FFmpeg"
            return 1
        report["stage"] = "download"
        save_dir.mkdir(parents=True, exist_ok=True)
        before = {p.name for p in save_dir.iterdir()}
        events = queue.Queue()
        download_worker = DownloadWorker(find_godingtalk(), mediago, ffmpeg, [task], save_dir,
                                         COOKIES_FILE, 1, events, threading.Event(), video_workers=1)
        download_worker.run()
        done = 0
        while not events.empty():
            event = events.get_nowait()
            if event.get("kind") == "task_update" and event.get("message"):
                report["message"] = event["message"]
            if event.get("kind") == "finished":
                done = event.get("done", 0)
        for path in save_dir.iterdir():
            if path.name in before or not path.is_file() or path.name.endswith(".part"):
                continue
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            result = {"name": path.name, "bytes": path.stat().st_size, "sha256": digest}
            if path.suffix.lower() in {".xlsx", ".docx", ".pptx"}:
                try:
                    with zipfile.ZipFile(path) as archive:
                        expected = {".xlsx": "xl/workbook.xml", ".docx": "word/document.xml",
                                    ".pptx": "ppt/presentation.xml"}[path.suffix.lower()]
                        result["office_container_valid"] = expected in archive.namelist() and archive.testzip() is None
                except (OSError, ValueError, zipfile.BadZipFile):
                    result["office_container_valid"] = False
            report["files"].append(result)
        report["success"] = bool(done == 1 and report["files"] and all(
            item["bytes"] > 0 and item.get("office_container_valid", True) for item in report["files"]))
        report["stage"] = "complete" if report["success"] else "download"
        return 0 if report["success"] else 1
    except Exception as exc:
        # An error's string can include a URL, Cookie, or local account path.
        report["message"] = "实测过程失败：" + type(exc).__name__
        return 1
    finally:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with report_path.open("x", encoding="utf-8-sig") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)


def main():
    # 确保工作目录在程序旁，便于相对路径
    os.chdir(APP_DIR)
    if "--apply-portable" in sys.argv:
        from updater import main as updater_main

        raise SystemExit(updater_main(sys.argv[1:]))
    if not _acquire_single_instance():
        print("钉钉下载器已在运行。", file=sys.stderr)
        raise SystemExit(2)
    try:
        if "--verify-file-download" in sys.argv:
            if len(sys.argv) != 3 or sys.argv[1] != "--verify-file-download":
                raise SystemExit(2)
            raise SystemExit(verify_file_download(sys.argv[2]))
        try:
            import customtkinter  # noqa: F401
            import cv2  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError as exc:
            print("缺少依赖，正在尝试安装 customtkinter pillow opencv-python-headless …")
            print(exc)
            subprocess.check_call(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "customtkinter",
                    "pillow",
                    "opencv-python-headless",
                ]
            )
        build_gui()
    finally:
        _release_single_instance()


if __name__ == "__main__":
    main()
