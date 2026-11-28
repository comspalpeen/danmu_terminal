import aiohttp
import logging
import time
import orjson as json
from datetime import datetime
import re

BLACKLIST_INVALID_KEY = "czlevel:blacklist:invalid_did"
BLACKLIST_ZERO_KEY = "czlevel:blacklist:zero_level"
BLACKLIST_MAX_SIZE = 200000
from backend_api.common.utils import build_avatar_url, get_ttwid
from backend_api.czlevel_api.routers.services import _to_int
from curl_cffi.requests import AsyncSession
logger = logging.getLogger("MainAPI_CzLevelSharedService")

UPSERT_USERS_SQL = """
    INSERT INTO users (user_id, sec_uid, display_id, user_name, gender, pay_grade, avatar_url)
    VALUES ($1, $2, $3, $4, $5, $6, $7)
    ON CONFLICT (user_id) DO UPDATE SET
        sec_uid      = CASE WHEN EXCLUDED.sec_uid != '' AND EXCLUDED.sec_uid != '111111' THEN EXCLUDED.sec_uid ELSE users.sec_uid END,
        display_id   = CASE WHEN EXCLUDED.display_id != '' AND EXCLUDED.display_id != '111111' THEN EXCLUDED.display_id ELSE users.display_id END,
        user_name    = CASE
            WHEN EXCLUDED.user_name IS NULL OR EXCLUDED.user_name = '' THEN users.user_name
            WHEN (EXCLUDED.user_name LIKE '神秘人%' OR EXCLUDED.user_name ~* '^dou[0-9]{7}$')
                 AND users.user_name IS NOT NULL AND users.user_name != '' THEN users.user_name
            ELSE EXCLUDED.user_name
        END,
        gender       = CASE WHEN EXCLUDED.gender != 0 THEN EXCLUDED.gender ELSE users.gender END,
        pay_grade    = GREATEST(users.pay_grade, EXCLUDED.pay_grade),
        avatar_url   = CASE
            WHEN EXCLUDED.avatar_url IS NULL OR EXCLUDED.avatar_url = '' THEN users.avatar_url
            WHEN (
                EXCLUDED.user_name LIKE '神秘人%'
                OR EXCLUDED.user_name ~* '^dou[0-9]{7}$'
                OR EXCLUDED.avatar_url ILIKE '%mystery%'
                OR EXCLUDED.avatar_url ILIKE '%mosaic-legacy%'
            ) AND users.avatar_url IS NOT NULL AND users.avatar_url != '' THEN users.avatar_url
            ELSE EXCLUDED.avatar_url
        END,
        updated_at   = CURRENT_TIMESTAMP;
"""

UPSERT_DOU_ALIAS_SQL = """
    INSERT INTO dou_alias_map (dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level, source)
    VALUES ($1, $2, $3, $4, $5, $6, 'czlevel_api')
    ON CONFLICT (user_id) DO UPDATE SET
        dou_name = EXCLUDED.dou_name,
        sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE dou_alias_map.sec_uid END,
        display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE dou_alias_map.display_id END,
        pay_grade = GREATEST(dou_alias_map.pay_grade, EXCLUDED.pay_grade),
        cz_club_level = GREATEST(dou_alias_map.cz_club_level, EXCLUDED.cz_club_level),
        source = 'czlevel_api',
        updated_at = CURRENT_TIMESTAMP;
"""

UPSERT_CZFANS_SQL = """
    INSERT INTO cz_fans (user_id, cz_club_level, user_fans_club_status, api_update_time, last_active_time)
    VALUES ($1, CASE WHEN $3 = 3 THEN 0 ELSE $2 END, $3, CURRENT_TIMESTAMP, NULL)
    ON CONFLICT (user_id) DO UPDATE SET
        cz_club_level         = CASE
            WHEN EXCLUDED.user_fans_club_status = 3 THEN 0
            ELSE GREATEST(cz_fans.cz_club_level, EXCLUDED.cz_club_level)
        END,
        user_fans_club_status = EXCLUDED.user_fans_club_status,
        api_update_time       = CURRENT_TIMESTAMP;
"""

MARK_CANCELLED_CZFANS_SQL = """
    INSERT INTO cz_fans (user_id, cz_club_level, user_fans_club_status, api_update_time, last_active_time)
    VALUES ($1, 0, 3, CURRENT_TIMESTAMP, NULL)
    ON CONFLICT (user_id) DO UPDATE SET
        cz_club_level         = 0,
        user_fans_club_status = 3,
        api_update_time       = CURRENT_TIMESTAMP;
"""

async def add_to_blacklist(redis, key: str, display_id: str, max_size: int = BLACKLIST_MAX_SIZE):
    did = str(display_id or "").strip().lower()
    if not redis or not did:
        return
    try:
        await redis.zadd(key, {did: int(time.time())})
        card = await redis.zcard(key)
        if card > max_size:
            await redis.zremrangebyrank(key, 0, card - max_size - 1)
    except Exception as e:
        logger.error(f"❌ 写入黑名单异常 [{key}][{did}]: {e}")

async def remove_from_blacklists(redis, display_id: str, remove_invalid: bool = True, remove_zero: bool = True):
    did = str(display_id or "").strip().lower()
    if not redis or not did:
        return
    try:
        pipe = redis.pipeline()
        if remove_invalid:
            pipe.zrem(BLACKLIST_INVALID_KEY, did)
        if remove_zero:
            pipe.zrem(BLACKLIST_ZERO_KEY, did)
        await pipe.execute()
    except Exception as e:
        logger.error(f"❌ 移除黑名单异常 [{did}]: {e}")

async def check_blacklist_reason(redis, display_id: str):
    did = str(display_id or "").strip().lower()
    if not redis or not did:
        return None
    try:
        pipe = redis.pipeline()
        pipe.zscore(BLACKLIST_INVALID_KEY, did)
        pipe.zscore(BLACKLIST_ZERO_KEY, did)
        is_invalid, is_zero = await pipe.execute()
        if is_invalid is not None:
            return "blacklist_invalid_did"
        if is_zero is not None:
            return "blacklist_zero_level"
    except Exception as e:
        logger.error(f"❌ 检查黑名单异常 [{did}]: {e}")
    return None

def parse_query_target(query_str: str):
    sec_uid_match = re.search(r'(?:user/|sec_uid=)?(MS4wLjABAAAA[A-Za-z0-9_\-]+)', query_str)
    target_sec_uid = sec_uid_match.group(1) if sec_uid_match else None
    target_display_id = None if target_sec_uid else query_str
    return target_sec_uid, target_display_id

def _to_bool(value, default: bool) -> bool:
    if value in (None, ""): return default
    if isinstance(value, bool): return value
    normalized = str(value).strip().lower()
    return normalized in {"1", "true", "yes", "on"}

# 1. 动态配置 (🛡️ 已修复：完整读取并解析熔断开关)
async def get_dynamic_settings(redis) -> dict:
    settings = {
        "single_api_switch": 1, 
        "enable_zero_level_shield": True, 
        "active_shield_days": 3,
        "enable_uid_network_fetch": True,  # 默认允许
        "inactive_api_shield_days": 30,
    }
    if not redis: return settings
    try:
        pipe = redis.pipeline()
        pipe.get("setting:single_api_switch")
        pipe.get("setting:enable_zero_level_shield")
        pipe.get("setting:active_shield_days")
        pipe.get("setting:czlevel_api_switch")
        pipe.get("setting:enable_uid_network_fetch") # 👈 修复：从 Redis 读取
        pipe.get("setting:inactive_api_shield_days")
        results = await pipe.execute()
        
        legacy_api_switch = _to_int(results[3], settings["single_api_switch"])
        settings["single_api_switch"] = _to_int(results[0], legacy_api_switch)
        settings["enable_zero_level_shield"] = _to_bool(results[1], settings["enable_zero_level_shield"])
        settings["active_shield_days"] = _to_int(results[2], settings["active_shield_days"])
        settings["enable_uid_network_fetch"] = _to_bool(results[4], settings["enable_uid_network_fetch"]) # 👈 修复：正确赋值
        settings["inactive_api_shield_days"] = _to_int(results[5], settings["inactive_api_shield_days"])
    except Exception as e:
        logger.error(f"❌ 读取动态配置异常: {e}")
    return settings

# 2. 单用户查库 (🛡️ 已修复：支持传真实 user_id 查库并携带粉丝团状态)
async def fetch_user_record_from_db(pool, target_sec_uid=None, target_display_id=None, target_user_id=None):
    async with pool.acquire() as conn:
        sql = """
            SELECT u.user_id, u.sec_uid, u.display_id, u.user_name, u.avatar_url,
                   f.cz_club_level AS raw_cz_level, f.user_fans_club_status, f.api_update_time, f.last_active_time
            FROM users u LEFT JOIN cz_fans f ON u.user_id = f.user_id
        """
        if target_sec_uid: return await conn.fetchrow(f"{sql} WHERE u.sec_uid = $1 LIMIT 1", target_sec_uid)
        if target_display_id: return await conn.fetchrow(f"{sql} WHERE u.display_id = $1 LIMIT 1", target_display_id)
        if target_user_id: return await conn.fetchrow(f"{sql} WHERE u.user_id = $1 LIMIT 1", str(target_user_id))
    return None

# 3. 业务防刷盾
def evaluate_business_shields(
    user_record,
    query_str: str,
    target_sec_uid: str,
    target_display_id: str,
    enable_zero_shield: bool,
    active_shield_days: int,
    inactive_api_shield_days: int = 30,
):
    if not user_record or user_record.get('raw_cz_level') is None: return None
    raw_level = user_record['raw_cz_level']
    club_status = user_record.get('user_fans_club_status') or 0
    base_resp = {
        "sec_uid":    user_record['sec_uid'] or "",
        "display_id": user_record['display_id'] or target_display_id or query_str,
        "nickname":   user_record['user_name'] or "未知用户",
        "avatar":     build_avatar_url(user_record['avatar_url']),
        "level":      raw_level,
        "passed":     raw_level >= 12,
    }
    # 状态 3 或 -1 视为注销账号本地拦截，等级归 0
    if club_status in (3, -1):
        return {**base_resp, "level": 0, "passed": False, "source": "database_cancelled_blocked"}
    if raw_level >= 12: return {**base_resp, "source": "database"}
    if enable_zero_shield and raw_level == 0: return {**base_resp, "source": "database_zero_blocked"}

    # api_update_time - last_active_time > N 天拦截（任一为空均视为可查）
    api_update_time = user_record.get('api_update_time')
    last_active = user_record.get('last_active_time')
    if (
        inactive_api_shield_days > 0
        and api_update_time is not None
        and last_active is not None
        and (api_update_time - last_active).total_seconds() > inactive_api_shield_days * 86400
    ):
        return {**base_resp, "source": "database_inactive_api_blocked"}

    if (active_shield_days > 0 and 0 < raw_level <= 10 and last_active and 
        (datetime.now() - last_active).days < active_shield_days):
        return {**base_resp, "source": "database_recent_blocked"}
    return None

async def update_display_id_in_db(pool, display_id: str, sec_uid: str):
    if not display_id: return
    try:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE users SET display_id = $1, updated_at = CURRENT_TIMESTAMP WHERE sec_uid = $2 AND display_id != $1", display_id, sec_uid)
    except Exception as e:
        logger.error(f"❌ 更新 display_id 失败 [{sec_uid}]: {e}")

async def upsert_user_data(pool, latest_data: dict, target_display_id: str):
    if not latest_data.get('display_id') and target_display_id: 
        latest_data['display_id'] = target_display_id
    user_id = latest_data.get('user_id')
    cz_level = latest_data.get('cz_club_level', 0)
    club_status = latest_data.get('user_fans_club_status', 0)
    if not user_id: return
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                user_exists = await conn.fetchval("SELECT 1 FROM cz_fans WHERE user_id = $1", user_id)
                if user_exists or cz_level >= 1 or club_status >= 1:
                    await conn.execute(
                        UPSERT_USERS_SQL, 
                        user_id, latest_data.get('sec_uid', ''), latest_data.get('display_id', ''),
                        latest_data.get('user_name', '未知用户'), latest_data.get('gender', 0), 
                        latest_data.get('pay_grade', 0), latest_data.get('avatar_url', '')
                    )
                    await conn.execute(UPSERT_CZFANS_SQL, user_id, cz_level, club_status)
                # 若解析出 douXXXXXXX 真实身份，顺手反哺全局 dou_alias_map
                u_name = str(latest_data.get('user_name') or '')
                if len(u_name) == 10 and u_name[:3].lower() == 'dou' and u_name[3:].isdigit() and str(user_id) != '111111':
                    await conn.execute(
                        UPSERT_DOU_ALIAS_SQL,
                        u_name.lower(), str(user_id),
                        latest_data.get('sec_uid', ''), latest_data.get('display_id', ''),
                        int(latest_data.get('pay_grade') or 0), int(cz_level or 0)
                    )
    except Exception as e:
        logger.error(f"❌ UPSERT 用户数据失败: {e}")

async def fetch_sec_uid(session: AsyncSession, display_id: str, redis=None, force: bool = False) -> str:
    display_id = str(display_id).strip()
    cache_key = f"map:did2sec:{display_id}"
    
    if redis and not force:
        try:
            cached_val = await redis.get(cache_key)
            if cached_val: 
                return cached_val.decode() if isinstance(cached_val, bytes) else cached_val
        except Exception as e:
            logger.error(f"读取 sec_uid 缓存异常: {e}")
        
    url = f"https://www.iesdouyin.com/web/api/v2/user/info/?unique_id={display_id}"
    
    try:
        resp = await session.get(url, timeout=5)
        
        if resp.status_code != 200:
            logger.warning(f"获取 sec_uid 接口响应异常 [{display_id}]: 状态码 {resp.status_code}")
            return ""

        data = resp.json()
        status_code = data.get("status_code", 0)
        if status_code != 0:
            status_msg = str(data.get("status_msg") or "")
            logger.info(f"获取 sec_uid 失败 [{display_id}]: status_code={status_code}, msg={status_msg}")
            if status_code == 5 or "参数不合法" in status_msg:
                await add_to_blacklist(redis, BLACKLIST_INVALID_KEY, display_id)
                return "INVALID_PARAM"
            return "USER_NOT_FOUND" 
            
        user_info = data.get("user_info") or {}
        special_state = user_info.get("special_state_info") or {}
        special_title = str(special_state.get("title") or "")
        special_content = str(special_state.get("content") or "")
        if (
            special_state.get("special_state") == 1
            or "注销" in special_title
            or "注销" in special_content
        ):
            logger.info(f"⚠️ 获取 sec_uid 检测到账号已注销 [{display_id}]: {special_title or special_content}")
            await add_to_blacklist(redis, BLACKLIST_INVALID_KEY, display_id)
            return "USER_CANCELLED"

        sec_uid = user_info.get("sec_uid", "")
        
        if sec_uid and redis:
            if force:
                await remove_from_blacklists(redis, display_id, remove_invalid=True, remove_zero=False)
            try: 
                await redis.setex(cache_key, 21600, sec_uid)
            except Exception as e:
                logger.error(f"写入 sec_uid 缓存失败: {e}")
                
        return sec_uid
        
    except Exception as e:
        logger.error(f"网络请求获取 sec_uid 异常 [{display_id}]: {e}")
        
    return ""

async def fetch_live_profile(session: AsyncSession, sec_uid: str, user_id: str, ttwid: str) -> dict:
    if sec_uid and str(sec_uid).strip():
        uid_param = f"&sec_target_uid={sec_uid.strip()}"
    elif user_id and str(user_id).strip():
        uid_param = f"&target_uid={user_id.strip()}"
    else:
        logger.warning("fetch_live_profile 未接收到有效的 sec_uid 或 user_id，放弃请求")
        return {}

    url = (f"https://live.douyin.com/webcast/user/profile/?aid=6383&app_name=douyin_web&live_id=1&device_platform=web&language=zh-CN"
           f"{uid_param}&anchor_id=63871524957&sec_anchor_id=MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78&current_room_id=7613431014626822954")
    
    try:
        resp = await session.get(url, headers={"Cookie": f"ttwid={ttwid};"}, timeout=5)
        
        try:
            res_json = resp.json()
        except Exception:
            res_json = {}

        # 检查是否为注销账号 (抖音返回 status_code 20001 / User doesn't exists / 该用户不存在)
        if (
            res_json.get("status_code") == 20001
            or (isinstance(res_json.get("data"), dict) and res_json.get("data", {}).get("message") == "User doesn't exists")
            or (isinstance(res_json.get("data"), dict) and res_json.get("data", {}).get("prompts") == "该用户不存在")
        ):
            logger.info(f"⚠️ 目标账号已注销 [参数: {uid_param}]")
            return {
                "is_cancelled": True,
                "user_fans_club_status": 3,
                "cz_club_level": 0
            }

        if resp.status_code == 200:
            profile = res_json.get("data", {}).get("user_profile", {}) if isinstance(res_json.get("data"), dict) else {}
            if profile:
                b_info = profile.get("base_info", {})
                
                # 提取基础字段
                raw_user_id = str(b_info.get("id", ""))
                parsed_sec_uid = b_info.get("sec_uid", "")
                parsed_display_id = b_info.get("display_id", "")
                
                # ====================================================================
                # 🎯 匿名用户深挖逻辑：精准狙击 111111
                # ====================================================================
                if raw_user_id == "111111":
                    real_user_id = ""
                    
                    # 方案 1: 从底层元素礼物图鉴的埋点事件中提取
                    bottom_elements = profile.get("open_area", {}).get("business_area_v3", {}).get("bottom_element_list", [])
                    for elem in bottom_elements:
                        # 尝试读埋点参数
                        uid_from_event = elem.get("extra_info", {}).get("show_event_params", {}).get("to_user_id", "")
                        if uid_from_event and uid_from_event != "0":
                            real_user_id = uid_from_event
                            break
                        
                        # 尝试读 Scheme 链接中的 target_user_id
                        scheme_url = elem.get("extra_info", {}).get("scheme", "")
                        if scheme_url:
                            scheme_match = re.search(r'target_user_id(?:=|%3D)(\d+)', scheme_url)
                            if scheme_match:
                                real_user_id = scheme_match.group(1)
                                break

                    # 方案 2: 从礼物展览馆入口链接提取 (新增)
                    if not real_user_id:
                        gift_exhibition_url = profile.get("gift_exhibition_home_stats", {}).get("exhibition_entrance_url", "")
                        if gift_exhibition_url:
                            exhibition_match = re.search(r'profile_user_id(?:=|%3D)(\d+)', gift_exhibition_url)
                            if exhibition_match:
                                real_user_id = exhibition_match.group(1)

                    # 方案 3: 从活动勋章跳转链接中提取 (兼容 URL 编码)
                    if not real_user_id:
                        badge_url = profile.get("activity_badges", {}).get("open_url", "")
                        if badge_url:
                            # 兼容 target_uid=xxx 或 target_uid%3Dxxx
                            badge_match = re.search(r'target_uid(?:=|%3D)(\d+)', badge_url)
                            if badge_match:
                                real_user_id = badge_match.group(1)
                    
                    # 结果校验与脏数据销毁
                    if real_user_id and real_user_id != "111111":
                        logger.info(f"🔍 成功通过深挖(多级降级)获取匿名用户真实 user_id: {real_user_id}")
                        raw_user_id = real_user_id
                        # ⚠️ 关键操作：彻底清空无效脱敏占位符，保护数据库
                        parsed_sec_uid = ""
                        parsed_display_id = ""
                    else:
                        logger.warning(f"⚠️ 遇到脱敏匿名用户(111111)且全部 3 种深挖策略均失败，已丢弃脏数据")
                        return {}
                # ====================================================================
                # 正常解析与返回
                # ====================================================================
                raw_uri = b_info.get("avatar_thumb", {}).get("uri", "") if isinstance(b_info.get("avatar_thumb", {}), dict) else ""
                avatar_uri = raw_uri.split("/")[-1] if "/" in raw_uri else raw_uri
                
                fans_club = profile.get("fans_club", {}) if isinstance(profile.get("fans_club"), dict) else {}
                fans_club_data = fans_club.get("data", {}) if isinstance(fans_club.get("data"), dict) else {}
                club_level = fans_club_data.get("level", 0) if isinstance(fans_club_data, dict) else 0
                club_status = fans_club_data.get("user_fans_club_status", 0) if isinstance(fans_club_data, dict) else 0

                user_data_obj = res_json.get("data", {}).get("user_data", {}) if isinstance(res_json.get("data"), dict) else {}
                pay_grade_level = int((user_data_obj.get("pay_grade") or {}).get("level") or 0) if isinstance(user_data_obj, dict) else 0
                return {
                    "user_id": raw_user_id, 
                    "sec_uid": parsed_sec_uid, 
                    "display_id": parsed_display_id,
                    "user_name": b_info.get("nickname", "未知用户"), 
                    "gender": b_info.get("gender", 0), 
                    "pay_grade": pay_grade_level,
                    "avatar_url": avatar_uri,
                    "cz_club_level": int(club_level or 0),
                    "user_fans_club_status": int(club_status or 0),
                    "is_cancelled": False,
                }
    except Exception as e:
        logger.error(f"❌ 获取 Profile 失败 [参数: {uid_param}]: {e}")
    return {}

async def cache_czlevel_result(redis, final_res: dict, latest_data: dict, target_sec_uid: str, target_display_id: str):
    if not redis: return
    valid_sec_uid = latest_data.get('sec_uid') or target_sec_uid
    valid_display_id = latest_data.get('display_id') or target_display_id
    try:
        pipe = redis.pipeline()
        if final_res["level"] >= 12:
            # 满级后清除可能残留的低级单查缓存，并清除旧批量缓存以便下次查库回写最新
            if valid_sec_uid: pipe.delete(f"czlevel:cache:{valid_sec_uid}")
            if valid_display_id:
                pipe.delete(f"czlevel:cache:{valid_display_id}")
                pipe.delete(f"czlevel:did:{str(valid_display_id).lower()}")
            await pipe.execute()
            return
        cache_data = {**final_res, "source": "redis_cache"}
        expire = 216000 if final_res["level"] < 11 else 21600
        cache_payload = json.dumps(cache_data)
        if valid_sec_uid: pipe.setex(f"czlevel:cache:{valid_sec_uid}", expire, cache_payload)
        if valid_display_id:
            pipe.setex(f"czlevel:cache:{valid_display_id}", expire, cache_payload)
            if final_res.get("source") == "api_cancelled":
                pipe.delete(f"czlevel:did:{str(valid_display_id).lower()}")
        await pipe.execute()
    except Exception as e:
        logger.error(f"❌ 写入 Redis 缓存失败: {e}")

# 🛡️ 已修复：终极网络查等级函数
async def execute_network_update(pool, redis, target_sec_uid: str, target_display_id: str, target_user_id: str = "", force: bool = False) -> tuple[bool, dict]:
    # 使用 curl_cffi 的 AsyncSession
    async with AsyncSession(impersonate="chrome124", trust_env=False) as session:
        settings = await get_dynamic_settings(redis)
        
        # ====================================================================
        # 🛡️ 核心修复点 A：纯数字 display_id 的安全转换与隔离
        # ====================================================================
        if not target_sec_uid and target_display_id:
            # 此时传入的可能是纯数字 display_id，优先通过低风险接口获取真实的 sec_uid
            converted_sec_uid = await fetch_sec_uid(session, target_display_id, redis, force=force)
            
            if converted_sec_uid == "USER_CANCELLED":
                # 若库中存在该 display_id 对应的 user_id，同步在 cz_fans 标记注销并等级归 0
                cancelled_record = await fetch_user_record_from_db(pool, None, target_display_id, target_user_id)
                eff_uid = str(target_user_id or (cancelled_record.get("user_id") if cancelled_record else "")).strip()
                if eff_uid:
                    try:
                        async with pool.acquire() as conn:
                            await conn.execute(MARK_CANCELLED_CZFANS_SQL, eff_uid)
                        logger.info(f"🏷️ [注销标记] 用户 {eff_uid} ({target_display_id}) 已在 cz_fans 表中标记为注销且等级归 0")
                    except Exception as e:
                        logger.error(f"❌ 标记 cz_fans 注销状态失败 [{eff_uid}]: {e}")
                final_res = {
                    "user_id": eff_uid,
                    "sec_uid": (cancelled_record.get("sec_uid") if cancelled_record else "") or "",
                    "display_id": target_display_id,
                    "nickname": (cancelled_record.get("user_name") if cancelled_record else "") or "注销账号",
                    "avatar": build_avatar_url(cancelled_record.get("avatar_url", "") if cancelled_record else ""),
                    "level": 0,
                    "source": "api_cancelled",
                    "passed": False,
                }
                await cache_czlevel_result(redis, final_res, {}, "", target_display_id)
                return True, final_res

            if converted_sec_uid in ("USER_NOT_FOUND", "INVALID_PARAM"):
                final_res = {
                    "user_id": "", "sec_uid": "", "display_id": target_display_id,
                    "nickname": "查无此人", "avatar": "", "level": 0,
                    "source": "api_invalid_param" if converted_sec_uid == "INVALID_PARAM" else "api_not_found",
                    "passed": False,
                }
                await cache_czlevel_result(redis, final_res, {}, "", target_display_id)
                return True, final_res
                
            if converted_sec_uid:
                target_sec_uid = converted_sec_uid
                # 🎯【关键修复】：既然是通过 display_id 成功转换出来的常规查询，
                # 必须将内部的 target_user_id 强行清空，断绝其作为 user_id 被误传的可能！
                target_user_id = "" 
                
                # 同步更新数据库内可能存在的改名绑定关系
                await update_display_id_in_db(pool, target_display_id, target_sec_uid)

        # 降级熔断拦截：非强制模式且最终只有 user_id 且全局开关关闭时熔断
        if not force and not target_sec_uid and target_user_id and not settings["enable_uid_network_fetch"]:
            logger.info(f"⏭️ 业务繁忙触发降级，跳过仅含 user_id [{target_user_id}] 的网络复查")
            return True, {
                "user_id": target_user_id, "sec_uid": "", "display_id": target_display_id or "",
                "nickname": "暂不更新", "avatar": "", "level": 0,
                "source": "uid_fetch_disabled", "passed": False,
            }
            
        if not target_sec_uid and not target_user_id:
            return False, {}

        # ====================================================================
        # 闸门回查：满级拦截、注销拦截与本地盾牌（强制更新模式跳过所有拦截）
        # ====================================================================
        user_record = await fetch_user_record_from_db(pool, target_sec_uid, target_display_id, target_user_id)
        if not force and user_record and user_record.get('raw_cz_level') is not None:
            # 1. 库内已标记注销的用户拦截 (user_fans_club_status in (3, -1))，等级归 0
            if user_record.get('user_fans_club_status') in (3, -1):
                final_res = {
                    "user_id": str(user_record.get('user_id') or target_user_id),
                    "sec_uid": target_sec_uid or user_record.get('sec_uid') or "",
                    "display_id": target_display_id or user_record.get('display_id') or "",
                    "nickname": user_record.get('user_name') or "未知用户",
                    "avatar": build_avatar_url(user_record.get('avatar_url', '')),
                    "level": 0,
                    "source": "database_cancelled_blocked",
                    "passed": False,
                }
                await cache_czlevel_result(redis, final_res, dict(user_record), target_sec_uid, target_display_id)
                return True, final_res

            # 2. 满级达标拦截
            if user_record['raw_cz_level'] >= 12:
                final_res = {
                    "user_id": str(user_record['user_id']), "sec_uid": target_sec_uid,
                    "display_id": target_display_id or user_record['display_id'],
                    "nickname": user_record['user_name'] or "未知用户",
                    "avatar": build_avatar_url(user_record['avatar_url']),
                    "level": user_record['raw_cz_level'],
                    "source": "database_display_id_updated" if target_display_id else "database",
                    "passed": True,
                }
                await cache_czlevel_result(redis, final_res, dict(user_record), target_sec_uid, target_display_id)
                return True, final_res

            # 3. 本地防刷盾拦截
            query_str = target_display_id or target_sec_uid or target_user_id
            shield_result = evaluate_business_shields(
                user_record, query_str, target_sec_uid, target_display_id,
                settings["enable_zero_level_shield"],
                settings["active_shield_days"],
                settings["inactive_api_shield_days"]
            )
            if shield_result and shield_result.get("source") in [
                "database_zero_blocked",
                "database_recent_blocked",
                "database_cancelled_blocked",
                "database_inactive_api_blocked",
            ]:
                await cache_czlevel_result(redis, shield_result, dict(user_record), target_sec_uid, target_display_id)
                return True, shield_result

        # ====================================================================
        # 发起实时直播间 Profile 请求
        # ====================================================================
        ttwid = await get_ttwid(force_refresh=False)
        latest_data = await fetch_live_profile(session, target_sec_uid, target_user_id, ttwid)
        
        # 仅在非注销且请求失败时尝试换 ttwid 重试
        if not latest_data:
            ttwid = await get_ttwid(force_refresh=True)
            latest_data = await fetch_live_profile(session, target_sec_uid, target_user_id, ttwid)

        if not latest_data:
            return False, {}

        # 🎯 账号注销分支处理 (标记为 3)
        if latest_data.get("is_cancelled") or latest_data.get("user_fans_club_status") in (3, -1):
            effective_user_id = str(target_user_id or (user_record.get('user_id') if user_record else "")).strip()
            if effective_user_id:
                try:
                    async with pool.acquire() as conn:
                        await conn.execute(MARK_CANCELLED_CZFANS_SQL, effective_user_id)
                    logger.info(f"🏷️ [注销标记] 用户 {effective_user_id} 已在 cz_fans 表中标记为注销 (user_fans_club_status=3)")
                except Exception as e:
                    logger.error(f"❌ 标记 cz_fans 注销状态失败 [{effective_user_id}]: {e}")
            else:
                logger.warning(f"⚠️ 检测到注销账号但未找到 user_id (sec_uid={target_sec_uid}, did={target_display_id})，无法在 cz_fans 标记")

            final_res = {
                "user_id": effective_user_id,
                "sec_uid": target_sec_uid or (user_record.get('sec_uid') if user_record else ""),
                "display_id": target_display_id or (user_record.get('display_id') if user_record else ""),
                "nickname": user_record.get('user_name', '注销账号') if user_record else "注销账号",
                "avatar": build_avatar_url(user_record.get('avatar_url', '') if user_record else ""),
                "level": 0,
                "source": "api_cancelled",
                "passed": False,
            }
            await cache_czlevel_result(redis, final_res, latest_data, target_sec_uid, target_display_id)
            return True, final_res

        final_level = latest_data.get('cz_club_level', 0)
        if latest_data.get('user_id'):
            await upsert_user_data(pool, latest_data, target_display_id)
        elif latest_data.get('display_id'):
            await update_display_id_in_db(pool, latest_data['display_id'], target_sec_uid)

        # 强制更新若查出等级 >= 1，自动从黑名单移出
        if force and final_level >= 1 and redis:
            if target_display_id:
                await remove_from_blacklists(redis, target_display_id)
            if latest_data.get('display_id') and latest_data.get('display_id') != target_display_id:
                await remove_from_blacklists(redis, latest_data['display_id'])

        final_res = {
            "user_id": str(latest_data.get('user_id') or target_user_id),
            "sec_uid": latest_data.get('sec_uid') or target_sec_uid,
            "display_id": latest_data.get('display_id') or target_display_id,
            "nickname": latest_data.get('user_name', '未知用户'),
            "avatar": build_avatar_url(latest_data.get('avatar_url', '')),
            "level": final_level,
            "source": "api_force_updated" if force else "api_updated",
            "passed": final_level >= 12,
        }

        await cache_czlevel_result(redis, final_res, latest_data, target_sec_uid, target_display_id)
        return True, final_res