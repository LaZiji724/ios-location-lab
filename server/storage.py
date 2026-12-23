"""
本地 JSON 持久化。

数据全部放在项目目录下的 data/，不写注册表、不写用户目录 —— 删掉 data/ 就等于恢复出厂。

写入用「临时文件 + 原子替换」：直接往目标文件写，一旦中途断电或崩溃，
留下的就是半个 JSON，下次启动解析失败、用户数据全丢。原子替换可以让
"要么是旧内容、要么是新内容"，不存在中间态。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 单进程内的写入互斥。虽然是 asyncio 单线程，但写入可能发生在
# 线程池里（比如 to_thread 里跑的地理编码回调），所以用线程锁更保险。
_write_lock = threading.Lock()


def read_json(path: Path, default: Any) -> Any:
    """读 JSON。文件不存在或损坏时返回 default。"""
    if not path.exists():
        return default

    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        # 损坏时不要静默吞掉 —— 把它挪到一边，用户至少还能去捞数据
        logger.warning("读取 %s 失败（%s），已备份为 .corrupt 并使用默认值", path.name, exc)
        try:
            path.replace(path.with_suffix(path.suffix + ".corrupt"))
        except OSError:
            logger.warning("备份损坏文件也失败了：%s", path)
        return default


def write_json(path: Path, data: Any) -> None:
    """原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)

    with _write_lock:
        # 临时文件必须和目标同目录，跨盘符的 os.replace 不是原子的
        handle_fd, temp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except BaseException:
            # 失败时清掉临时文件，别在 data/ 里留一地 .tmp
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
