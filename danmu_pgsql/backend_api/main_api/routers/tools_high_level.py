import asyncio
import aiohttp
import orjson as json
import uuid
import urllib.parse
import logging
from datetime import datetime, date
from html import escape
from typing import List

from fastapi import APIRouter, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse

from backend_api.common.database import get_db
from src.db.redis_client import get_redis
from backend_api.common.models import HighLevelFanItem, ExportNewRequest, ScanStatusResponse
logger = logging.getLogger("RadarScan")
logger.setLevel(logging.INFO)

router = APIRouter(tags=["tools_high_level"])

DOU_CACHE_TTL = 86400 * 5

def _is_dou_nickname(name: str) -> bool:
    """零正则 O(1) 判断 dou + 7位数字 (经实测 club_user_list 中 dou 用户无独立布尔标记)"""
    return bool(name) and len(name) == 10 and name[:3].lower() == "dou" and name[3:].isdigit()

async def _sync_dou_users_to_db_and_redis(pool, redis, dou_map: dict, source: str = "club_scan") -> int:
    """批量写入 dou_alias_map 并同步刷新 Redis 热缓存 (带 users.pay_grade 补全)"""
    if not dou_map:
        return 0
    # 按 user_id 去重，确保同一用户只保留本次最新 dou_name
    by_uid = {str(d["user_id"]): d for d in dou_map.values() if d.get("user_id")}
    upsert_dou_sql = """
        INSERT INTO dou_alias_map (dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level, source)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (user_id) DO UPDATE SET
            dou_name = EXCLUDED.dou_name,
            sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE dou_alias_map.sec_uid END,
            display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE dou_alias_map.display_id END,
            pay_grade = GREATEST(dou_alias_map.pay_grade, EXCLUDED.pay_grade),
            cz_club_level = GREATEST(dou_alias_map.cz_club_level, EXCLUDED.cz_club_level),
            source = EXCLUDED.source,
            updated_at = CURRENT_TIMESTAMP
    """
    dou_args = [
        (
            d["dou_name"], str(d["user_id"]), d["sec_uid"], d["display_id"],
            int(d.get("pay_grade") or 0), int(d.get("club_level") or 0), source
        )
        for d in by_uid.values()
    ]
    uids = list(by_uid.keys())
    new_names = {d["dou_name"] for d in by_uid.values()}
    async with pool.acquire() as conn:
        old_rows = await conn.fetch("SELECT dou_name FROM dou_alias_map WHERE user_id = ANY($1::text[])", uids)
        affected_names = list(new_names | {r["dou_name"] for r in old_rows})
        async with conn.transaction():
            await conn.executemany(upsert_dou_sql, dou_args)
            await conn.execute(
                """
                UPDATE dou_alias_map d
                SET pay_grade = GREATEST(d.pay_grade, COALESCE(u.pay_grade, 0))
                FROM users u
                WHERE d.user_id = u.user_id AND d.user_id = ANY($1::text[]) AND u.pay_grade > d.pay_grade
                """,
                uids
            )
        rows = await conn.fetch(
            """
            SELECT dou_name, user_id, sec_uid, display_id, pay_grade, cz_club_level
            FROM dou_alias_map
            WHERE dou_name = ANY($1::text[])
            """,
            affected_names
        )

    grouped = {}
    for r in rows:
        grouped.setdefault(r["dou_name"], []).append({
            "id": str(r["user_id"]),
            "sec_uid": r["sec_uid"] or "",
            "display_id": r["display_id"] or "",
            "pay_grade": int(r["pay_grade"] or 0),
            "cz_club_level": int(r["cz_club_level"] or 0),
        })
    if redis and affected_names:
        pipe = redis.pipeline()
        for dname in affected_names:
            cands = grouped.get(dname)
            if cands:
                pipe.setex(f"mystery:dou:{dname}", DOU_CACHE_TTL, json.dumps(cands))
            else:
                pipe.delete(f"mystery:dou:{dname}")
        await pipe.execute()
    return len(dou_args)

def render_fans_html(fans: List[dict], title: str) -> str:
    level_counts = {20: 0, 19: 0, 18: 0, 17: 0, 16: 0}
    for f in fans:
        lvl = f.get("club_level", 0)
        if lvl in level_counts:
            level_counts[lvl] += 1

    current_time = int(datetime.now().timestamp())
    cards_html = ""
    
    for idx, user in enumerate(fans, 1):
        intimacy = user.get("intimacy", 0)
        participate_time = user.get("participate_time", 0)
        avatar_url = user.get("avatar_url", "") or "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
        
        intimacy_wan = f"{intimacy / 10000:.1f}万" if intimacy >= 10000 else str(intimacy)
        days = (current_time - participate_time) // 86400 if participate_time > 0 else 0
        duration_str = f"{days}天" if days > 0 else "未知"
        profile_url = f"snssdk1128://user/profile?sec_uid={user.get('sec_uid')}"

        cards_html += f"""
        <div class="user-card">
            <div class="user-idx">NO.{idx}</div>
            <img src="{avatar_url}" alt="avatar" class="avatar" onerror="this.src='data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';this.style.background='#eee';">
            <div class="info">
                <div class="row-1">
                    <span class="nickname" title="{escape(user.get('nickname',''))}">{escape(user.get('nickname',''))}</span>
                    <span class="badge-level">Lv.{user.get('club_level')}</span>
                </div>
                <div class="row-2">
                    <span class="display-id">ID: {escape(user.get('display_id',''))}</span>
                    <a href="{profile_url}" target="_blank" class="link-btn">访问主页</a>
                </div>
                <div class="row-3">
                    <span class="tag">亲密度: {intimacy_wan}</span>
                    <span class="tag">入团: {duration_str}</span>
                </div>
            </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>{title}</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background-color: #f2f2f6; margin: 0; padding: 16px 12px; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; }}
        .header-card {{ background: linear-gradient(135deg, #ff2a40, #ff6a80); color: white; border-radius: 12px; padding: 16px; margin-bottom: 20px; box-shadow: 0 4px 12px rgba(255,42,64,0.3); }}
        .header-card h2 {{ margin: 0 0 15px 0; font-size: 1.1rem; text-align: center; font-weight: 600; letter-spacing: 1px; }}
        .stats-grid {{ display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; text-align: center; }}
        .stat-item {{ background: rgba(255,255,255,0.2); padding: 8px 0; border-radius: 8px; }}
        .stat-level {{ font-size: 0.75rem; opacity: 0.9; }}
        .stat-count {{ font-size: 1.1rem; font-weight: bold; margin-top: 4px; }}
        .user-card {{ background: white; border-radius: 12px; padding: 16px; margin-bottom: 12px; box-shadow: 0 2px 6px rgba(0,0,0,0.04); display: flex; align-items: center; position: relative; overflow: hidden; }}
        .user-idx {{ position: absolute; top: 0; left: 0; background: #ffe4e6; color: #e11d48; font-size: 0.65rem; font-weight: bold; padding: 3px 8px; border-radius: 0 0 8px 0; }}
        .avatar {{ width: 54px; height: 54px; border-radius: 50%; object-fit: cover; margin-right: 14px; border: 1px solid #f0f0f0; background-color: #f9f9f9; }}
        .info {{ flex: 1; min-width: 0; margin-top: 6px; }}
        .row-1 {{ display: flex; align-items: center; gap: 8px; margin-bottom: 6px; }}
        .nickname {{ font-weight: 600; font-size: 1rem; color: #111; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 60%; }}
        .badge-level {{ background: linear-gradient(90deg, #f59e0b, #fbbf24); color: white; font-size: 0.7rem; padding: 2px 6px; border-radius: 4px; white-space: nowrap; font-weight: bold; }}
        .row-2 {{ font-size: 0.8rem; color: #666; margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }}
        .display-id {{ color: #888; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 65%; }}
        .link-btn {{ background: #f1f5f9; color: #0f172a; text-decoration: none; padding: 4px 10px; border-radius: 12px; font-size: 0.75rem; font-weight: 500; flex-shrink: 0; }}
        .row-3 {{ display: flex; gap: 8px; font-size: 0.75rem; flex-wrap: wrap; }}
        .tag {{ background: #f8fafc; color: #475569; padding: 3px 8px; border-radius: 6px; border: 1px solid #e2e8f0; }}
    </style>
</head>
<body>
<div class="container">
    <div class="header-card">
        <h2>{title}</h2>
        <div class="stats-grid">
            <div class="stat-item"><div class="stat-level">20级</div><div class="stat-count">{level_counts[20]}</div></div>
            <div class="stat-item"><div class="stat-level">19级</div><div class="stat-count">{level_counts[19]}</div></div>
            <div class="stat-item"><div class="stat-level">18级</div><div class="stat-count">{level_counts[18]}</div></div>
            <div class="stat-item"><div class="stat-level">17级</div><div class="stat-count">{level_counts[17]}</div></div>
            <div class="stat-item"><div class="stat-level">16级</div><div class="stat-count">{level_counts[16]}</div></div>
        </div>
    </div>
    <div class="user-list">
        {cards_html}
    </div>
</div>
</body>
</html>
"""
async def fetch_douyin_fans_task(task_id: str):
    redis = get_redis()
    pool = get_db()
    
    async def update_progress(msg: str):
        logger.info(f"[{task_id}] {msg}")
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({
            "status": "processing",
            "message": msg
        }).decode('utf-8'))

    try:
        await update_progress("🚀 雷达扫描任务启动，正在读取有效 Cookie...")

        async with pool.acquire() as conn:
            cookie_record = await conn.fetchrow(
                "SELECT cookie FROM settings_cookies WHERE status = 'valid' ORDER BY updated_at DESC LIMIT 1"
            )
        if not cookie_record or not cookie_record["cookie"]:
            logger.error(f"[{task_id}] ❌ 扫描中止: 数据库中无有效 Cookie")
            await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "failed", "message": "无有效 Cookie，请先在系统录入"}).decode('utf-8'))
            return
        cookie_str = cookie_record["cookie"]
        
        url = "https://webcast.amemv.com/webcast/fansclub/club_user_list/"
        headers = {

            "Cookie": cookie_str,

        }
        base_params = {
            "aid": "6383", "app_name": "douyin_web", "live_id": "1", "device_platform": "web",
           # "room_id": "7620063965104491302", 
          #  "anchor_id":"63871524957",
            "sec_anchor_id": "MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78",
            "count": "150"
        }

        collected_users = {}
        collected_dou_users = {}
        stop_offset = [float('inf')]
        
        async def fetch_single_offset(session, offset):
            for attempt in range(1, 6):
                if offset > stop_offset[0]: return
                params = base_params.copy()
                params["offset"] = offset
                await update_progress(f"正在探测深网数据，当前扫描游标: {offset}...")
                try:
                    async with session.get(url, headers=headers, params=params, timeout=10) as response:
                        response.raise_for_status()
                        json_data = await response.json()
                        
                    user_list = json_data.get("data", {}).get("club_user_list", [])
                    if not user_list:
                        await asyncio.sleep(1 * attempt)
                        continue
                    
                    needs_retry = False
                    for item in user_list:
                        check_ui = item.get("user_info", {})
                        if "***" in check_ui.get("nickname", "") and "111111" in check_ui.get("display_id", ""):
                            needs_retry = True
                            break
                            
                    if needs_retry:
                        await update_progress(f"⚠️ 游标 {offset} 触发掩码风控拦截，正在进行第 {attempt} 次伪装重试...")
                        await asyncio.sleep(2 * attempt)
                        continue

                    page_has_high_level = False 

                    for item in user_list:
                        fansclub_info = item.get("user_fansclub_info", {})
                        user_info = item.get("user_info", {})
                        
                        # 1. 提取外层缓存等级
                        outer_level = fansclub_info.get("level", 0)
                        
                        # 2. 提取内层真实等级
                        inner_level = user_info.get("fans_club", {}).get("data", {}).get("level", 0)
                        
                        # 3. 取最大值作为最终判断标准，解决接口数据不一致问题
                        true_level = max(outer_level, inner_level)
                        
                        user_id = user_info.get("id_str", "")
                        if not user_id or user_id == "111111":
                            continue

                        nickname = user_info.get("nickname", "未知")
                        pay_grade = user_info.get("pay_grade", {}).get("level", 0)
                        if pay_grade == 0:
                            badges = user_info.get("badge_image_list_v2") or user_info.get("badge_image_list") or []
                            for badge in badges:
                                if badge.get("image_type") == 1:
                                    pay_grade = badge.get("content", {}).get("level", 0)
                                    break

                        # 顺手收集所有路过的 douXXXXXXX 用户到全局匿名映射池 (不限 16 级)
                        if _is_dou_nickname(nickname):
                            dkey = f"{nickname.lower()}:{user_id}"
                            collected_dou_users[dkey] = {
                                "dou_name": nickname.lower(),
                                "user_id": user_id,
                                "sec_uid": user_info.get("sec_uid", ""),
                                "display_id": user_info.get("display_id", ""),
                                "pay_grade": pay_grade,
                                "club_level": true_level,
                            }

                        if 16 <= true_level <= 20:
                            page_has_high_level = True
                            avatar_url = ""
                            url_list = user_info.get("avatar_thumb", {}).get("url_list", [])
                            if url_list: avatar_url = url_list[0]
                            collected_users[user_id] = {
                                "user_id": user_id, "sec_uid": user_info.get("sec_uid", ""),
                                "display_id": user_info.get("display_id", ""), "nickname": nickname,
                                "avatar_url": avatar_url, "club_level": true_level,
                                "intimacy": fansclub_info.get("intimacy", 0), "participate_time": fansclub_info.get("participate_time", 0),
                                "pay_grade": pay_grade
                            }

                    # 4. 整页遍历结束后，进行水位线判定并成功退出重试循环
                    if not page_has_high_level:
                        if offset < stop_offset[0]:
                            stop_offset[0] = offset
                            await update_progress(f"🛑 游标 {offset} 连续未发现 16 级用户，触碰低价值水位线，准备停止深层探测...")
                    return
                except Exception as e:
                    logger.debug(f"[{task_id}] 网络异常 offset={offset}: {e}")
                    await asyncio.sleep(2 * attempt)
                    continue

        concurrency = 8
        current_offset = 0
        connector = aiohttp.TCPConnector(limit=concurrency)
        async with aiohttp.ClientSession(connector=connector) as session:
            while current_offset <= stop_offset[0]:
                tasks = []
                for i in range(concurrency):
                    if current_offset > stop_offset[0]: break
                    tasks.append(asyncio.create_task(fetch_single_offset(session, current_offset)))
                    current_offset += 150
                if tasks:
                    await asyncio.gather(*tasks)

        await update_progress(f"✅ 网络扫描结束，共捕获 {len(collected_users)} 个活跃高等级用户。正在执行数据脱水入库...")

        if not collected_users:
            await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "completed", "message": "无符合条件用户"}).decode('utf-8'))
            return

        upsert_sql = """
            INSERT INTO high_level_fans (
                user_id, sec_uid, display_id, nickname, avatar_url, 
                club_level, intimacy, participate_time, pay_grade
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (user_id) DO UPDATE SET
                nickname = EXCLUDED.nickname,
                club_level = EXCLUDED.club_level,
                intimacy = EXCLUDED.intimacy,
                participate_time = CASE WHEN EXCLUDED.participate_time > 0 THEN EXCLUDED.participate_time ELSE high_level_fans.participate_time END,
                avatar_url = COALESCE(EXCLUDED.avatar_url, high_level_fans.avatar_url),
                display_id = COALESCE(EXCLUDED.display_id, high_level_fans.display_id),
                pay_grade = GREATEST(high_level_fans.pay_grade, COALESCE(EXCLUDED.pay_grade, 0)),
                updated_at = CURRENT_TIMESTAMP
        """
        
        user_list_final = list(collected_users.values())
        args = [
            (f["user_id"], f["sec_uid"], f["display_id"], f["nickname"], f["avatar_url"], 
             f["club_level"], f["intimacy"], f["participate_time"], f["pay_grade"])
            for f in user_list_final
        ]

        # 2. 准备 cz_fans 简表更新的 SQL 和参数
        upsert_cz_fans_sql = """
            INSERT INTO cz_fans (user_id, cz_club_level)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET
                cz_club_level = GREATEST(cz_fans.cz_club_level, EXCLUDED.cz_club_level)
        """
        cz_fans_args = [(f["user_id"], f["club_level"]) for f in user_list_final]

        # 3. 开启事务，同时写入两张表
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.executemany(upsert_sql, args)
                await conn.executemany(upsert_cz_fans_sql, cz_fans_args)
                
            logger.info(f"[{task_id}] 💾 数据库同步完成: 已更新 {len(args)} 位高等级详情并同步至 cz_fans 表。")

        if collected_dou_users:
            dou_synced = await _sync_dou_users_to_db_and_redis(pool, redis, collected_dou_users, source="club_scan")
            logger.info(f"[{task_id}] 🕵️ 顺手同步 {dou_synced} 条 douXXXXXXX 别名映射到全局缓存。")
            
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({
            "status": "completed", 
            "message": "扫描与数据同步完成"
        }).decode('utf-8'))

    except Exception as e:
        logger.error(f"[{task_id}] 💥 扫描任务崩溃: {str(e)}")
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "failed", "message": str(e)}).decode('utf-8'))
@router.post("/api/tools/high-level/scan/start")
async def start_scan_task(background_tasks: BackgroundTasks):
    task_id = str(uuid.uuid4())
    redis = get_redis()
    
    await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "processing"}).decode('utf-8'))
    background_tasks.add_task(fetch_douyin_fans_task, task_id)
    return {"task_id": task_id, "message": "扫描任务已启动"}

@router.get("/api/tools/high-level/scan/status", response_model=ScanStatusResponse)
async def get_scan_status(task_id: str):
    redis = get_redis()
    data_str = await redis.get(f"scan_task:{task_id}")
    if not data_str:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return json.loads(data_str)


@router.get("/api/tools/high-level/daily-new")
async def get_daily_new_fans(query_date: str = None):
    """查询指定日期的新增高等级粉丝，默认返回今日"""
    if not query_date:
        parsed_date = date.today()
        query_date = parsed_date.isoformat()
    else:
        # 将前端传来的字符串 '2026-04-22' 转换为 Python 的 date 对象
        parsed_date = date.fromisoformat(query_date)
        
    pool = get_db()
    
    sql = """
        SELECT * FROM high_level_fans 
        WHERE DATE(recorded_at) = $1::DATE 
        ORDER BY club_level DESC, intimacy DESC
    """
    
    async with pool.acquire() as conn:
        # ⚠️ 注意这里：必须传入 parsed_date (date对象) 而不是 query_date (字符串)
        records = await conn.fetch(sql, parsed_date)
        
    new_fans = [dict(r) for r in records]
    for fan in new_fans:
        fan["recorded_at"] = fan["recorded_at"].isoformat() if fan.get("recorded_at") else ""
        fan["updated_at"] = fan["updated_at"].isoformat() if fan.get("updated_at") else ""

    return {"date": query_date, "count": len(new_fans), "data": new_fans}
@router.post("/api/tools/high-level/export-new")
async def export_and_save_new_fans(payload: ExportNewRequest):
    if not payload.user_ids:
        raise HTTPException(status_code=400, detail="没有选择任何用户")

    pool = get_db()
    
    # 核心：使用 Postgres 的 ANY($1::text[]) 语法，一次性查出所有被勾选的粉丝数据
    sql = """
        SELECT * FROM high_level_fans 
        WHERE user_id = ANY($1::text[])
        ORDER BY club_level DESC, intimacy DESC
    """
    
    async with pool.acquire() as conn:
        records = await conn.fetch(sql, payload.user_ids)
        
    if not records:
        raise HTTPException(status_code=404, detail="数据库中未找到对应的用户数据")
        
    fans_list = [dict(r) for r in records]
    current_date = datetime.now().strftime("%m月%d日")
    filename = f"{current_date}新增16级{len(fans_list)}位.html"
    html_content = render_fans_html(fans_list, title=f"陈泽新增高等级粉丝 ({current_date})")

    filename_encoded = urllib.parse.quote(filename)
    return HTMLResponse(
        content=html_content,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename_encoded}"}
    )
@router.get("/api/tools/high-level/export-all")
async def export_all_fans():
    pool = get_db()
    async with pool.acquire() as conn:
        # 优化排序：先按等级 (club_level) 降序，再按成长值 (intimacy) 降序
        records = await conn.fetch("SELECT * FROM high_level_fans ORDER BY club_level DESC, intimacy DESC")
    
    fans_list = [dict(r) for r in records]
    
    filename = f"高等级粉丝全量备份_总计{len(fans_list)}位.html"
    html_content = render_fans_html(fans_list, title="陈泽高等级粉丝团全量档案")

    filename_encoded = urllib.parse.quote(filename)
    return HTMLResponse(
        content=html_content,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename_encoded}"}
    )

async def fetch_deep_dou_alias_task(task_id: str, max_offset: int = 9200):
    """深度扫描粉丝团列表 (动态缩减 count 逼近 8000~9000 临界)，全量提取 douXXXXXXX -> 真实身份映射"""
    redis = get_redis()
    pool = get_db()

    async def update_progress(msg: str):
        logger.info(f"[DeepDou:{task_id}] {msg}")
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({
            "status": "processing",
            "message": msg
        }).decode("utf-8"))

    try:
        async with pool.acquire() as conn:
            cookie_record = await conn.fetchrow(
                "SELECT cookie FROM settings_cookies WHERE status = 'valid' ORDER BY updated_at DESC LIMIT 1"
            )
        if not cookie_record or not cookie_record["cookie"]:
            await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "failed", "message": "无有效 Cookie"}).decode("utf-8"))
            return

        url = "https://webcast.amemv.com/webcast/fansclub/club_user_list/"
        headers = {"Cookie": cookie_record["cookie"]}
        base_params = {
            "aid": "6383", "app_name": "douyin_web", "live_id": "1", "device_platform": "web",
            "sec_anchor_id": "MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78",
        }

        collected_dou = {}
        offset = 0
        count_steps = [150, 100, 50, 20, 10]
        step_idx = 0
        scanned_users = 0
        min_level_seen = 20

        connector = aiohttp.TCPConnector(limit=6)
        async with aiohttp.ClientSession(connector=connector) as session:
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
                        # 掩码风控检测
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
                    # 到达当前 count 的分页临界点，缩小 count 继续探测极限
                    step_idx += 1
                    if step_idx < len(count_steps):
                        await update_progress(f"📉 offset={offset} 触及 count={cur_count} 临界，降档至 count={count_steps[step_idx]} 继续推进...")
                    continue

                for item in got_list:
                    ui = item.get("user_info") or {}
                    fi = item.get("user_fansclub_info") or {}
                    uid = ui.get("id_str", "")
                    if not uid or uid == "111111":
                        continue
                    scanned_users += 1
                    lvl = max(int(fi.get("level") or 0), int(((ui.get("fans_club") or {}).get("data") or {}).get("level") or 0))
                    if lvl > 0 and lvl < min_level_seen:
                        min_level_seen = lvl
                    nn = ui.get("nickname") or ""
                    if _is_dou_nickname(nn):
                        pg = int((ui.get("pay_grade") or {}).get("level") or 0)
                        if pg == 0:
                            for b in (ui.get("badge_image_list_v2") or ui.get("badge_image_list") or []):
                                if b.get("image_type") == 1:
                                    pg = int((b.get("content") or {}).get("level") or 0)
                                    break
                        collected_dou[f"{nn.lower()}:{uid}"] = {
                            "dou_name": nn.lower(),
                            "user_id": uid,
                            "sec_uid": ui.get("sec_uid", ""),
                            "display_id": ui.get("display_id", ""),
                            "pay_grade": pg,
                            "club_level": lvl,
                        }

                offset += len(got_list)
                if scanned_users % 1500 < cur_count:
                    await update_progress(
                        f"🔎 已深扫 {offset} 名 (最低 Lv.{min_level_seen} | 当前 count={cur_count})，捕获 dou 用户 {len(collected_dou)} 人"
                    )

        synced = await _sync_dou_users_to_db_and_redis(pool, redis, collected_dou, source="club_deep_scan")
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({
            "status": "completed",
            "message": f"深度扫描完成: 覆盖 {offset} 名 (最低 Lv.{min_level_seen})，同步 {synced} 位 douXXXXXXX 用户到全局映射"
        }).decode("utf-8"))
    except Exception as e:
        logger.error(f"[DeepDou:{task_id}] 深度扫描失败: {e}")
        await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "failed", "message": str(e)}).decode("utf-8"))


@router.post("/api/tools/high-level/scan-dou/start")
async def start_deep_dou_scan_task(background_tasks: BackgroundTasks):
    """启动自适应 count 深度扫描 (约 8000~9000 名)，全量同步 douXXXXXXX 匿名映射到全局缓存"""
    task_id = str(uuid.uuid4())
    redis = get_redis()
    await redis.setex(f"scan_task:{task_id}", 3600, json.dumps({"status": "processing"}).decode("utf-8"))
    background_tasks.add_task(fetch_deep_dou_alias_task, task_id)
    return {"task_id": task_id, "message": "深度 dou 别名扫描任务已启动"}
