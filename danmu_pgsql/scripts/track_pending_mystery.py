#!/usr/bin/env python3
"""
独立宝塔计划任务脚本：VIP 直播间(陈泽) 下播后 7 天“守株待兔”高价值神秘人追踪器
功能：
  1. 严格双锁防并行 (flock 文件锁 + Redis 分布式锁)，绝不允许两个实例同时跑；
  2. 自动从最近 7 天陈泽场次 live_gifts 补录累计 >= 3000 钻且未还原(user_id='111111' + webcast_uid非空)的神秘人到 mystery_pending_tracker；
  3. 自动维护 vip_mystery_watchlist 衰减与淘汰 (非置顶用户 >14天每周减权，>45天未开神秘人自动移出预热池)；
  4. 按单次上限 (--max-checks, 默认 25) + 超保守慢速间隔 (10~15 秒/次)，轮询 target_webcast_uid + current_room_id：
     - 一旦对方脱掉马甲吐出真实 uid/sec_uid/昵称 -> 自动回溯 live_gifts & live_chats、补全 users、反哺 dou_alias_map、并自动晋升进精兵 vip_mystery_watchlist！
     - 超过 7 天有效期自动标 expired 停止追踪。

宝塔计划任务建议命令 (如每 3~4 小时执行一次):
  sudo -u www /www/server/pyporject_evn/danmu_pgsql_venv/bin/python /www/danmu_terminal/danmu_pgsql/scripts/track_pending_mystery.py
"""
import argparse
import asyncio
import fcntl
import logging
import os
import random
import sys
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import asyncpg
import orjson
from curl_cffi.requests import AsyncSession
from dotenv import load_dotenv
from redis import asyncio as aioredis

load_dotenv(os.path.join(ROOT_DIR, ".env"))

from config import TARGET_ANCHOR_ID, MYSTERY_VIP_ANCHOR_IDS
from src.utils.fetcher_utils import extract_filename, get_global_ttwid
from src.utils.mystery_resolver import CZ_SEC_ANCHOR_ID, DOU_CACHE_TTL, is_dou_nickname

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - [PendingTracker]: %(message)s",
)
logger = logging.getLogger("PendingTracker")

LOCK_FILE_PATH = "/tmp/track_pending_mystery.lock"
REDIS_LOCK_KEY = "lock:track_pending_mystery"
REDIS_LOCK_TTL = 3600

UPSERT_USERS_SAFE_SQL = """
    INSERT INTO users (user_id, sec_uid, display_id, user_name, gender, pay_grade, avatar_url)
    VALUES ($1, $2, $3, $4, $5, $6, $7)
    ON CONFLICT (user_id) DO UPDATE SET
        sec_uid = CASE WHEN EXCLUDED.sec_uid != '' AND EXCLUDED.sec_uid != '111111' THEN EXCLUDED.sec_uid ELSE users.sec_uid END,
        display_id = CASE WHEN EXCLUDED.display_id != '' AND EXCLUDED.display_id != '111111' THEN EXCLUDED.display_id ELSE users.display_id END,
        user_name = CASE
            WHEN EXCLUDED.user_name IS NULL OR EXCLUDED.user_name = '' THEN users.user_name
            WHEN EXCLUDED.user_name LIKE '神秘人%' AND users.user_name IS NOT NULL AND users.user_name != '' THEN users.user_name
            WHEN EXCLUDED.user_name ~* '^dou[0-9]{7}$'
                 AND users.user_name IS NOT NULL AND users.user_name != ''
                 AND users.user_name !~* '^dou[0-9]{7}$'
                 AND users.user_name NOT LIKE '神秘人%' THEN users.user_name
            ELSE EXCLUDED.user_name
        END,
        gender = CASE WHEN EXCLUDED.gender != 0 THEN EXCLUDED.gender ELSE users.gender END,
        pay_grade = GREATEST(users.pay_grade, EXCLUDED.pay_grade),
        avatar_url = CASE
            WHEN EXCLUDED.avatar_url IS NULL OR EXCLUDED.avatar_url = '' THEN users.avatar_url
            WHEN (EXCLUDED.avatar_url ILIKE '%mystery%' OR EXCLUDED.avatar_url ILIKE '%mosaic-legacy%')
                 AND users.avatar_url IS NOT NULL AND users.avatar_url != ''
                 AND users.avatar_url NOT ILIKE '%mystery%'
                 AND users.avatar_url NOT ILIKE '%mosaic-legacy%' THEN users.avatar_url
            ELSE EXCLUDED.avatar_url
        END,
        updated_at = CURRENT_TIMESTAMP;
"""

UPSERT_WATCHLIST_SQL = """
    INSERT INTO vip_mystery_watchlist (
        user_id, sec_uid, display_id, user_name, pay_grade,
        priority, source, mystery_hits, is_active, last_mystery_at, last_seen_at
    )
    VALUES ($1, $2, $3, $4, $5, 90, 'tracker_unmask', 1, TRUE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
    ON CONFLICT (user_id) DO UPDATE SET
        sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE vip_mystery_watchlist.sec_uid END,
        display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE vip_mystery_watchlist.display_id END,
        user_name = CASE
            WHEN EXCLUDED.user_name != '' AND EXCLUDED.user_name NOT LIKE '神秘人%' AND EXCLUDED.user_name !~* '^dou[0-9]{7}$'
            THEN EXCLUDED.user_name
            ELSE vip_mystery_watchlist.user_name
        END,
        pay_grade = GREATEST(vip_mystery_watchlist.pay_grade, EXCLUDED.pay_grade),
        priority = LEAST(100, GREATEST(vip_mystery_watchlist.priority, 90) + 10),
        mystery_hits = vip_mystery_watchlist.mystery_hits + 1,
        is_active = TRUE,
        last_mystery_at = CURRENT_TIMESTAMP,
        last_seen_at = CURRENT_TIMESTAMP,
        updated_at = CURRENT_TIMESTAMP;
"""

UPSERT_DOU_ALIAS_SQL = """
    INSERT INTO dou_alias_map (dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level, source)
    VALUES ($1, $2, $3, $4, $5, $6, 'tracker_unmask')
    ON CONFLICT (user_id) DO UPDATE SET
        dou_name = EXCLUDED.dou_name,
        sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE dou_alias_map.sec_uid END,
        display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE dou_alias_map.display_id END,
        pay_grade = GREATEST(dou_alias_map.pay_grade, EXCLUDED.pay_grade),
        cz_club_level = GREATEST(dou_alias_map.cz_club_level, EXCLUDED.cz_club_level),
        source = 'tracker_unmask',
        updated_at = CURRENT_TIMESTAMP;
"""


def acquire_file_lock():
    fp = open(LOCK_FILE_PATH, "w")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        return fp
    except BlockingIOError:
        fp.close()
        return None


async def sync_recent_pending_from_gifts(pool, min_diamonds: int) -> int:
    """从最近 7 天陈泽直播间补录累计 >= min_diamonds 的未还原神秘人，并自动清理已过期/已解出项"""
    async with pool.acquire() as conn:
        # 1. 标记超期 7 天的待查记录
        await conn.execute(
            """
            UPDATE mystery_pending_tracker
            SET status = 'expired', last_result = 'ttl_7d_expired'
            WHERE status = 'pending' AND expire_at <= CURRENT_TIMESTAMP;
            """
        )

        # 2. 找最近 7 天所有神秘人 VIP 白名单主播的直播间 (含陈泽主号、小号及后续扩展主播)
        vip_ids = sorted(str(x) for x in MYSTERY_VIP_ANCHOR_IDS)
        vip_rooms = await conn.fetch(
            """
            SELECT room_id, user_id AS anchor_id, created_at
            FROM rooms
            WHERE user_id = ANY($1::text[]) AND created_at >= CURRENT_TIMESTAMP - INTERVAL '7 days'
            ORDER BY created_at DESC;
            """,
            vip_ids,
        )
        if not vip_rooms:
            return 0

        room_anchor_map = {r["room_id"]: str(r["anchor_id"]) for r in vip_rooms}
        rids = list(room_anchor_map.keys())
        # 3. 聚合单场 >= min_diamonds 且仍有 user_id='111111' + webcast_uid 非空的记录
        rows = await conn.fetch(
            """
            SELECT room_id, webcast_uid,
                   MAX(user_name) AS user_name,
                   MAX(pay_grade) AS pay_grade,
                   MAX(fans_club_level) AS fans_club_level,
                   SUM(total_diamond_count)::int AS total_diamonds,
                   MIN(created_at) AS first_seen
            FROM live_gifts
            WHERE room_id = ANY($1::text[])
              AND user_id = '111111'
              AND webcast_uid IS NOT NULL
              AND webcast_uid != ''
              AND webcast_uid != '111111'
            GROUP BY room_id, webcast_uid
            HAVING SUM(total_diamond_count) >= $2;
            """,
            rids, int(min_diamonds),
        )

        synced = 0
        for r in rows:
            await conn.execute(
                """
                INSERT INTO mystery_pending_tracker (
                    room_id, webcast_uid, anchor_id, user_name,
                    pay_grade, fans_club_level, total_diamonds,
                    status, created_at, expire_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending', $8::timestamp, $8::timestamp + INTERVAL '7 days')
                ON CONFLICT (room_id, webcast_uid) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE mystery_pending_tracker.user_name END,
                    pay_grade = GREATEST(mystery_pending_tracker.pay_grade, EXCLUDED.pay_grade),
                    fans_club_level = GREATEST(mystery_pending_tracker.fans_club_level, EXCLUDED.fans_club_level),
                    total_diamonds = GREATEST(mystery_pending_tracker.total_diamonds, EXCLUDED.total_diamonds);
                """,
                r["room_id"], r["webcast_uid"], room_anchor_map.get(r["room_id"], str(TARGET_ANCHOR_ID)),
                r["user_name"] or "", int(r["pay_grade"] or 0),
                int(r["fans_club_level"] or 0) if room_anchor_map.get(r["room_id"]) == str(TARGET_ANCHOR_ID) else 0,
                int(r["total_diamonds"] or 0),
                r["first_seen"],
            )
            synced += 1

        # 4. 如果某条 pending 已经在线上被脱衣回溯完（live_gifts 中已无该 room_id+wuid 的 111111），顺手关闭
        active_set = {(r["room_id"], r["webcast_uid"]) for r in rows}
        pending_rows = await conn.fetch(
            "SELECT room_id, webcast_uid FROM mystery_pending_tracker WHERE status = 'pending' AND room_id = ANY($1::text[])",
            rids,
        )
        for pr in pending_rows:
            if (pr["room_id"], pr["webcast_uid"]) not in active_set:
                still_exists = await conn.fetchval(
                    "SELECT 1 FROM live_gifts WHERE room_id = $1 AND user_id = '111111' AND webcast_uid = $2 LIMIT 1",
                    pr["room_id"], pr["webcast_uid"],
                )
                if not still_exists:
                    await conn.execute(
                        """
                        UPDATE mystery_pending_tracker
                        SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP, last_result = 'already_backfilled'
                        WHERE room_id = $1 AND webcast_uid = $2 AND status = 'pending';
                        """,
                        pr["room_id"], pr["webcast_uid"],
                    )
        return synced


async def maintain_watchlist_decay(pool) -> tuple[int, int]:
    """对非置顶的 vip_mystery_watchlist 执行自动衰减与 45 天淘汰"""
    async with pool.acquire() as conn:
        # 1. 超过 45 天未开过神秘人且非置顶 -> 移出活跃预热池
        res_retire = await conn.execute(
            """
            UPDATE vip_mystery_watchlist
            SET is_active = FALSE, updated_at = CURRENT_TIMESTAMP
            WHERE is_pinned = FALSE AND is_active = TRUE
              AND COALESCE(last_mystery_at, updated_at) < CURRENT_TIMESTAMP - INTERVAL '45 days';
            """
        )
        # 2. 超过 14 天未开过神秘人且距离上次更新满 7 天 -> 权重 -10
        res_decay = await conn.execute(
            """
            UPDATE vip_mystery_watchlist
            SET priority = GREATEST(10, priority - 10), updated_at = CURRENT_TIMESTAMP
            WHERE is_pinned = FALSE AND is_active = TRUE
              AND COALESCE(last_mystery_at, updated_at) < CURRENT_TIMESTAMP - INTERVAL '14 days'
              AND updated_at < CURRENT_TIMESTAMP - INTERVAL '7 days'
              AND priority > 10;
            """
        )
        retired = int(res_retire.split()[-1]) if res_retire.startswith("UPDATE") else 0
        decayed = int(res_decay.split()[-1]) if res_decay.startswith("UPDATE") else 0
        return retired, decayed


async def handle_unmasked_hit(pool, redis, item: dict, real_info: dict):
    """守株待兔命中：回溯 live_gifts/live_chats + 补全 users + 反哺 dou_alias_map + 晋升 vip_mystery_watchlist"""
    room_id = item["room_id"]
    wuid = item["webcast_uid"]
    old_mask_name = item.get("user_name") or ""
    real_uid = real_info["user_id"]
    sec_uid = real_info["sec_uid"]
    display_id = real_info["display_id"]
    nickname = real_info["nickname"]
    pay_grade = max(int(item.get("pay_grade") or 0), int(real_info.get("pay_grade") or 0))
    club_lv = int(item.get("fans_club_level") or 0) if str(item.get("anchor_id") or "") == str(TARGET_ANCHOR_ID) else 0
    avatar = real_info["avatar_url"]
    gender = int(real_info.get("gender") or 0)

    async with pool.acquire() as conn:
        async with conn.transaction():
            res_g = await conn.execute(
                "UPDATE live_gifts SET user_id = $1 WHERE room_id = $2 AND user_id = '111111' AND webcast_uid = $3",
                real_uid, room_id, wuid,
            )
            res_c = await conn.execute(
                "UPDATE live_chats SET user_id = $1 WHERE room_id = $2 AND user_id = '111111' AND webcast_uid = $3",
                real_uid, room_id, wuid,
            )
            await conn.execute(
                UPSERT_USERS_SAFE_SQL,
                real_uid, sec_uid, display_id, nickname, gender, pay_grade, avatar,
            )
            await conn.execute(
                UPSERT_WATCHLIST_SQL,
                real_uid, sec_uid, display_id, nickname, pay_grade,
            )
            await conn.execute(
                """
                UPDATE mystery_pending_tracker
                SET status = 'resolved', resolved_user_id = $1, resolved_at = CURRENT_TIMESTAMP,
                    check_count = check_count + 1, last_checked_at = CURRENT_TIMESTAMP,
                    last_result = $2
                WHERE room_id = $3 AND webcast_uid = $4;
                """,
                real_uid, f"unmasked:{nickname}", room_id, wuid,
            )

            # 若当前名或历史匿名名属于 douXXXXXXX，保留最新一条写入 dou_alias_map (主键 user_id)
            latest_dou = ""
            if is_dou_nickname(nickname):
                latest_dou = nickname.lower()
            elif is_dou_nickname(old_mask_name):
                latest_dou = old_mask_name.lower()
            dou_names = {latest_dou} if latest_dou else set()
            if latest_dou:
                old_d = await conn.fetchval("SELECT dou_name FROM dou_alias_map WHERE user_id = $1", real_uid)
                if old_d and old_d != latest_dou:
                    dou_names.add(old_d)
                await conn.execute(
                    UPSERT_DOU_ALIAS_SQL,
                    latest_dou, real_uid, sec_uid, display_id, pay_grade, club_lv,
                )

        # 刷新 Redis dou 缓存
        for dname in dou_names:
            rows = await conn.fetch(
                "SELECT user_id, sec_uid, display_id, pay_grade, cz_club_level FROM dou_alias_map WHERE dou_name = $1",
                dname,
            )
            cands = [
                {
                    "id": str(r["user_id"]),
                    "sec_uid": r["sec_uid"] or "",
                    "display_id": r["display_id"] or "",
                    "pay_grade": int(r["pay_grade"] or 0),
                    "cz_club_level": int(r["cz_club_level"] or 0),
                }
                for r in rows
            ]
            if cands:
                await redis.setex(f"mystery:dou:{dname}", DOU_CACHE_TTL, orjson.dumps(cands))
            else:
                await redis.delete(f"mystery:dou:{dname}")

    g_cnt = int(res_g.split()[-1]) if res_g.startswith("UPDATE") else 0
    c_cnt = int(res_c.split()[-1]) if res_c.startswith("UPDATE") else 0
    logger.info(
        f"🎉 [守株待兔命中!] room={room_id} wuid={wuid[:18]}... ({old_mask_name}, {item['total_diamonds']}钻) "
        f"-> UID={real_uid} ({nickname} | Lv.{pay_grade}) | 回溯礼物 {g_cnt} 条, 弹幕 {c_cnt} 条 | 已晋升精兵池!"
    )


async def run_tracker(args):
    file_lock = acquire_file_lock()
    if not file_lock:
        logger.info("⏭️ 已有另一个 track_pending_mystery 实例正在运行 (flock)，本次自动跳过")
        return

    redis = aioredis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    redis_locked = False
    pool = None

    try:
        redis_locked = bool(await redis.set(REDIS_LOCK_KEY, str(os.getpid()), nx=True, ex=REDIS_LOCK_TTL))
        if not redis_locked:
            logger.info("⏭️ 已有另一个 track_pending_mystery 实例正在运行 (Redis锁)，本次自动跳过")
            return

        pool = await asyncpg.create_pool(dsn=os.environ["PG_DSN"], min_size=1, max_size=3, ssl=False)

        # Stage 1: 同步补录近 7 天 >= min_diamonds 的未还原高价值神秘人
        synced = await sync_recent_pending_from_gifts(pool, args.min_diamonds)

        # Stage 2: 维护精兵池自动衰减/淘汰
        retired, decayed = await maintain_watchlist_decay(pool)
        if retired or decayed:
            logger.info(f"🧹 [精兵池衰减] 移出45天不活跃={retired} 人 | 权重衰减={decayed} 人")

        # Stage 3: 拉取本轮待查列表 (严格限制上限 --max-checks)
        async with pool.acquire() as conn:
            targets = await conn.fetch(
                """
                SELECT t.room_id, t.webcast_uid, t.anchor_id,
                       COALESCE(NULLIF(r.sec_uid, ''), NULLIF(a.sec_uid, ''), '') AS sec_anchor_id,
                       t.user_name, t.pay_grade, t.fans_club_level,
                       t.total_diamonds, t.check_count, t.last_checked_at
                FROM mystery_pending_tracker t
                LEFT JOIN rooms r ON t.room_id = r.room_id
                LEFT JOIN authors a ON t.anchor_id = a.uid
                WHERE t.status = 'pending'
                  AND t.expire_at > CURRENT_TIMESTAMP
                  AND t.total_diamonds >= $1
                  AND (t.last_checked_at IS NULL OR t.last_checked_at < CURRENT_TIMESTAMP - ($2 || ' hours')::interval)
                ORDER BY t.total_diamonds DESC, t.last_checked_at ASC NULLS FIRST
                LIMIT $3;
                """,
                int(args.min_diamonds), str(args.recheck_hours), int(args.max_checks),
            )
            wl_active = await conn.fetchval("SELECT count(*) FROM vip_mystery_watchlist WHERE is_active = TRUE")

        logger.info(
            f"📋 [本轮概况] 补录高价值={synced} | 待蹲守检查={len(targets)} (上限 {args.max_checks}) | "
            f"精兵池活跃={wl_active} 人"
        )
        if args.dry_run or not targets:
            for t in targets:
                logger.info(
                    f"  [DryRun] room={t['room_id']} name={t['user_name']} Lv.{t['pay_grade']} "
                    f"club={t['fans_club_level']} diamonds={t['total_diamonds']} checks={t['check_count']} "
                    f"wuid={t['webcast_uid'][:18]}..."
                )
            return

        # 准备 ttwid
        from src.db.redis_client import init_redis, close_redis
        await init_redis(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))

        checked = 0
        resolved = 0
        consecutive_blocks = 0

        try:
            async with AsyncSession(impersonate="chrome124") as session:
                for idx, row in enumerate(targets):
                    item = dict(row)
                    room_id = item["room_id"]
                    wuid = item["webcast_uid"]

                    ttwid = await get_global_ttwid()
                    if not ttwid:
                        logger.warning("⚠️ 获取全局 ttwid 失败，提前结束本轮")
                        break

                    params = {
                        "aid": "6383",
                        "app_name": "douyin_web",
                        "live_id": "1",
                        "device_platform": "web",
                        "anchor_id": str(item.get("anchor_id") or TARGET_ANCHOR_ID),
                        "sec_anchor_id": item.get("sec_anchor_id") or CZ_SEC_ANCHOR_ID,
                        "current_room_id": str(room_id),
                        "target_webcast_uid": wuid,
                    }
                    headers = {
                        "Cookie": f"ttwid={ttwid};",
                        "Referer": "https://live.douyin.com/",
                    }

                    try:
                        resp = await session.get(
                            "https://live.douyin.com/webcast/user/profile/",
                            params=params,
                            headers=headers,
                            timeout=8,
                        )
                        j = resp.json()
                    except Exception as e:
                        consecutive_blocks += 1
                        logger.warning(f"⚠️ 请求异常 room={room_id} wuid={wuid[:16]}...: {e}")
                        if consecutive_blocks >= 3:
                            logger.warning("🛑 连续 3 次请求异常，为保护风控提前结束本轮")
                            break
                        await asyncio.sleep(random.uniform(args.min_delay, args.max_delay))
                        continue

                    checked += 1
                    status_code = j.get("status_code", -1)
                    data_obj = j.get("data") if isinstance(j.get("data"), dict) else {}
                    prompts = str(data_obj.get("prompts") or "")

                    # 账号注销 / 明确不存在
                    if status_code == 20001 or data_obj.get("message") == "User doesn't exists" or "不存在" in prompts:
                        async with pool.acquire() as conn:
                            await conn.execute(
                                """
                                UPDATE mystery_pending_tracker
                                SET status = 'expired', check_count = check_count + 1,
                                    last_checked_at = CURRENT_TIMESTAMP, last_result = $1
                                WHERE room_id = $2 AND webcast_uid = $3;
                                """,
                                f"not_found:{prompts or status_code}", room_id, wuid,
                            )
                        consecutive_blocks = 0
                    elif status_code != 0 or "暂时无法查看" in prompts:
                        # 临时拦截/风控：不误标过期，记录结果并在连续 3 次时提前退场
                        consecutive_blocks += 1
                        async with pool.acquire() as conn:
                            await conn.execute(
                                """
                                UPDATE mystery_pending_tracker
                                SET check_count = check_count + 1,
                                    last_checked_at = CURRENT_TIMESTAMP,
                                    last_result = $1
                                WHERE room_id = $2 AND webcast_uid = $3;
                                """,
                                f"blocked:{prompts or status_code}", room_id, wuid,
                            )
                        logger.warning(
                            f"⚠️ 触发提示/限流 ({prompts or status_code}) room={room_id} wuid={wuid[:16]}... "
                            f"(连续 {consecutive_blocks}/3)"
                        )
                        if consecutive_blocks == 2:
                            await get_global_ttwid(force_refresh=True)
                        if consecutive_blocks >= 3:
                            logger.warning("🛑 连续触发查看受限，主动结束本轮等待下次计划任务")
                            break
                    else:
                        consecutive_blocks = 0
                        base_info = (data_obj.get("user_profile") or {}).get("base_info") or {}
                        user_data = data_obj.get("user_data") or {}

                        real_uid = str(
                            base_info.get("id_str") or base_info.get("id")
                            or user_data.get("id_str") or user_data.get("id") or ""
                        )
                        sec_uid = str(base_info.get("sec_uid") or user_data.get("sec_uid") or "")
                        display_id = str(base_info.get("display_id") or user_data.get("display_id") or "")
                        nickname = str(base_info.get("nickname") or user_data.get("nickname") or "")
                        gender = int(base_info.get("gender") or user_data.get("gender") or 0)
                        pg = int((user_data.get("pay_grade") or {}).get("level") or 0)
                        avatar_urls = (base_info.get("avatar_thumb") or user_data.get("avatar_thumb") or {}).get("url_list") or []
                        avatar_uri = (base_info.get("avatar_thumb") or user_data.get("avatar_thumb") or {}).get("uri") or ""
                        clean_avatar = extract_filename(avatar_urls[0] if avatar_urls else avatar_uri)

                        if real_uid and real_uid not in ("0", "111111") and sec_uid != "111111":
                            await handle_unmasked_hit(pool, redis, item, {
                                "user_id": real_uid,
                                "sec_uid": sec_uid,
                                "display_id": display_id,
                                "nickname": nickname,
                                "gender": gender,
                                "pay_grade": pg,
                                "avatar_url": clean_avatar,
                            })
                            resolved += 1
                        else:
                            async with pool.acquire() as conn:
                                await conn.execute(
                                    """
                                    UPDATE mystery_pending_tracker
                                    SET check_count = check_count + 1,
                                        last_checked_at = CURRENT_TIMESTAMP,
                                        last_result = $1
                                    WHERE room_id = $2 AND webcast_uid = $3;
                                    """,
                                    f"still_masked:{nickname}", room_id, wuid,
                                )
                            logger.info(
                                f"⏳ 仍在穿马甲 room={room_id} ({item['total_diamonds']}钻) "
                                f"当前={nickname} wuid={wuid[:16]}... (第{item['check_count'] + 1}次检查)"
                            )

                    # 最后一条不需要再 sleep
                    if idx < len(targets) - 1:
                        delay = random.uniform(args.min_delay, args.max_delay)
                        await asyncio.sleep(delay)
        finally:
            await close_redis()

        logger.info(f"✅ [本轮完成] 检查={checked} | 脱衣实锤={resolved} | 精兵池活跃={wl_active}")

    finally:
        if redis_locked:
            try:
                await redis.delete(REDIS_LOCK_KEY)
            except Exception:
                pass
        await redis.aclose()
        if pool:
            await pool.close()
        try:
            fcntl.flock(file_lock.fileno(), fcntl.LOCK_UN)
            file_lock.close()
        except Exception:
            pass


def parse_args():
    p = argparse.ArgumentParser(description="VIP 直播间高价值神秘人 7 天慢速守株待兔追踪脚本")
    p.add_argument("--max-checks", type=int, default=25, help="单次运行最多检查条数上限 (默认 25)")
    p.add_argument("--min-diamonds", type=int, default=3000, help="最低累计打赏钻石门槛 (默认 3000)")
    p.add_argument("--min-delay", type=float, default=10.0, help="请求最小间隔秒数 (默认 10.0)")
    p.add_argument("--max-delay", type=float, default=15.0, help="请求最大间隔秒数 (默认 15.0)")
    p.add_argument("--recheck-hours", type=float, default=3.0, help="同一条记录最小重查间隔小时数 (默认 3.0)")
    p.add_argument("--dry-run", action="store_true", help="仅同步并列出待查项，不发起网络请求")
    return p.parse_args()


if __name__ == "__main__":
    asyncio.run(run_tracker(parse_args()))
