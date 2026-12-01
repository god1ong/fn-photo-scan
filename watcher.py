#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FNOS 照片目录监听（watchdog）

作用：
    监听 Docker 映射进来的宿主机目录，一旦发现有文件新增/移入/修改，
    立即触发一次「网页端全量目录扫描」，弥补飞牛相册无法自动监听挂载目录的缺陷。

环境变量：
    WATCH_PATHS          必填，逗号分隔的容器内目录（多个目录用英文逗号）
    WATCH_DEBOUNCE       静默防抖秒数，默认 10（持续拷贝时不断续期）
    WATCH_MAX_WAIT       单次合并的最长等待秒数，默认 120（防止超大拷贝无限续期）
    WATCH_COOLDOWN       两次扫描之间的最小间隔秒数，默认 30
    WATCH_POLLING        1/true 时强制使用轮询模式，默认自动（inotify 失败自动降级）
    WATCH_POLL_INTERVAL  轮询模式下的扫描间隔秒数，默认 10
    WATCH_EXT_ALLOW      可选扩展名白名单（如 jpg,heic,mp4），留空=不限；仅影响触发判断
    WATCH_IGNORE_DIRS    额外忽略的目录名（逗号分隔），会与内置列表合并
    WATCH_SCAN_ON_START  1/true 时启动即扫描一次，默认 false
    WATCH_SCAN_SCOPE     all=监听触发后扫描全部文件夹（默认）；config=遵循 FNOS_PHOTO_FOLDER_IDS

说明：
    SMB/NFS 等网络挂载路径在容器内通常收不到 inotify 事件，
    此时请设置 WATCH_POLLING=true 走轮询模式（牺牲实时性，保证可用）。
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Callable, List, Optional, Set

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

# 依赖 fnPhotoScan 的日志与扫描入口
import fnPhotoScan as core

# 缩略图/回收站/系统目录，这些变动无需触发扫描
DEFAULT_IGNORE_DIRS: Set[str] = {
    ".@__thumb",
    "@eaDir",
    ".thumbnails",
    ".thumbnail",
    "#recycle",
    "$RECYCLE.BIN",
    "#snapshot",
    "@Recycle",
    ".RecycleBin",
    "System Volume Information",
    ".Trash-1000",
    ".trash",
    ".cache",
    ".git",
}

# 临时文件/中间文件，拷贝未完成时不应触发
DEFAULT_IGNORE_EXTS: Set[str] = {
    ".tmp",
    ".temp",
    ".part",
    ".partial",
    ".crdownload",
    ".download",
    ".!qb",
    ".swp",
    ".swx",
    ".lock",
    ".db",
    ".db-wal",
    ".db-shm",
    ".thumbdata",
    ".ini",
    ".log",
}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        core.log(f"⚠️ 环境变量 {name}={raw!r} 不是整数，使用默认值 {default}")
        return default


def _split_csv(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


class PhotoScanWatcher:
    """目录变动聚合 + 防抖 + 扫描调度"""

    def __init__(
        self,
        paths: List[str],
        on_change: Callable[[str, List[str]], None],
        debounce: int = 10,
        max_wait: int = 120,
        cooldown: int = 30,
        use_polling: bool = False,
        poll_interval: int = 10,
        ext_allow: Optional[Set[str]] = None,
        ignore_dirs: Optional[Set[str]] = None,
        sample_size: int = 5,
    ) -> None:
        self.paths = paths
        self.on_change = on_change
        self.debounce = max(1, debounce)
        self.max_wait = max(self.debounce, max_wait)
        self.cooldown = max(0, cooldown)
        self.use_polling = use_polling
        self.poll_interval = max(1, poll_interval)
        self.ext_allow = {e.lower() for e in (ext_allow or set())}
        self.ignore_dirs = DEFAULT_IGNORE_DIRS | (ignore_dirs or set())
        self.ignore_exts = DEFAULT_IGNORE_EXTS
        self.sample_size = sample_size

        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None
        self._first_event_at: Optional[float] = None
        self._count = 0
        self._sample: List[str] = []
        self._last_event = ""

        self._busy = False
        self._pending: Optional[str] = None

        self._observer = None
        self._stop_event = threading.Event()

    @property
    def stop_event(self) -> threading.Event:
        """供外部（信号处理/等待循环）触发的停止事件"""
        return self._stop_event

    # ---------- 过滤 ----------
    def is_relevant(self, path: str) -> bool:
        """判断变动是否需要触发扫描"""
        name = os.path.basename(path.rstrip("/"))
        if not name:
            return False
        # 隐藏文件（.DS_Store / ._xxx / .fnos 等）与 Office 临时文件
        if name.startswith(".") or name.startswith("~$"):
            return False

        parts = path.replace("\\", "/").split("/")
        if any(part in self.ignore_dirs for part in parts):
            return False

        ext = os.path.splitext(name)[1].lower()
        if ext in self.ignore_exts:
            return False
        if self.ext_allow and ext not in self.ext_allow:
            return False
        return True

    # ---------- watchdog 回调 ----------
    def handle_event(self, kind: str, event: FileSystemEvent) -> None:
        try:
            if event.is_directory:
                # 目录的 modified 事件在子文件变动时频繁触发，直接忽略
                if kind == "modified":
                    return
                path = getattr(event, "dest_path", event.src_path) if kind == "moved" else event.src_path
            else:
                path = event.dest_path if kind == "moved" else event.src_path

            if not path:
                return
            if not self.is_relevant(path):
                return
            self._collect(kind, path)
        except Exception as e:  # 回调内绝不能抛异常，否则 watchdog 线程会退出
            core.log(f"⚠️ 处理文件事件异常: {e}")

    def _collect(self, kind: str, path: str) -> None:
        with self._lock:
            self._count += 1
            self._last_event = kind
            if len(self._sample) < self.sample_size:
                self._sample.append(path)

            now = time.monotonic()
            if self._first_event_at is None:
                self._first_event_at = now

            # 静默防抖：持续有事件时不断续期，但不超过 max_wait
            if self._timer is not None and (now - self._first_event_at) < self.max_wait:
                self._timer.cancel()
                self._timer = None

            if self._timer is None:
                self._timer = threading.Timer(self.debounce, self._fire)
                self._timer.daemon = True
                self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            count, sample, last_event = self._count, self._sample, self._last_event
            self._count, self._sample = 0, []
            self._first_event_at = None
            self._timer = None

        if count == 0:
            return

        preview = ", ".join(os.path.basename(p) for p in sample)
        reason = f"watch:{last_event}({count}个变动)"
        core.log(f"👀 检测到目录变动 → {count} 个文件（{last_event}），样例: {preview}")
        self._request_scan(reason)

    # ---------- 扫描调度 ----------
    def _request_scan(self, reason: str) -> None:
        with self._lock:
            if self._busy:
                self._pending = reason
                core.log("⏳ 上一轮扫描尚未结束，本次变动合并到下一轮")
                return
            self._busy = True
        threading.Thread(target=self._scan_loop, args=(reason,), daemon=True, name="scan-runner").start()

    def _scan_loop(self, reason: str) -> None:
        while True:
            try:
                self.on_change(reason, [])
            except Exception as e:
                core.log(f"❌ 扫描回调异常: {e}")

            with self._lock:
                if self._pending is None:
                    self._busy = False
                    return
                reason = self._pending
                self._pending = None

            if self.cooldown:
                core.log(f"⏱️  等待 {self.cooldown}s 冷却后执行合并的扫描（{reason}）")
                if self._stop_event.wait(self.cooldown):
                    with self._lock:
                        self._busy = False
                    return

    # ---------- 生命周期 ----------
    def _build_observer(self):
        if self.use_polling:
            core.log(f"🔁 使用轮询模式监听（间隔 {self.poll_interval}s）")
            return PollingObserver(timeout=self.poll_interval)
        try:
            return Observer()
        except Exception as e:  # 极少见：inotify 句柄耗尽等
            core.log(f"⚠️ inotify 监听不可用（{e}），自动降级为轮询模式")
            return PollingObserver(timeout=self.poll_interval)

    def start(self) -> None:
        handler = _Handler(self)
        last_error: Optional[Exception] = None

        for attempt in range(1, 3):
            observer = self._build_observer()
            try:
                for path in self.paths:
                    observer.schedule(handler, path, recursive=True)
                observer.start()
                self._observer = observer
                core.log(f"✅ 开始监听 {len(self.paths)} 个目录: {self.paths}")
                return
            except Exception as e:
                last_error = e
                try:
                    observer.stop()
                    observer.join(timeout=2)
                except Exception:
                    pass
                core.log(f"⚠️ 监听目录启动失败（第 {attempt} 次）: {e}")
                self.use_polling = True  # 第二次强制轮询，绕过 inotify 限制
        raise RuntimeError(f"监听启动失败: {last_error}")

    def stop(self) -> None:
        core.log("🛑 正在停止监听...")
        self._stop_event.set()
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=5)
            except Exception:
                pass
        core.log("👋 监听已停止")

    def run_forever(self) -> None:
        self.start()
        try:
            while not self._stop_event.wait(1):
                pass
        finally:
            self.stop()


class _Handler(FileSystemEventHandler):
    """把 watchdog 事件交给 PhotoScanWatcher 聚合"""

    def __init__(self, watcher: PhotoScanWatcher) -> None:
        super().__init__()
        self._watcher = watcher

    def on_created(self, event: FileSystemEvent) -> None:
        self._watcher.handle_event("created", event)

    def on_moved(self, event: FileSystemEvent) -> None:
        self._watcher.handle_event("moved", event)

    def on_modified(self, event: FileSystemEvent) -> None:
        self._watcher.handle_event("modified", event)


def main() -> int:
    core.check_config()

    paths = _split_csv(os.getenv("WATCH_PATHS"))
    if not paths:
        core.log("❌ 未设置 WATCH_PATHS，无法启动监听。示例: WATCH_PATHS=/volume2/homes/godlong/Photos")
        return 2

    scope = os.getenv("WATCH_SCAN_SCOPE", "all").strip().lower()
    if scope not in ("all", "config"):
        core.log(f"⚠️ WATCH_SCAN_SCOPE={scope!r} 非法，回退为 all")
        scope = "all"

    watcher = PhotoScanWatcher(
        paths=paths,
        on_change=lambda reason, _sample: core.run_scan_pass(trigger=reason, folder_scope=scope),
        debounce=_env_int("WATCH_DEBOUNCE", 10),
        max_wait=_env_int("WATCH_MAX_WAIT", 120),
        cooldown=_env_int("WATCH_COOLDOWN", 30),
        use_polling=_env_bool("WATCH_POLLING", False),
        poll_interval=_env_int("WATCH_POLL_INTERVAL", 10),
        ext_allow={e if e.startswith(".") else f".{e}" for e in _split_csv(os.getenv("WATCH_EXT_ALLOW"))},
        ignore_dirs=set(_split_csv(os.getenv("WATCH_IGNORE_DIRS"))),
    )

    core.log("=" * 60)
    core.log(f"👀 FNOS 照片目录监听已启用（v{core.VERSION}）")
    core.log(f"📂 监听目录: {paths}")
    core.log(f"⏱️  防抖: {watcher.debounce}s / 最长合并: {watcher.max_wait}s / 冷却: {watcher.cooldown}s")
    core.log(f"🎯 触发后扫描范围: {'全部文件夹' if scope == 'all' else '遵循 FNOS_PHOTO_FOLDER_IDS'}")
    core.log(f"🔁 监听方式: {'轮询' if watcher.use_polling else 'inotify（失败自动降级）'}")
    core.log("=" * 60)

    # 先注册信号，保证等待挂载点时也能优雅退出
    def _shutdown(signum, _frame) -> None:
        core.log(f"收到信号 {signum}")
        watcher.stop_event.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # 容器刚启动时挂载点可能还没就绪，等待目录出现再监听
    missing = [p for p in paths if not os.path.isdir(p)]
    if missing:
        core.log(f"⚠️ 以下目录当前不存在，等待其出现: {missing}")
        while any(not os.path.isdir(p) for p in paths) and not watcher.stop_event.is_set():
            watcher.stop_event.wait(15)
        if watcher.stop_event.is_set():
            return 0
        core.log("✅ 监听目录已就绪")

    try:
        if _env_bool("WATCH_SCAN_ON_START", False):
            core.log("🚀 WATCH_SCAN_ON_START 已启用，启动时先扫描一次")
            watcher.on_change("startup", [])
        watcher.run_forever()
    except KeyboardInterrupt:
        watcher.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
