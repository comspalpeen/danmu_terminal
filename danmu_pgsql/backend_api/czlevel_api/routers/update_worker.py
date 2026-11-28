import os
import sys

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.abspath(os.path.join(current_dir, "../../../"))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import asyncio
import time
import logging
import re

from backend_api.common.database import (
    init_redis, 
    get_redis, 
    init_pg, 
    get_db
)

from backend_api.main_api.routers.single_czlevel_services import (
    execute_network_update,
    fetch_user_record_from_db,
    get_dynamic_settings,         
    evaluate_business_shields,     
    parse_query_target,
    check_blacklist_reason,
    add_to_blacklist,
    BLACKLIST_ZERO_KEY,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("AsyncWorker")
PHONE_PATTERN = re.compile(r"^1[3-9]\d{9}$")
QUEUE_TARGETS_KEY = "czlevel:update_queue:targets"
QUEUE_UIDS_KEY = "czlevel:update_queue:uids"

async def run_update_worker():
    logger.info("启动队列消费者 Worker...")
    try:
        await init_redis() 
        redis = await get_redis()
        await init_pg()
        pool = get_db()
    except Exception as e:
        logger.critical(f"初始化数据库/Redis 失败: {e}")
        return

    fail_penalties = [30, 60, 3600] 
    fail_count = 0
    logger.info("已连接 Redis & PostgreSQL，开始轮询队列...")
    
    while True:
        try:
            # ====================================================================
            # 队列分流：优先消费 targets 来源队列，targets 为空时再消费 uids 来源队列
            # 使用 zrevrange 按分数（时间戳）从大到小取第 1 个，实现“后到的优先”
            # ====================================================================
            queue_source = "targets"
            active_queue_key = QUEUE_TARGETS_KEY
            tasks = await redis.zrevrange(QUEUE_TARGETS_KEY, 0, 0, withscores=True)
            if not tasks:
                queue_source = "uids"
                active_queue_key = QUEUE_UIDS_KEY
                tasks = await redis.zrevrange(QUEUE_UIDS_KEY, 0, 0, withscores=True)

            if not tasks:
                await asyncio.sleep(5)
                continue

            target_bytes, score = tasks[0]

            # 手动删除实现原子抢占，防止多个 Worker 拿到同一个任务
            removed = await redis.zrem(active_queue_key, target_bytes)
            if not removed:
                continue  # 被其他 Worker 抢走了，继续下一轮
            
            raw_target = target_bytes.decode() if isinstance(target_bytes, bytes) else target_bytes
            
            # ====================================================================
            # 1. 严格按前缀解析目标（前置解析，确保变量可用）
            # ====================================================================
            target_sec_uid, target_display_id, target_user_id = "", "", ""
            
            if ":" in raw_target:
                q_type, q_val = raw_target.split(":", 1)
                if q_type == "uid":
                    target_user_id = q_val
                elif q_type == "did":
                    target_display_id = q_val
                elif q_type == "sec":
                    target_sec_uid = q_val
                else:
                    logger.warning(f"⚠️ 遇到未知前缀的任务，已丢弃: {raw_target}")
                    continue
            else:
                logger.warning(f"⚠️ 遇到无类型前缀的非法任务，已丢弃: {raw_target}")
                continue

            # 提取真实的值用于后续日志打印和查库
            target = q_val

            # 🚫 过滤手机号：命中 ^1[3-9]\d{9}$ 直接丢弃，不发起任何查询
            if q_type == "did" and PHONE_PATTERN.match(q_val):
                logger.info(f"🚫 [过滤手机号] 丢弃 11 位手机号任务: {q_val}")
                await asyncio.sleep(0.01)
                continue

            # 🚫 过滤黑名单（仅针对 display_id）
            if target_display_id:
                bl_reason = await check_blacklist_reason(redis, target_display_id)
                if bl_reason:
                    logger.info(f"🚫 [黑名单拦截] 丢弃 [{queue_source}] 任务 {target_display_id} ({bl_reason})")
                    await asyncio.sleep(0.01)
                    continue

            # ====================================================================
            # 2. 检查过期与日志打印
            # ====================================================================
            enqueue_timestamp = int(score) % 10000000000
            if int(time.time()) - enqueue_timestamp > 259200:
                logger.info(f"任务过期，已丢弃: {target}")
                continue
                
            try:
                q_targets = await redis.zcard(QUEUE_TARGETS_KEY)
                q_uids = await redis.zcard(QUEUE_UIDS_KEY)
                logger.info(f"执行 [{queue_source}] 任务: {target} (类型: {q_type}) | 剩余 targets={q_targets}, uids={q_uids}")
            except Exception:
                logger.info(f"执行 [{queue_source}] 任务: {target} (类型: {q_type})")

            # ====================================================================
            # 3. 核心业务与控制闸门
            # ====================================================================
            skip_network = False
            settings = await get_dynamic_settings(redis)
            
            # 🛡️ 针对纯 user_id 且全局开关关闭的特殊降级拦截
            if not target_sec_uid and target_user_id and not settings.get("enable_uid_network_fetch", True):
                logger.info(f"⏭️ 业务繁忙降级 (Worker 拦截)，丢弃仅含 user_id [{target_user_id}] 的异步任务")
                await asyncio.sleep(0.1)
                continue

            # 检查1: 查数据库 + 业务防刷盾综合评估（轮询仅处理 0 级与 11 级）
            user_record = None
            try:
                user_record = await fetch_user_record_from_db(pool, target_sec_uid, target_display_id, target_user_id)
                if user_record:
                    raw_level = user_record.get('raw_cz_level')
                    if raw_level is not None and 1 <= raw_level <= 10:
                        logger.info(f"⏭️ [{target}] 库内等级为 {raw_level}（非 0/11 级），跳过轮询更新")
                        skip_network = True
                    else:
                        shield_result = evaluate_business_shields(
                            user_record, target, target_sec_uid, target_display_id,
                            settings["enable_zero_level_shield"],
                            settings["active_shield_days"],
                            settings["inactive_api_shield_days"]
                        )
                        if shield_result:
                            logger.info(f"⏭️ [{target}] 触发本地拦截 ({shield_result['source']})，跳过联网更新")
                            skip_network = True
            except Exception as e:
                logger.error(f"Worker 查库异常: {e}")

            # 检查2: 查 Redis 缓存
            if not skip_network and redis:
                try:
                    cached_val = None
                    if target_sec_uid:
                        cached_val = await redis.get(f"czlevel:cache:{target_sec_uid}")
                    if not cached_val and target_display_id:
                        cached_val = await redis.get(f"czlevel:cache:{target_display_id}")
                    if not cached_val and target_user_id:
                        cached_val = await redis.get(f"czlevel:cache:{target_user_id}")
                    if cached_val:
                        skip_network = True
                except Exception as e:
                    logger.error(f"Worker 查缓存异常: {e}")

            if skip_network:
                await asyncio.sleep(0.1)
                continue

            # ====================================================================
            # 4. 发起网络拉取
            # ====================================================================
            success, res_data = await execute_network_update(
                pool, redis, target_sec_uid, target_display_id, target_user_id
            )
            
            if success:
                # 仅限 update_worker 的 targets 来源：联网查到未入库 0 级用户 -> 写入 0 级黑名单（不记 sec_uid，表中已有 0 级不拉黑）
                already_in_czfans = bool(user_record and user_record.get('raw_cz_level') is not None)
                if (
                    queue_source == "targets"
                    and not already_in_czfans
                    and res_data
                    and res_data.get("source") == "api_updated"
                    and res_data.get("level", 0) == 0
                ):
                    bl_did = (target_display_id or res_data.get("display_id") or "").strip()
                    if bl_did:
                        await add_to_blacklist(redis, BLACKLIST_ZERO_KEY, bl_did)
                        logger.info(f"🚫 [0级黑名单] 已将 targets 来源未入库 0 级抖音号加入黑名单: {bl_did}")
                fail_count = 0 
                await asyncio.sleep(15)
            else:
                penalty_index = min(fail_count, len(fail_penalties) - 1)
                sleep_time = fail_penalties[penalty_index]
                logger.warning(f"更新失败 [{target}]，触发惩罚休眠 {sleep_time} 秒...")
                fail_count += 1
                await asyncio.sleep(sleep_time)
        
        except Exception as e:
            logger.error(f"Worker 轮询发生异常: {e}")
            await asyncio.sleep(60)

if __name__ == "__main__":
    asyncio.run(run_update_worker())