#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FNOS 文件夹扫描工具
版本: 1.5 (Docker + 文件监听 + Cron 兜底)

功能:
  1. 自动登录 FNOS，扫描照片文件夹，清理已完成任务
  2. 支持指定文件夹ID列表（FNOS_PHOTO_FOLDER_IDS，逗号分隔），不设置则扫描全部
  3. --watch 模式通过 watchdog 监听挂载目录，发现文件变动立即触发扫描（见 watcher.py）
  4. cron 定时扫描保留为兜底手段

用法:
  python fnPhotoScan.py           # 单次扫描（兼容旧用法）
  python fnPhotoScan.py --scan    # 单次扫描
  python fnPhotoScan.py --watch   # 启动目录监听常驻进程
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import fcntl
import hashlib
import json
import logging
import os
import random
import sys
import time
from typing import Iterator, List, Optional

import requests
import urllib3

from sdk import FnOsClient

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ===== 配置常量（从环境变量读取）=====
VERSION = "1.5"

# 账号凭证
FNOS_HOST = os.getenv("FNOS_HOST", "").strip()
USERNAME = os.getenv("FNOS_USERNAME", "").strip()
PASSWORD = os.getenv("FNOS_PASSWORD", "")

# 单次 HTTP 请求超时（秒）。scan 接口是同步接口，大目录会被前置代理在 60s 截断（504），
# 设更长没有意义；保留 60s 以便「恰好能返回」的大目录正常拿到 code=0
HTTP_TIMEOUT = float(os.getenv("HTTP_TIMEOUT", "60"))
# 扫描互斥锁：监听进程与 cron 进程共用，避免重复扫描
LOCK_FILE = os.getenv("SCAN_LOCK_FILE", "/tmp/fnos-photoscan.lock")

# API 路径
FOLDER_LIST_PATH = "/p/api/v1/photo/folder/list"
FOLDER_SCAN_PATH = "/p/api/v1/photo/folder/scan"
CLEAR_DONE_TASKS_PATH = "/p/api/v1/task-panel/clear-done"

# 签名配置（从 JS 分析得出）
SIGN_SECRET = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
SIGN_SALT = "EAECCF25-80A6-4666-A7C2-A76904A74AB6"

# SDK 自带 DEBUG 日志过于嘈杂，这里静默掉（扫描过程已用 log() 结构化输出）
_sdk_logger = logging.getLogger("fnos-sdk")
_sdk_logger.setLevel(logging.CRITICAL)
_sdk_logger.propagate = False


# ===== 基础工具 =====
def log(message: str = "") -> None:
    """带时间戳输出日志（同时适配终端与日志文件）"""
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def base_url() -> str:
    return f"http://{FNOS_HOST}"


def websocket_url() -> str:
    return f"ws://{FNOS_HOST}/websocket?type=main"


def check_config() -> None:
    """校验必需的环境变量，缺失时抛出 SystemExit"""
    missing = [
        name
        for name, value in (
            ("FNOS_HOST", FNOS_HOST),
            ("FNOS_USERNAME", USERNAME),
            ("FNOS_PASSWORD", PASSWORD),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"❌ 必须设置以下环境变量: {', '.join(missing)}")


def parse_folder_ids(raw: Optional[str]) -> Optional[List[int]]:
    """解析逗号分隔的文件夹ID，非法项跳过；全部为空时返回 None（=全量）"""
    if not raw:
        return None
    ids: List[int] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.append(int(item))
        except ValueError:
            log(f"⚠️ 忽略非法的文件夹ID: {item!r}")
    return ids or None


def md5(s: str) -> str:
    """计算字符串的 MD5 哈希值"""
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def gen_authx(path: str, payload: str = "") -> str:
    """生成 authx 签名参数"""
    nonce = str(random.randint(100000, 999999)).zfill(6)
    timestamp = str(int(time.time() * 1000))
    payload_hash = md5(payload)

    raw = "_".join([SIGN_SECRET, path, nonce, timestamp, payload_hash, SIGN_SALT])

    sign = md5(raw)
    return f"nonce={nonce}&timestamp={timestamp}&sign={sign}"


def make_request(method: str, path: str, token: str, data: dict = None) -> dict:
    """统一的 HTTP 请求函数"""
    if method.upper() == "POST" and data:
        body = json.dumps(data)
        payload_for_sign = body
    else:
        body = None
        payload_for_sign = ""

    authx = gen_authx(path, payload_for_sign)

    headers = {
        "Accept": "application/json, text/plain, */*" if method.upper() == "POST" else "application/json",
        "User-Agent": "Mozilla/5.0",
        "Referer": f"{base_url()}/p/setting?key=folderManager",
        "accesstoken": token,
        "authx": authx,
        "cache-control": "no-cache",
        "pragma": "no-cache",
    }

    if method.upper() == "POST":
        headers["content-type"] = "application/json"

    cookies = {
        "language": "zh-CN",
        "fnos-token": token,
    }

    url = base_url() + path
    if method.upper() == "POST":
        response = requests.post(
            url, headers=headers, cookies=cookies, data=body, verify=False, timeout=HTTP_TIMEOUT
        )
    else:
        response = requests.get(
            url, headers=headers, cookies=cookies, verify=False, timeout=HTTP_TIMEOUT
        )

    if response.status_code == 200:
        return response.json()
    raise Exception(f"HTTP {response.status_code}: {response.text}")


# ===== 扫描互斥锁 =====
@contextlib.contextmanager
def scan_lock(wait: bool = False) -> Iterator[bool]:
    """
    进程间扫描互斥锁（flock）

    监听进程与 cron 进程各自独立，同一时刻只允许一个扫描任务，
    避免同一批文件被并发扫描两次刷爆 FNOS 任务队列。

    Yields:
        是否成功获取到锁
    """
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(fd, flags)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


async def clear_done_tasks(token: str) -> bool:
    """清理已完成的任务"""
    log("🧹 正在清理已完成的任务...")
    try:
        response = make_request("POST", CLEAR_DONE_TASKS_PATH, token)
        if response.get("code") == 0:
            log("✅ 已完成任务清理成功")
            return True
        log(f"⚠️  清理任务失败: {response.get('msg', 'Unknown error')}")
        return False
    except Exception as e:
        log(f"⚠️  清理任务时发生异常: {e}")
        return False


async def scan_once(trigger: str = "manual", folder_scope: str = "config") -> None:
    """
    执行一次完整扫描

    Args:
        trigger: 触发来源（cli / cron / watch），仅用于日志定位
        folder_scope: config=遵循 FNOS_PHOTO_FOLDER_IDS；all=强制扫描全部文件夹
    """
    log(f"🚀 FNOS 文件夹扫描工具 v{VERSION} (Docker + Watch + Cron版)")
    log("👨‍💻 作者: godlong (godlong.cn@gmail.com)")
    log("=" * 60)
    log(f"📡 目标地址: {base_url()}")
    log(f"👤 用户名: {USERNAME}")
    log(f"⚡ 触发方式: {trigger}")

    specified_ids = parse_folder_ids(os.getenv("FNOS_PHOTO_FOLDER_IDS"))
    if folder_scope == "all":
        specified_ids = None
        log("🎯 扫描模式: 全量文件夹（监听触发，忽略指定ID）")
    elif specified_ids:
        log(f"🎯 指定文件夹ID: {specified_ids}")
    else:
        log("🎯 扫描模式: 全量文件夹")
    log("=" * 60)

    # 1️⃣ 登录获取 token
    log("🔑 正在登录...")
    client = FnOsClient(ping_interval=60, logger=_sdk_logger)
    await client.connect(websocket_url())
    try:
        login_res = await client.login(USERNAME, PASSWORD)
        token = login_res["token"]
        log("✅ 登录成功")

        # 2️⃣ 获取文件夹列表
        log("📁 正在获取文件夹列表...")
        folder_response = make_request("GET", FOLDER_LIST_PATH, token)

        if folder_response.get("code") != 0:
            raise Exception(f"获取文件夹列表失败: {folder_response.get('msg', 'Unknown error')}")

        folders = folder_response["data"]["list"]
        all_folder_ids = [folder["folderId"] for folder in folders]
        log(f"✅ 获取到 {len(all_folder_ids)} 个文件夹: {all_folder_ids}")

        # 3️⃣ 确定要扫描的文件夹ID列表
        if specified_ids:
            target_set = set(specified_ids)
            folder_ids = [fid for fid in all_folder_ids if fid in target_set]
            missing_ids = target_set - set(all_folder_ids)
            if missing_ids:
                log(f"⚠️ 警告：以下指定的文件夹ID不存在，将被忽略: {missing_ids}")
            log(f"🎯 将扫描 {len(folder_ids)} 个指定文件夹: {folder_ids}")
        else:
            folder_ids = all_folder_ids
            log(f"🎯 将扫描全部 {len(folder_ids)} 个文件夹")

        if not folder_ids:
            log("⚠️ 没有可扫描的文件夹，退出")
            return

        # 4️⃣ 扫描所有文件夹
        log("🔄 开始扫描文件夹...")
        success_count = 0
        fail_count = 0

        for folder_id in folder_ids:
            log(f"   📂 扫描文件夹 {folder_id}...")
            try:
                scan_response = make_request(
                    "POST", FOLDER_SCAN_PATH, token, {"folder_id": folder_id}
                )
                if scan_response.get("code") == 0:
                    log(f"   ✅ 文件夹 {folder_id} 扫描成功")
                    success_count += 1
                else:
                    log(f"   ❌ 文件夹 {folder_id} 扫描失败: {scan_response.get('msg', 'Unknown error')}")
                    fail_count += 1
            except Exception as e:
                # 单个文件夹超时/失败不应中断整轮扫描。
                # scan 是同步接口，大目录常被前置代理 60s 截断（504），但服务端扫描任务仍在继续，
                # 可通过 task-panel/list 观察到 state=scanning，故此处仅记录不抛出。
                log(f"   ⏳ 文件夹 {folder_id} 未等到返回（服务端可能仍在扫描）: {e}")
                fail_count += 1

            time.sleep(0.1)

        summary = f"📊 扫描完成！成功: {success_count}/{len(folder_ids)}"
        if fail_count:
            summary += f"（失败 {fail_count} 个）"
        log(summary)

        # 5️⃣ 清理已完成的任务
        log("=" * 60)
        await clear_done_tasks(token)
        log("=" * 60)
        log("🎉 本次任务执行完毕！")
    finally:
        with contextlib.suppress(Exception):
            await client.close()


def run_scan_pass(trigger: str = "manual", folder_scope: str = "config", wait_lock: bool = False) -> bool:
    """
    扫描入口（同步）：获取互斥锁后执行一次完整扫描

    Returns:
        True=本次真正执行了扫描；False=因锁被占用而跳过或执行失败
    """
    check_config()

    with scan_lock(wait=wait_lock) as acquired:
        if not acquired:
            log(f"⏭️ 已有扫描任务在执行，本次触发跳过（{trigger}）")
            return False
        try:
            asyncio.run(scan_once(trigger=trigger, folder_scope=folder_scope))
            return True
        except Exception as e:
            log(f"❌ 扫描失败（{trigger}）: {e}")
            return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fnPhotoScan.py",
        description="FNOS 照片文件夹扫描工具（支持目录监听 + cron 兜底）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--scan", "--once", action="store_true", help="执行一次扫描（默认）")
    group.add_argument("--watch", action="store_true", help="启动目录监听常驻进程")
    args = parser.parse_args(argv)

    if args.watch:
        # 延迟导入：只在监听模式加载 watchdog
        from watcher import main as watch_main

        return watch_main()

    return 0 if run_scan_pass(trigger="cli") else 1


if __name__ == "__main__":
    sys.exit(main())
