"""ASO 心智运行时接线。

从 social/engine.py 提取：定时推进、入站回复、出站提交的调用点集中在这里；
只做接线，不改变 MindPipeline 的状态机、阈值或提示词。
"""

from __future__ import annotations

import asyncio

from astrbot.api import logger


async def mind_loop(engine) -> None:
    """每 5 秒推进等待/未回状态机与微行为，并回收超时的模拟触发。"""
    while engine.running:
        try:
            await asyncio.sleep(5.0)
            if not engine.running:
                break
            engine.mind.tick(engine._time())
            engine._reap_pending_simulated(engine._time())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(f"[autonomous_social] 心智定时推进失败: {exc}")


def note_reply(engine, bid: str, uid: str, u, msg, now: float) -> None:
    """真实用户入站回复：推进等待/未回状态。"""
    try:
        engine.mind.on_reply(bid, uid, u, msg, now=now)
    except Exception as exc:
        logger.debug(f"[autonomous_social] 心智回复状态更新失败: {exc}")


def post_send(
    engine,
    bid: str,
    uid: str,
    u,
    segments,
    now: float,
    *,
    log=None,
    label: str = "发送后心智状态写入失败",
) -> None:
    """真实出站成功后：进入等待状态并记录发送后微行为。"""
    try:
        engine.mind.post_send(bid, uid, u, segments, now=now)
    except Exception as exc:
        (log or logger.debug)(f"[autonomous_social] {label}: {exc}")


__all__ = ["mind_loop", "note_reply", "post_send"]
