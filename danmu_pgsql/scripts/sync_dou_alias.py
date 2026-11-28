#!/usr/bin/env python3
"""
独立离线/定时脚本：通过自适应 count 缩减深度扫描陈泽粉丝团列表 (约 8000~9000 名，最低约 15 级)，
全量提取 douXXXXXXX -> 真实 user_id / sec_uid / display_id 映射，写入 PostgreSQL dou_alias_map 并热刷 Redis。
用法:
  /www/server/pyporject_evn/danmu_pgsql_venv/bin/python /www/danmu_terminal/danmu_pgsql/scripts/sync_dou_alias.py
"""
import asyncio
import logging
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import aiohttp
import asyncpg
import orjson as json
from dotenv import load_dotenv
from redis import asyncio as aioredis

load_dotenv(os.path.join(ROOT_DIR, ".env"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(message)s")
logger = logging.getLogger("SyncDouAlias")

SEC_ANCHOR_ID = "MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78"
DOU_CACHE_TTL = 86400 * 5


def is_dou_nickname(name: str) -> bool:
    return bool(name) and len(name) == 10 and name[:3].lower() == "dou" and name[3:].isdigit()


async def main():
    pg_dsn = os.environ["PG_DSN"]
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=1, max_size=3, ssl=False)
    redis = aioredis.from_url(redis_url)

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT cookie FROM settings_cookies WHERE status = 'valid' ORDER BY updated_at DESC LIMIT 1"
            )
        if not row or not row["cookie"]:
            logger.error("数据库中无有效 Cookie，终止扫描")
            return

        url = "https://webcast.amemv.com/webcast/fansclub/club_user_list/"
        headers = {"Cookie": row["cookie"]}
        base_params = {
            "aid": "6383", "app_name": "douyin_web", "live_id": "1",
            "device_platform": "web", "sec_anchor_id": SEC_ANCHOR_ID,
        }

        collected_dou = {}
        offset = 0
        max_offset = 9500
        count_steps = [150, 100, 50, 20, 10]
        step_idx = 0
        min_level = 20

        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=6)) as session:
            while offset < max_offset and step_idx < len(count_steps):
                cur_count = count_steps[step_idx]
                got_list = None
                for attempt in range(1, 7):
                    params = {**base_params, "offset": str(offset), "count": str(cur_count)}
                    try:
                        async with session.get(url, headers=headers, params=params, timeout=10) as resp:
                            if resp.status != 200:
                                await asyncio.sleep(0.8 * attempt)
                                continue
                            j = await resp.json(content_type=None)
                        ul = (j.get("data") or {}).get("club_user_list") or []
                        if not ul:
                            await asyncio.sleep(0.6 * attempt)
                            continue
                        masked = any(
                            "***" in (it.get("user_info") or {}).get("nickname", "")
                            and "111111" in (it.get("user_info") or {}).get("display_id", "")
                            for it in ul
                        )
                        if masked:
                            await asyncio.sleep(1.5 * attempt)
                            continue
                        got_list = ul
                        break
                    except Exception:
                        await asyncio.sleep(1.0 * attempt)

                if not got_list:
                    step_idx += 1
                    if step_idx < len(count_steps):
                        logger.info(f"offset={offset} 触及 count={cur_count} 临界，切换 count={count_steps[step_idx]}")
                    continue

                for item in got_list:
                    ui = item.get("user_info") or {}
                    fi = item.get("user_fansclub_info") or {}
                    uid = ui.get("id_str", "")
                    if not uid or uid == "111111":
                        continue
                    lvl = max(int(fi.get("level") or 0), int(((ui.get("fans_club") or {}).get("data") or {}).get("level") or 0))
                    if 0 < lvl < min_level:
                        min_level = lvl
                    nn = ui.get("nickname") or ""
                    if is_dou_nickname(nn):
                        pg = int((ui.get("pay_grade") or {}).get("level") or 0)
                        if pg == 0:
                            for b in (ui.get("badge_image_list_v2") or ui.get("badge_image_list") or []):
                                if b.get("image_type") == 1:
                                    pg = int((b.get("content") or {}).get("level") or 0)
                                    break
                        collected_dou[uid] = (
                            nn.lower(), uid, ui.get("sec_uid", ""), ui.get("display_id", ""), pg, lvl, "club_deep_script"
                        )

                offset += len(got_list)
                if offset % 1000 < cur_count:
                    logger.info(f"进度: offset={offset}, 最低等级=Lv.{min_level}, 累计 dou={len(collected_dou)}")

        logger.info(f"扫描结束: 总覆盖 offset={offset}, 最低等级=Lv.{min_level}, 捕获 dou 用户={len(collected_dou)}")

        if collected_dou:
            upsert_sql = """
                INSERT INTO dou_alias_map (dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level, source)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (user_id) DO UPDATE SET
                    dou_name = EXCLUDED.dou_name,
                    sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE dou_alias_map.sec_uid END,
                    display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE dou_alias_map.display_id END,
                    pay_grade = GREATEST(dou_alias_map.pay_grade, EXCLUDED.pay_grade),
                    cz_club_level = GREATEST(dou_alias_map.cz_club_level, EXCLUDED.cz_club_level),
                    source = EXCLUDED.source,
                    updated_at = CURRENT_TIMESTAMP;
            """
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.executemany(upsert_sql, list(collected_dou.values()))
                    await conn.execute(
                        """
                        UPDATE dou_alias_map d
                        SET pay_grade = GREATEST(d.pay_grade, COALESCE(u.pay_grade, 0))
                        FROM users u
                        WHERE d.user_id = u.user_id AND u.pay_grade > d.pay_grade;
                        """
                    )
                rows = await conn.fetch("SELECT dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level FROM dou_alias_map")

            grouped = {}
            for r in rows:
                grouped.setdefault(r["dou_name"], []).append({
                    "id": str(r["user_id"]),
                    "sec_uid": r["sec_uid"] or "",
                    "display_id": r["display_id"] or "",
                    "pay_grade": int(r["pay_grade"] or 0),
                    "cz_club_level": int(r["cz_club_level"] or 0),
                })
            stale_keys = []
            async for k in redis.scan_iter(match="mystery:dou:*", count=500):
                k_str = k.decode("utf-8") if isinstance(k, bytes) else str(k)
                if k_str[len("mystery:dou:"):] not in grouped:
                    stale_keys.append(k_str)
            pipe = redis.pipeline()
            if stale_keys:
                pipe.delete(*stale_keys)
            for dname, cands in grouped.items():
                pipe.setex(f"mystery:dou:{dname}", DOU_CACHE_TTL, json.dumps(cands))
            await pipe.execute()
            if stale_keys:
                logger.info(f"已清理 {len(stale_keys)} 个过期旧 dou 缓存键")
            logger.info(f"入库与 Redis 同步完成! 全局 dou_alias_map 总计 {len(grouped)} 个昵称 / {len(rows)} 条记录")
    finally:
        await redis.aclose()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
