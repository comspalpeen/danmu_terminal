from fastapi import APIRouter, HTTPException, Query, Request
import logging
import orjson as json

from backend_api.common.database import get_redis, get_db
from backend_api.common.utils import build_avatar_url

# 全部引入自 main_api 本地业务层
from backend_api.main_api.routers.single_czlevel_services import (
    get_dynamic_settings,
    fetch_user_record_from_db,
    evaluate_business_shields,
    execute_network_update,
    parse_query_target,
    check_blacklist_reason
)

logger = logging.getLogger("MainAPI_CzLevel")
router = APIRouter(tags=["czlevel_single"])
@router.get("/api/czlevel/author")
async def get_cz_author_info():
    pool = get_db()
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM authors WHERE sec_uid = 'MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78' LIMIT 1")
            if not row: return {"error": "未找到陈泽的档案数据"}
            res = dict(row)
            res["avatar"] = build_avatar_url(res.get("avatar"))
            return res
    except Exception as e:
        raise HTTPException(status_code=500, detail="数据库查询异常")
@router.get("/api/czlevel")
async def check_cz_level(request: Request, display_id: str = Query(None), force: bool = Query(False)):
    # 彻底移除了 user_id 查询参数
    query_str = (display_id or "").strip()

    if not query_str: 
        raise HTTPException(status_code=400, detail="查询参数不能为空")

    pool = get_db()
    redis = await get_redis()
    settings = await get_dynamic_settings(redis)
    api_switch = settings["single_api_switch"]

    target_sec_uid, target_display_id = parse_query_target(query_str)

    # 强制更新防抖冷却（单目标 10 秒内只允许强刷一次）
    if force and redis:
        cd_target = (target_sec_uid or target_display_id or query_str).strip().lower()
        force_cd_key = f"czlevel:force_cd:{cd_target}"
        try:
            locked = await redis.set(force_cd_key, "1", ex=10, nx=True)
            if not locked:
                raise HTTPException(status_code=429, detail="强制更新过于频繁，请 10 秒后再试")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"❌ 强制更新防抖锁异常: {e}")
    
    user_record = None
    try: 
        # 去掉传入 user_id 参数
        user_record = await fetch_user_record_from_db(pool, target_sec_uid, target_display_id)
    except Exception as e: 
        logger.error(f"❌ 查库异常: {e}")
        
    target_user_id = ""
    if user_record:
        # 如果查到记录，仅供内部组装数据和落库时使用
        target_user_id = str(user_record.get('user_id', ''))
        if not target_sec_uid: target_sec_uid = user_record.get('sec_uid')
        if not target_display_id: target_display_id = user_record.get('display_id')

    if not force:
        shield_result = evaluate_business_shields(
            user_record,
            query_str,
            target_sec_uid,
            target_display_id,
            settings["enable_zero_level_shield"],
            settings["active_shield_days"],
            settings["inactive_api_shield_days"],
        )
        if shield_result: 
            if isinstance(shield_result, dict): shield_result["user_id"] = target_user_id
            return shield_result

        if api_switch == 0:
            raw_level = user_record['raw_cz_level'] if user_record else None
            club_status = user_record.get('user_fans_club_status') if user_record else 0
            eff_level = 0 if club_status in (3, -1) else (raw_level if raw_level is not None else 0)
            return {
                "user_id": target_user_id, "sec_uid": user_record['sec_uid'] if user_record else (target_sec_uid or ""),
                "display_id": target_display_id or query_str, "nickname": user_record['user_name'] if user_record else "未知用户",
                "avatar": build_avatar_url(user_record['avatar_url']) if user_record else "", "level": eff_level,
                "source": "database_only", "passed": eff_level >= 12,
            }

        # 黑名单拦截（仅针对非强制单次查询联网）
        if redis and target_display_id:
            bl_reason = await check_blacklist_reason(redis, target_display_id)
            if bl_reason:
                raw_level = user_record['raw_cz_level'] if user_record and user_record.get('raw_cz_level') is not None else 0
                return {
                    "user_id": target_user_id,
                    "sec_uid": (user_record['sec_uid'] if user_record else "") or (target_sec_uid or ""),
                    "display_id": target_display_id or query_str,
                    "nickname": user_record['user_name'] if user_record else "查无此人",
                    "avatar": build_avatar_url(user_record['avatar_url']) if user_record else "",
                    "level": raw_level,
                    "source": bl_reason,
                    "passed": raw_level >= 12,
                }

        # ==========================================
        # 之前修复过的 Redis 缓存读取逻辑
        # ==========================================
        if redis:
            try:
                cached_val = None
                if target_sec_uid:
                    cached_val = await redis.get(f"czlevel:cache:{target_sec_uid}")
                if not cached_val and target_display_id:
                    cached_val = await redis.get(f"czlevel:cache:{target_display_id}")
                if cached_val: 
                    return json.loads(cached_val)
            except Exception as e: 
                logger.error(f"❌ 读取 Redis 缓存异常: {e}")

    # 缓存未命中或强制更新，执行网络爬取
    success, final_res = await execute_network_update(
        pool, redis, target_sec_uid, target_display_id, target_user_id, force=force
    )
    if success and final_res: return final_res
        
    return {
        "user_id": target_user_id, "sec_uid": target_sec_uid or "", "display_id": target_display_id or query_str,
        "nickname": user_record['user_name'] if user_record else "未知用户", "avatar": build_avatar_url(user_record['avatar_url']) if user_record else "",
        "level": user_record['raw_cz_level'] if user_record and user_record['raw_cz_level'] is not None else 0, "source": "convert_failed", "passed": False
    }