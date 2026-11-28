# db.py
import time
import asyncio
import orjson
from datetime import datetime
import logging
import asyncpg
from src.db.redis_client import get_redis
from src.utils.fetcher_utils import extract_filename
import hashlib
from config import PG_DSN
from config import TARGET_ANCHOR_ID
logger = logging.getLogger("DB")

def to_dt(ts):
    """将 Float 时间戳极速转为 PostgreSQL 支持的 datetime 对象"""
    if not ts: return datetime.now()
    try:
        return datetime.fromtimestamp(ts)
    except Exception:
        return datetime.now()

class AsyncPostgresHandler:
    def __init__(self, dsn=None):
        if not dsn:
            dsn = PG_DSN
        self.dsn = dsn
        self.pool = None
        
        self.REDIS_CHAT_KEY = "buffer:chats"
        self.REDIS_GIFT_KEY = "buffer:gifts"
        self.REDIS_CHAT_BACKUP_KEY = "buffer:chats:processing"
        self.REDIS_GIFT_BACKUP_KEY = "buffer:gifts:processing"
        
        self.BUFFER_TIMEOUT = 5 
        self.BATCH_TRIGGER_SIZE = 1500
        
        self.CHAT_LAST_WRITE_TIME = time.time()
        self.GIFT_LAST_WRITE_TIME = time.time()
        
        self._chat_push_count_soft = 0
        self._gift_push_count_soft = 0
        
        self._flush_chat_task = None
        self._flush_gift_task = None
        self._shutting_down = False

        self.FLUSH_MAX_RETRIES  = 5
        self.FLUSH_BASE_BACKOFF = 2   
        self.FLUSH_MAX_BACKOFF  = 60  
        self._gift_retry_count  = 0
        self._chat_retry_count  = 0

        self.SAFE_BATCH_POP_SCRIPT = """
        local source = KEYS[1]
        local dest = KEYS[2]
        local count = tonumber(ARGV[1])
        local items = redis.call('LPOP', source, count)
        if items and #items > 0 then
            redis.call('RPUSH', dest, unpack(items))
        end
        return items
        """
        self.UPSERT_USERS_SQL = """
            INSERT INTO users (user_id, sec_uid, display_id, user_name, gender, pay_grade, avatar_url)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (user_id) DO UPDATE SET
                sec_uid = CASE
                    WHEN EXCLUDED.sec_uid != '' AND EXCLUDED.sec_uid != '111111' THEN EXCLUDED.sec_uid
                    ELSE users.sec_uid
                END,
                display_id = CASE
                    WHEN EXCLUDED.display_id != '' AND EXCLUDED.display_id != '111111' THEN EXCLUDED.display_id
                    ELSE users.display_id
                END,
                user_name = CASE
                    WHEN $8 = TRUE THEN users.user_name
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
                    WHEN $8 = TRUE THEN users.avatar_url
                    WHEN EXCLUDED.avatar_url IS NULL OR EXCLUDED.avatar_url = '' THEN users.avatar_url
                    WHEN (EXCLUDED.avatar_url ILIKE '%mystery%' OR EXCLUDED.avatar_url ILIKE '%mosaic-legacy%')
                         AND users.avatar_url IS NOT NULL AND users.avatar_url != ''
                         AND users.avatar_url NOT ILIKE '%mystery%'
                         AND users.avatar_url NOT ILIKE '%mosaic-legacy%' THEN users.avatar_url
                    ELSE EXCLUDED.avatar_url
                END,
                updated_at = CURRENT_TIMESTAMP;
        """
        
        self.UPSERT_CZ_FANS_SQL = """
            INSERT INTO cz_fans (user_id, cz_club_level, last_active_time)
            VALUES ($1, $2, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                cz_club_level = GREATEST(cz_fans.cz_club_level, EXCLUDED.cz_club_level),
                last_active_time = CURRENT_TIMESTAMP;
        """
    async def init_pool(self):
        try:
            self.pool = await asyncpg.create_pool(
                dsn=self.dsn, min_size=2, max_size=20, ssl=False,
                command_timeout=60, timeout=10, max_inactive_connection_lifetime=300
            )
            logger.info("✅ [AsyncPg] PostgreSQL 连接池初始化完成")
            await self._recover_backup_queues()
        except Exception as e:
            logger.error(f"❌ PostgreSQL 初始化失败: {e}")
            raise e

    async def _recover_backup_queues(self):
        try:
            redis_client = get_redis()
            for backup_key, main_key in [
                (self.REDIS_GIFT_BACKUP_KEY, self.REDIS_GIFT_KEY),
                (self.REDIS_CHAT_BACKUP_KEY, self.REDIS_CHAT_KEY)
            ]:
                while True:
                    items = await redis_client.lpop(backup_key, count=1000)
                    if not items: break
                    await redis_client.lpush(main_key, *items[::-1])
                    logger.warning(f"🚑 [恢复] 从 {backup_key} 抢救回 {len(items)} 条数据！")
        except Exception as e:
            logger.error(f"❌ 恢复备份队列失败: {e}")

    def _get_user_fingerprint(self, uid, sec_uid, display_id, user_name, gender, pay_grade, avatar_url, is_mystery=False):
        raw = f"{uid}_{sec_uid}_{display_id}_{user_name}_{gender}_{pay_grade}_{avatar_url}_{is_mystery}"
        return hashlib.md5(raw.encode('utf-8')).hexdigest()
        
    async def process_light_stick(self, data: dict):
        data['_is_light_stick'] = True
        await self.insert_gift(data)

    async def insert_gift(self, data: dict): await self._insert_buffer('gift', data)
    async def insert_chat(self, data: dict): await self._insert_buffer('chat', data)
    
    async def _insert_buffer(self, data_type: str, data: dict):
        """统一处理 Chat 和 Gift 的缓冲、计数与触发机制"""
        if not data or self._shutting_down: return
        try:
            if not data.get('created_at'): data['created_at'] = time.time()
            redis_key = getattr(self, f"REDIS_{data_type.upper()}_KEY")
            await get_redis().rpush(redis_key, orjson.dumps(data))
            
            count_attr = f"_{data_type}_push_count_soft"
            time_attr = f"{data_type.upper()}_LAST_WRITE_TIME"
            task_attr = f"_flush_{data_type}_task"
            current_count = getattr(self, count_attr) + 1
            setattr(self, count_attr, current_count)
            last_time = getattr(self, time_attr)
            if (time.time() - last_time > self.BUFFER_TIMEOUT) or (current_count >= self.BATCH_TRIGGER_SIZE):
                task = getattr(self, task_attr)
                if task is None or task.done():
                    setattr(self, task_attr, asyncio.create_task(self._flush_buffer_pipeline(data_type)))
        except Exception as e: 
            logger.error(f"❌ [DB] 缓冲{data_type}失败: {e}")
            
    async def flush_gift_buffer(self):
        await self._flush_buffer_pipeline('gift')

    async def flush_chat_buffer(self):
        await self._flush_buffer_pipeline('chat')

    async def _flush_buffer_pipeline(self, data_type: str):
        """统一处理 Chat 和 Gift 的数据解析、节流阀拦截、以及回写数据库"""
        redis_client = get_redis()
        
        if data_type == 'gift':
            self.GIFT_LAST_WRITE_TIME = time.time()
            self._gift_push_count_soft = 0
            main_key, backup_key = self.REDIS_GIFT_KEY, self.REDIS_GIFT_BACKUP_KEY
        else:
            self.CHAT_LAST_WRITE_TIME = time.time()
            self._chat_push_count_soft = 0
            main_key, backup_key = self.REDIS_CHAT_KEY, self.REDIS_CHAT_BACKUP_KEY

        while True:
            try:
                raw_data_list = await redis_client.eval(self.SAFE_BATCH_POP_SCRIPT, 2, main_key, backup_key, self.BATCH_TRIGGER_SIZE)
                if not raw_data_list: break
            except Exception as e:
                logger.error(f"❌ [DB] Redis 批量弹队({data_type})异常: {e}")
                break
            
            users_batch, specific_batch, room_updates = {}, [], {}
            raw_cz_fans = {} # 暂存本批次所有专属直播间活跃粉丝
            
            # ================= 1. 数据解析层 =================
            for idx, raw in enumerate(raw_data_list):
                if idx % 50 == 0: await asyncio.sleep(0)
                try:
                    data = orjson.loads(raw)
                    uid = data.get('user_id')
                    room_id = data.get('room_id')
                    anchor_id = data.get('anchor_id', '') # 使用 anchor_id 代替 web_rid 进行逻辑判断
                    
                    if not uid or not room_id: continue
            
                    is_light_stick = data.get('_is_light_stick', False)
                    # 将原先 web_rid 的特判改为 anchor_id
                    if is_light_stick and str(anchor_id) != TARGET_ANCHOR_ID:
                        if room_id not in room_updates: room_updates[room_id] = {'diamond': 0, 'ticket': 0}
                        room_updates[room_id]['ticket'] += 1
                        room_updates[room_id]['diamond'] += data.get('diamond_count', 0)
                        continue 
            
                    clean_avatar = extract_filename(data.get('avatar_url', ''))
                    clean_pay_icon = extract_filename(data.get('pay_grade_icon', ''))
                    clean_fans_icon = extract_filename(data.get('fans_club_icon', ''))
                    
                    current_pay = data.get('pay_grade', 0)
                    current_cz_level = data.get('cz_club_level', 0)
                    
                    uid_str = str(uid)
                    user_name = data.get('user_name', '')
                    display_id = data.get('display_id', '')
                    is_mystery = data.get('is_mystery', False)
                    is_restored_mystery = data.get('_is_restored_mystery', False)
                    
                    is_dou_user = bool(len(user_name) == 10 and user_name[:3].lower() == 'dou' and user_name[3:].isdigit())
                    is_mask_state = bool(is_mystery or is_restored_mystery)
                    is_incomplete_mystery = is_mask_state and not display_id
                    # 仅对未还原(111111)或神秘人/还原记录落库 webcast_uid，其余存 NULL 节省空间
                    raw_wuid = data.get('webcast_uid') or ''
                    row_webcast_uid = raw_wuid if (raw_wuid and raw_wuid != '111111' and (uid_str == '111111' or is_mask_state)) else None
            
                    # ====== 核心拦截更新 ======
                    # 真名保护已在 UPSERT_USERS_SQL 内强制执行；还原出的神秘人仍避免盲目用假名覆盖
                    if uid_str != "111111" and not is_incomplete_mystery:
                        if not is_restored_mystery:
                            existing_user = users_batch.get(uid)
                            if existing_user:
                                current_pay = max(current_pay, existing_user[5]) 
                                clean_avatar = clean_avatar or existing_user[6]  
                
                            users_batch[uid] = (
                                uid, 
                                data.get('sec_uid', '') or (existing_user[1] if existing_user else ''),
                                display_id or (existing_user[2] if existing_user else ''),
                                user_name or (existing_user[3] if existing_user else ''), 
                                data.get('gender', 0), 
                                current_pay, 
                                clean_avatar,
                                is_mask_state 
                            )
            
                        # 2. 收集专属房间活跃者 (依赖 anchor_id)，仅粉丝团等级 >= 1 写入 cz_fans
                        if str(anchor_id) == TARGET_ANCHOR_ID and (current_cz_level or 0) >= 1:
                            existing_fan = raw_cz_fans.get(uid)
                            if existing_fan:
                                current_cz_level = max(current_cz_level, existing_fan[1]) 
                            raw_cz_fans[uid] = (uid, current_cz_level)
                    # ----------------------------------------------------

                    # 差异化解析 (此部分不受拦截影响，正常流转；user_name 保持 WS 原样)
                    if data_type == 'gift':
                        clean_gift_icon = extract_filename(data.get('gift_icon_url', ''))
                        diamond_count = data.get('diamond_count', 0)
                        combo_count = data.get('combo_count', 1)
                        group_count = data.get('group_count', 1)
                        total_diamond = data.get('total_diamond_count') or (diamond_count * combo_count * group_count)
                        
                        if not is_light_stick:
                            specific_batch.append((
                                room_id, uid, data.get('user_name', ''), 
                                data.get('to_user_id', ''), 
                                data.get('gift_id', ''), data.get('gift_name', ''), 
                                clean_gift_icon, diamond_count, combo_count, group_count, total_diamond,
                                data.get('pay_grade', 0), clean_pay_icon, data.get('fans_club_level', 0), clean_fans_icon, 
                                to_dt(data.get('send_time')), to_dt(data.get('created_at')), row_webcast_uid
                            ))

                        if room_id not in room_updates: room_updates[room_id] = {'diamond': 0, 'ticket': 0}
                        if is_light_stick:
                            room_updates[room_id]['ticket'] += 1
                            room_updates[room_id]['diamond'] += diamond_count
                        elif total_diamond > 0:
                            room_updates[room_id]['diamond'] += total_diamond
                            
                    elif data_type == 'chat':
                        specific_batch.append((
                            room_id, uid, data.get('user_name', ''), data.get('content', ''), 
                            data.get('pay_grade', 0), clean_pay_icon, data.get('fans_club_level', 0), clean_fans_icon, 
                            to_dt(data.get('event_time')), to_dt(data.get('created_at')), row_webcast_uid
                        ))
                        room_updates[room_id] = room_updates.get(room_id, 0) + 1
                        
                except Exception: pass

            db_success = False
            if not specific_batch and not users_batch: 
                db_success = True 
            else:
                # ================= 2. Redis 高速缓存拦截层 =================
                cz_fans_batch = {}
                cz_active_cache_updates = {}
                
                if raw_cz_fans:
                    redis_keys = [f"cz_active:{uid}" for uid in raw_cz_fans.keys()]
                    try: 
                        active_levels = await redis_client.mget(redis_keys)
                    except Exception: 
                        active_levels = [None] * len(redis_keys)
                    
                    for idx, (uid, fan_tuple) in enumerate(raw_cz_fans.items()):
                        current_level = fan_tuple[1] 
                        cached_val = active_levels[idx]
                        try:
                            cached_level = int(cached_val) if cached_val is not None else -1
                        except (ValueError, TypeError):
                            cached_level = -1
                        if cached_level == -1 or current_level > cached_level: 
                            cz_fans_batch[uid] = fan_tuple
                            cz_active_cache_updates[f"cz_active:{uid}"] = str(current_level).encode('utf-8')
                            
                users_to_update, hashes_to_cache = [], {}
                if users_batch:
                    redis_keys = [f"user:hash:{uid}" for uid in users_batch.keys()]
                    user_hashes = {uid: self._get_user_fingerprint(*tup) for uid, tup in users_batch.items()}
                    try: old_hashes = await redis_client.mget(redis_keys)
                    except Exception: old_hashes = [None] * len(redis_keys)
                        
                    for idx, (uid, user_tuple) in enumerate(users_batch.items()):
                        new_hash = user_hashes[uid]
                        if new_hash != old_hashes[idx]:
                            users_to_update.append(user_tuple)
                            hashes_to_cache[f"user:hash:{uid}"] = new_hash

                # ================= 3. 数据库原子事务写入层 =================
                try:
                    async with self.pool.acquire() as conn:
                        async with conn.transaction():
                            if users_to_update:
                                await conn.executemany(self.UPSERT_USERS_SQL, sorted(users_to_update, key=lambda x: x[0]))

                            if cz_fans_batch:
                                await conn.executemany(self.UPSERT_CZ_FANS_SQL, sorted(cz_fans_batch.values(), key=lambda x: x[0]))

                            if data_type == 'gift':
                                if specific_batch:
                                    await conn.executemany("""
                                        INSERT INTO live_gifts (room_id, user_id, user_name, to_user_id, gift_id, gift_name, gift_icon,
                                        diamond_count, combo_count, group_count, total_diamond_count, pay_grade, pay_grade_icon, 
                                        fans_club_level, fans_club_icon, send_time, created_at, webcast_uid) 
                                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18);
                                    """, specific_batch)
                                if room_updates:
                                    room_update_params = [(v['ticket'], v['diamond'], k) for k, v in sorted(room_updates.items(), key=lambda x: x[0])]
                                    await conn.executemany(
                                        "UPDATE rooms SET fans_ticket_count = fans_ticket_count + $1, total_diamond_count = total_diamond_count + $2, updated_at = CURRENT_TIMESTAMP WHERE room_id = $3", 
                                        room_update_params
                                    )
                            elif data_type == 'chat':
                                if specific_batch:
                                    await conn.executemany("""
                                        INSERT INTO live_chats (room_id, user_id, user_name, content, pay_grade, pay_grade_icon, 
                                        fans_club_level, fans_club_icon, event_time, created_at, webcast_uid) 
                                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11);
                                    """, specific_batch)
                                if room_updates:
                                    room_chat_params = [(v, k) for k, v in sorted(room_updates.items(), key=lambda x: x[0])]
                                    await conn.executemany(
                                        "UPDATE rooms SET total_chat_count = total_chat_count + $1, updated_at = CURRENT_TIMESTAMP WHERE room_id = $2", 
                                        room_chat_params
                                    )
                    
                    if hashes_to_cache or cz_active_cache_updates:
                        try:
                            pipe = redis_client.pipeline()
                            for k, v in hashes_to_cache.items(): pipe.set(k, v, ex=259200) 
                            for k, v in cz_active_cache_updates.items(): pipe.set(k, v, ex=7200) 
                            await pipe.execute()
                        except Exception: pass
                    
                    db_success = True
                except Exception as e:
                    logger.error(f"❌ [DB] 刷新 {data_type} 数据异常: {e}")

            # ================= 4. 收尾机制与指数退避 =================
            try:
                retry_attr = f'_{data_type}_retry_count'
                if db_success:
                    await redis_client.lpop(backup_key, count=len(raw_data_list))
                    setattr(self, retry_attr, 0)
                else:
                    _retry_count = getattr(self, retry_attr, 0) + 1
                    _backoff = min(self.FLUSH_BASE_BACKOFF * (2 ** (_retry_count - 1)), self.FLUSH_MAX_BACKOFF)
                    setattr(self, retry_attr, _retry_count)
                    
                    if _retry_count > self.FLUSH_MAX_RETRIES:
                        logger.error(f"🚨 [DB] {data_type} 批次连败 {_retry_count} 次，退回主队列等待")
                        await redis_client.lpop(backup_key, count=len(raw_data_list))
                        await redis_client.lpush(main_key, *raw_data_list[::-1])
                        setattr(self, retry_attr, 0)
                        break
                    else:
                        logger.warning(f"♻️ [DB] {data_type} 写入失败，{_backoff:.0f}s 后重试 ({_retry_count}/{self.FLUSH_MAX_RETRIES})")
                        await redis_client.lpop(backup_key, count=len(raw_data_list))
                        await redis_client.lpush(main_key, *raw_data_list[::-1])
                        
                        async def _delayed_retry():
                            await asyncio.sleep(_backoff)
                            if not self._shutting_down:
                                await self._flush_buffer_pipeline(data_type)
                                
                        if data_type == 'gift': self._flush_gift_task = asyncio.create_task(_delayed_retry())
                        else: self._flush_chat_task = asyncio.create_task(_delayed_retry())
                        break
            except Exception as e:
                logger.error(f"❌ [DB] 维护 {data_type} 备份队列异常: {e}")
                break
                
    async def save_room_info(self, data: dict):
        if not data or 'room_id' not in data: return
        room_id = data.get('room_id')
        title = data.get('title', '')
        if title and len(title) > 255: title = title[:250] + "..."
            
        user_id = data.get('user_id', '')
        sec_uid = data.get('sec_uid', '')
        if sec_uid and len(sec_uid) > 255: sec_uid = sec_uid[:255]
            
        nickname = data.get('nickname', '')
        if nickname and len(nickname) > 128: nickname = nickname[:128]
            
        avatar_url = extract_filename(data.get('avatar_url', ''))
        live_status = data.get('live_status', 1)
        start_follower_count = data.get('start_follower_count', 0)
        
        sql = """
            INSERT INTO rooms (room_id, title, user_id, sec_uid, nickname, avatar_url, live_status, room_status, start_follower_count)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $7, $8)
            ON CONFLICT (room_id) DO UPDATE SET
                title = EXCLUDED.title, nickname = EXCLUDED.nickname,
                avatar_url = EXCLUDED.avatar_url, live_status = EXCLUDED.live_status, room_status = EXCLUDED.room_status,
                updated_at = CURRENT_TIMESTAMP;
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(sql, room_id, title, user_id, sec_uid, nickname, avatar_url, live_status, start_follower_count)
        except Exception as e:
            logger.error(f"❌ [DB] 保存直播间信息失败: {e}")

    async def update_room_stats(self, room_id, stats: dict):
        if not room_id or not stats: return
        user_count = stats.get('user_count', -1)
        total_user = stats.get('total_user', 0)
        like_count = stats.get('like_count', 0)
        live_status = stats.get('live_status')
        
        sql = """
            UPDATE rooms SET
                user_count = CASE WHEN $2 >= 0 THEN $2 ELSE user_count END,
                total_user_count = GREATEST(total_user_count, $3),
                like_count = GREATEST(like_count, $4),
                max_viewers = CASE WHEN $2 >= 0 THEN GREATEST(max_viewers, $2) ELSE max_viewers END,
                live_status = CASE WHEN $5::int IS NOT NULL THEN $5 ELSE live_status END,
                room_status = CASE WHEN $5::int IS NOT NULL THEN $5 ELSE room_status END,
                updated_at = CURRENT_TIMESTAMP
            WHERE room_id = $1;
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(sql, room_id, user_count, total_user, like_count, live_status)
        except Exception: pass 

    async def set_room_ended(self, room_id: str):
        if not room_id: return
        sql = """
            UPDATE rooms 
            SET live_status = 4, room_status = 4, end_time = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
            WHERE room_id = $1;
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(sql, room_id)
            logger.info(f"🏁 [DB] 直播间 {room_id} 已标记为结束")
        except Exception as e: pass

    async def update_room_realtime(self, room_id: str, live_status: int, current_follower_count: int):
        if not room_id: return
        try:
            sql = """
                UPDATE rooms 
                SET updated_at = CURRENT_TIMESTAMP,
                    live_status = $2, 
                    room_status = $2,
                    current_follower_count = CASE WHEN $3 > 0 THEN $3 ELSE current_follower_count END,
                    follower_diff = CASE WHEN $3 > 0 AND start_follower_count > 0 THEN $3 - start_follower_count ELSE follower_diff END
                WHERE room_id = $1;
            """
            async with self.pool.acquire() as conn:
                await conn.execute(sql, room_id, live_status, current_follower_count)
        except Exception as e: pass

    async def save_author_card(self, data: dict):
        if not data or not data.get('sec_uid'): return
        try:
            sec_uid = data['sec_uid'][:255] if data['sec_uid'] else ''
            nickname = data.get('nickname', '')
            if nickname and len(nickname) > 128: nickname = nickname[:128]
            
            avatar = extract_filename(data.get('avatar', ''))
            live_status = data.get('live_status', 0)
            weight = data.get('weight', 0)
            user_count = data.get('user_count', 0)
            
            unique_id = str(data.get('unique_id', '') or '')[:64]
            current_room_id = str(data.get('current_room_id', '') or '')[:64]
            
            sql = """
                INSERT INTO authors (sec_uid, uid, unique_id, nickname, avatar, follower_count, live_status, weight, user_count, current_room_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (sec_uid) DO UPDATE SET
                    uid = EXCLUDED.uid, 
                    unique_id = COALESCE(NULLIF(EXCLUDED.unique_id, ''), authors.unique_id),
                    nickname = EXCLUDED.nickname, avatar = EXCLUDED.avatar, 
                    follower_count = EXCLUDED.follower_count, live_status = EXCLUDED.live_status, 
                    weight = EXCLUDED.weight, user_count = EXCLUDED.user_count,
                    current_room_id = EXCLUDED.current_room_id,
                    updated_at = CURRENT_TIMESTAMP;
            """
            async with self.pool.acquire() as conn:
                await conn.execute(
                    sql, 
                    sec_uid, 
                    data.get('uid'), 
                    unique_id, 
                    nickname, 
                    avatar, 
                    data.get('follower_count', 0), 
                    live_status, 
                    weight, 
                    user_count,
                    current_room_id
                )
        except Exception as e: pass

    async def save_pk_result(self, pk_data: dict):
        if not pk_data: return
        status = int(pk_data.get('status', 0) or 0)
        if status != 2:
            return
        try:
            teams_json = orjson.dumps(pk_data.get('teams', [])).decode('utf-8')
            sql = """
                INSERT INTO pk_history (
                    battle_id, room_id, channel_id, mode, duration, start_time,
                    teams, created_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8)
                ON CONFLICT (battle_id, room_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id, mode = EXCLUDED.mode,
                    duration = EXCLUDED.duration, start_time = EXCLUDED.start_time,
                    teams = EXCLUDED.teams, created_at = EXCLUDED.created_at; 
            """
            async with self.pool.acquire() as conn:
                await conn.execute(
                    sql,
                    pk_data['battle_id'],
                    pk_data['room_id'],
                    pk_data.get('channel_id'),
                    pk_data.get('mode'),
                    str(pk_data.get('duration', 0) or 0),
                    to_dt(pk_data.get('start_time')),
                    teams_json,  
                    to_dt(pk_data.get('created_at')) 
                )
        except Exception as e:
            logger.error(f"[PK] save_pk_result 写库失败 battle_id={pk_data.get('battle_id')}: {e}", exc_info=True)

    async def increment_room_stats(self, room_id: str, inc_data: dict):
        if not room_id or not inc_data: return
        ALLOWED_KEYS = {
            'user_count', 'total_user_count', 'like_count', 
            'max_viewers', 'fans_ticket_count', 'total_diamond_count',
            'total_chat_count', 'total_watch_time_sec'
        }
        set_clauses, values = [], []
        i = 1
        for key, val in inc_data.items():
            if key not in ALLOWED_KEYS: continue
            set_clauses.append(f"{key} = {key} + ${i}")
            values.append(val)
            i += 1
            
        if not set_clauses: return 
        values.append(room_id) 
        set_str = ", ".join(set_clauses)
        
        sql = f"UPDATE rooms SET {set_str}, updated_at = CURRENT_TIMESTAMP WHERE room_id = ${len(values)}"
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(sql, *values)
        except Exception as e: pass

    async def get_room_live_status(self, room_id: str):
        try:
            sql = "SELECT live_status FROM rooms WHERE room_id = $1;"
            async with self.pool.acquire() as conn:
                res = await conn.fetchval(sql, room_id)
                return res if res is not None else 0
        except Exception: return 0

    async def get_all_cookies(self):
        try:
            sql = "SELECT cookie FROM settings_cookies WHERE status != 'expired';"
            async with self.pool.acquire() as conn:
                records = await conn.fetch(sql)
                return [r['cookie'] for r in records if r['cookie']]
        except Exception: return []

    async def add_cookie(self, cookie_str: str, note: str = ""):
        if not cookie_str: return
        cookie_hash = hashlib.md5(cookie_str.encode('utf-8')).hexdigest()
        try:
            sql = """
                INSERT INTO settings_cookies (cookie_hash, cookie, note, status)
                VALUES ($1, $2, $3, 'valid')
                ON CONFLICT (cookie_hash) DO UPDATE SET
                    cookie = EXCLUDED.cookie, status = 'valid', updated_at = CURRENT_TIMESTAMP;
            """
            async with self.pool.acquire() as conn:
                await conn.execute(sql, cookie_hash, cookie_str, note)
        except Exception: pass

    async def delete_cookie(self, cookie_str: str):
        if not cookie_str: return
        cookie_hash = hashlib.md5(cookie_str.encode('utf-8')).hexdigest()
        try:
            async with self.pool.acquire() as conn:
                check_sql = "SELECT note FROM settings_cookies WHERE cookie_hash = $1;"
                record = await conn.fetchrow(check_sql, cookie_hash)
                
                if record and record['note']:
                    update_sql = "UPDATE settings_cookies SET cookie = '', status = 'expired', updated_at = CURRENT_TIMESTAMP WHERE cookie_hash = $1;"
                    await conn.execute(update_sql, cookie_hash)
                else:
                    delete_sql = "DELETE FROM settings_cookies WHERE cookie_hash = $1;"
                    await conn.execute(delete_sql, cookie_hash)
        except Exception as e: pass
            
    async def clear_zombie_rooms(self, timeout_seconds=180):
        try:
            sql = """
                UPDATE rooms
                SET live_status = 4, room_status = 4, end_time = updated_at, end_reason = 'zombie_cleanup'
                WHERE live_status = 1 AND updated_at < CURRENT_TIMESTAMP - ($1 || ' seconds')::interval
                RETURNING room_id;
            """
            async with self.pool.acquire() as conn:
                records = await conn.fetch(sql, str(timeout_seconds))
                zombie_ids = [r['room_id'] for r in records]
            if zombie_ids: logger.warning(f"🧟‍♂️ [DB] 已清理僵尸房间: {zombie_ids}")
            return zombie_ids
        except Exception: return []

    async def upsert_vip_user(self, user_info: dict, anchor_id: str = ""):
        if not user_info or not user_info.get('user_id') or self._shutting_down: return
        uid = user_info['user_id']
        
        uid_str = str(uid)
        user_name = user_info.get('user_name', '')
        display_id = user_info.get('display_id', '')
        is_mystery = user_info.get('is_mystery', False)
    
        is_dou_user = bool(user_name.lower().startswith('dou') and user_name[3:].isdigit())
        is_incomplete_mystery = is_mystery and not display_id
    
        if uid_str == "111111" or is_dou_user or is_incomplete_mystery:
            return
            
        current_cz_level = user_info.get('cz_club_level', 0)
        
        try:
            redis_client = get_redis()
            cache_key = f"cz_active:{uid}"
            try:
                cached_val = await redis_client.get(cache_key)
                cached_level = int(cached_val) if cached_val is not None else -1
            except (ValueError, TypeError):
                cached_level = -1
                
            # 仅粉丝团等级 >= 1 才写入 cz_fans，不再写入 0 级路人
            is_cz_room = str(anchor_id) == TARGET_ANCHOR_ID or (current_cz_level or 0) > 0
            needs_cz_update = is_cz_room and (current_cz_level or 0) >= 1 and (cached_level == -1 or current_cz_level > cached_level)
            
            clean_avatar = extract_filename(user_info.get('avatar_url', ''))
            current_hash = self._get_user_fingerprint(
                uid, user_info.get('sec_uid', ''), user_info.get('display_id', ''),
                user_info.get('user_name', ''), user_info.get('gender', 0), 
                user_info.get('pay_grade', 0), clean_avatar, is_mystery
            )
            hash_key = f"user:hash:{uid}"
            try:
                old_hash = await redis_client.get(hash_key)
                if isinstance(old_hash, bytes): old_hash = old_hash.decode('utf-8')
            except Exception:
                old_hash = None
                
            needs_global_update = (current_hash != old_hash)
            if not needs_cz_update and not needs_global_update:
                return
                
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    if needs_global_update:
                        await conn.execute(self.UPSERT_USERS_SQL, uid, user_info.get('sec_uid', ''), user_info.get('display_id', ''),
                            user_info.get('user_name', ''), user_info.get('gender', 0), user_info.get('pay_grade', 0), clean_avatar, is_mystery)
                        try: await redis_client.setex(hash_key, 259200, current_hash)
                        except: pass

                    if needs_cz_update:
                        await conn.execute(self.UPSERT_CZ_FANS_SQL, uid, current_cz_level)
                        try: await redis_client.setex(cache_key, 7200, str(current_cz_level))
                        except: pass

        except Exception as e:
            logger.error(f"❌ [DB] 独立更新 VIP 用户失败: {e}")

    async def backfill_mystery_by_wuid(self, room_id: str, webcast_uid: str, real_uid: str):
        """按 (room_id, webcast_uid) 回溯更新本场未还原的礼物和弹幕 user_id (利用 BitmapAnd 索引毫秒级完成)"""
        if not self.pool or not room_id or not webcast_uid or not real_uid or real_uid == "111111":
            return 0, 0
        g_cnt, c_cnt = 0, 0
        try:
            async with self.pool.acquire() as conn:
                res_g = await conn.execute(
                    "UPDATE live_gifts SET user_id = $1 WHERE room_id = $2 AND user_id = '111111' AND webcast_uid = $3",
                    str(real_uid), str(room_id), str(webcast_uid),
                )
                res_c = await conn.execute(
                    "UPDATE live_chats SET user_id = $1 WHERE room_id = $2 AND user_id = '111111' AND webcast_uid = $3",
                    str(real_uid), str(room_id), str(webcast_uid),
                )
                g_cnt = int(res_g.split()[-1]) if res_g and res_g.startswith("UPDATE") else 0
                c_cnt = int(res_c.split()[-1]) if res_c and res_c.startswith("UPDATE") else 0
        except Exception as e:
            logger.error(f"❌ [DB] 回溯更新神秘人失败 room={room_id} wuid={webcast_uid}: {e}")
        return g_cnt, c_cnt

    async def load_all_dou_aliases(self):
        if not self.pool:
            return []
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT d.dou_name, d.user_id,
                           COALESCE(NULLIF(d.sec_uid, ''), u.sec_uid, '') AS sec_uid,
                           COALESCE(NULLIF(d.display_id, ''), u.display_id::text, '') AS display_id,
                           GREATEST(COALESCE(d.pay_grade, 0), COALESCE(u.pay_grade, 0)) AS pay_grade,
                           COALESCE(d.cz_club_level, 0) AS cz_club_level
                    FROM dou_alias_map d
                    LEFT JOIN users u ON d.user_id = u.user_id
                    """
                )
                return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [DB] 加载 dou_alias_map 失败: {e}")
            return []

    async def upsert_dou_alias(
        self, dou_name: str, user_id: str, sec_uid: str = "", display_id: str = "",
        pay_grade: int = 0, cz_club_level: int = 0, source: str = "passive"
    ) -> str:
        """按 user_id 主键覆写最新 dou_name，返回旧 dou_name (若有变化则供调用方清理旧 Redis 键)"""
        if not self.pool or not dou_name or not user_id or user_id == "111111":
            return ""
        new_dname = dou_name.lower()
        sql = """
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
        old_dname = ""
        try:
            async with self.pool.acquire() as conn:
                old_dname = await conn.fetchval(
                    "SELECT dou_name FROM dou_alias_map WHERE user_id = $1", str(user_id)
                ) or ""
                await conn.execute(
                    sql, new_dname, str(user_id), sec_uid or "", display_id or "",
                    int(pay_grade or 0), int(cz_club_level or 0), source
                )
        except Exception as e:
            logger.debug(f"[DB] upsert_dou_alias 失败: {e}")
        return old_dname if (old_dname and old_dname != new_dname) else ""

    async def upsert_vip_watchlist(
        self, user_id: str, sec_uid: str = "", display_id: str = "", user_name: str = "",
        pay_grade: int = 0, priority: int = 60, source: str = "auto", inc_mystery_hit: bool = False
    ):
        if not self.pool or not user_id or user_id == "111111":
            return
        hit_inc = 1 if inc_mystery_hit else 0
        sql = """
            INSERT INTO vip_mystery_watchlist (
                user_id, sec_uid, display_id, user_name, pay_grade,
                priority, source, mystery_hits, is_active, last_mystery_at, last_seen_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE vip_mystery_watchlist.sec_uid END,
                display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE vip_mystery_watchlist.display_id END,
                user_name = CASE
                    WHEN EXCLUDED.user_name != '' AND EXCLUDED.user_name NOT LIKE '神秘人%' AND EXCLUDED.user_name !~* '^dou[0-9]{7}$'
                    THEN EXCLUDED.user_name
                    ELSE vip_mystery_watchlist.user_name
                END,
                pay_grade = GREATEST(vip_mystery_watchlist.pay_grade, EXCLUDED.pay_grade),
                priority = LEAST(100, GREATEST(vip_mystery_watchlist.priority, EXCLUDED.priority) + CASE WHEN $8 > 0 THEN 10 ELSE 0 END),
                mystery_hits = vip_mystery_watchlist.mystery_hits + $8,
                is_active = TRUE,
                last_mystery_at = CASE WHEN $8 > 0 THEN CURRENT_TIMESTAMP ELSE vip_mystery_watchlist.last_mystery_at END,
                last_seen_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP;
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    sql, str(user_id), sec_uid or "", display_id or "", user_name or "",
                    int(pay_grade or 0), int(priority or 60), source, hit_inc
                )
        except Exception as e:
            logger.debug(f"[DB] upsert_vip_watchlist 失败: {e}")

    async def batch_upsert_vip_watchlist(self, items: list):
        if not self.pool or not items:
            return
        sql = """
            INSERT INTO vip_mystery_watchlist (user_id, sec_uid, display_id, user_name, pay_grade, priority, source, last_seen_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                sec_uid = CASE WHEN EXCLUDED.sec_uid != '' THEN EXCLUDED.sec_uid ELSE vip_mystery_watchlist.sec_uid END,
                display_id = CASE WHEN EXCLUDED.display_id != '' THEN EXCLUDED.display_id ELSE vip_mystery_watchlist.display_id END,
                user_name = CASE
                    WHEN EXCLUDED.user_name != '' AND EXCLUDED.user_name NOT LIKE '神秘人%' AND EXCLUDED.user_name !~* '^dou[0-9]{7}$'
                    THEN EXCLUDED.user_name
                    ELSE vip_mystery_watchlist.user_name
                END,
                pay_grade = GREATEST(vip_mystery_watchlist.pay_grade, EXCLUDED.pay_grade),
                priority = GREATEST(vip_mystery_watchlist.priority, EXCLUDED.priority),
                last_seen_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP;
        """
        args = [
            (
                str(i["user_id"]), i.get("sec_uid", ""), i.get("display_id", ""),
                i.get("user_name", ""), int(i.get("pay_grade") or 0),
                int(i.get("priority") or 60), i.get("source", "seats")
            )
            for i in items if i.get("user_id") and str(i["user_id"]) != "111111"
        ]
        if not args:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.executemany(sql, args)
        except Exception as e:
            logger.debug(f"[DB] batch_upsert_vip_watchlist 失败: {e}")

    async def batch_upsert_users_safe(self, items: list):
        if not self.pool or not items:
            return
        args = [
            (
                str(i["user_id"]), i.get("sec_uid", ""), i.get("display_id", ""),
                i.get("user_name", ""), int(i.get("gender") or 0),
                int(i.get("pay_grade") or 0), i.get("avatar_url", ""), False
            )
            for i in items if i.get("user_id") and str(i["user_id"]) != "111111"
        ]
        if not args:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.executemany(self.UPSERT_USERS_SQL, args)
        except Exception as e:
            logger.debug(f"[DB] batch_upsert_users_safe 失败: {e}")

    async def get_vip_prewarm_candidates(self, limit: int = 150):
        if not self.pool:
            return []
        sql = """
            SELECT w.user_id,
                   COALESCE(NULLIF(w.sec_uid, ''), u.sec_uid, '') AS sec_uid,
                   COALESCE(NULLIF(w.display_id, ''), u.display_id::text, '') AS display_id,
                   COALESCE(NULLIF(w.user_name, ''), u.user_name, '') AS user_name,
                   GREATEST(COALESCE(w.pay_grade, 0), COALESCE(u.pay_grade, 0)) AS pay_grade
            FROM vip_mystery_watchlist w
            LEFT JOIN users u ON w.user_id = u.user_id
            WHERE w.is_active = TRUE
              AND COALESCE(NULLIF(w.sec_uid, ''), u.sec_uid, '') != ''
            ORDER BY w.is_pinned DESC, w.priority DESC, w.mystery_hits DESC,
                     w.last_mystery_at DESC NULLS LAST
            LIMIT $1;
        """
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(sql, int(limit))
                return [dict(r) for r in rows]
        except Exception as e:
            logger.error(f"❌ [DB] 查询 VIP 预热池失败: {e}")
            return []

    async def find_snipe_candidates(self, pay_grade: int, fans_club_level: int, limit: int = 25):
        """L4 特征剪枝（收窄版）：仅针对佩戴陈泽 16~20 级灯牌的大额神秘人，直接查精小表 high_level_fans"""
        if not self.pool or fans_club_level < 16:
            return []
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT h.user_id, COALESCE(NULLIF(h.sec_uid, ''), u.sec_uid, '') AS sec_uid,
                           COALESCE(NULLIF(h.display_id, ''), u.display_id::text, '') AS display_id,
                           COALESCE(u.user_name, h.nickname, '') AS user_name,
                           GREATEST(COALESCE(h.pay_grade, 0), COALESCE(u.pay_grade, 0)) AS pay_grade
                    FROM high_level_fans h
                    LEFT JOIN users u ON h.user_id = u.user_id
                    WHERE h.club_level BETWEEN $1 AND $2
                      AND ($3 = 0 OR GREATEST(COALESCE(h.pay_grade, 0), COALESCE(u.pay_grade, 0)) = 0
                           OR GREATEST(COALESCE(h.pay_grade, 0), COALESCE(u.pay_grade, 0)) BETWEEN $4 AND $5)
                      AND COALESCE(NULLIF(h.sec_uid, ''), u.sec_uid, '') != ''
                    ORDER BY
                      CASE WHEN GREATEST(COALESCE(h.pay_grade, 0), COALESCE(u.pay_grade, 0)) = $3 THEN 0 ELSE 1 END,
                      h.intimacy DESC
                    LIMIT $6;
                    """,
                    max(16, fans_club_level - 1), fans_club_level + 1,
                    pay_grade, max(0, pay_grade - 2), pay_grade + 2, limit
                )
                return [dict(r) for r in rows]
        except Exception as e:
            logger.warning(f"[DB] L4 16+级粉丝团剪枝查询异常: {e}")
            return []

    async def upsert_pending_mystery_tracker(
        self, room_id: str, webcast_uid: str, anchor_id: str,
        user_name: str, pay_grade: int, fans_club_level: int, total_diamonds: int
    ):
        """将 VIP 间达到高价值门槛(>=3000钻)的未还原神秘人登记至下播 7 天守株待兔追踪表"""
        if not self.pool or not room_id or not webcast_uid or webcast_uid == "111111":
            return
        sql = """
            INSERT INTO mystery_pending_tracker (
                room_id, webcast_uid, anchor_id, user_name,
                pay_grade, fans_club_level, total_diamonds,
                status, created_at, expire_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '7 days')
            ON CONFLICT (room_id, webcast_uid) DO UPDATE SET
                user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE mystery_pending_tracker.user_name END,
                pay_grade = GREATEST(mystery_pending_tracker.pay_grade, EXCLUDED.pay_grade),
                fans_club_level = GREATEST(mystery_pending_tracker.fans_club_level, EXCLUDED.fans_club_level),
                total_diamonds = GREATEST(mystery_pending_tracker.total_diamonds, EXCLUDED.total_diamonds);
        """
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    sql, str(room_id), str(webcast_uid), str(anchor_id or TARGET_ANCHOR_ID),
                    user_name or "", int(pay_grade or 0), int(fans_club_level or 0), int(total_diamonds or 0)
                )
        except Exception as e:
            logger.debug(f"[DB] upsert_pending_mystery_tracker 失败: {e}")

    async def mark_pending_tracker_resolved(self, room_id: str, webcast_uid: str, real_uid: str):
        """场内一旦解出，立即同步关闭下播追踪表中的对应待查项"""
        if not self.pool or not room_id or not webcast_uid:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE mystery_pending_tracker
                    SET status = 'resolved', resolved_user_id = $1, resolved_at = CURRENT_TIMESTAMP,
                        last_result = 'live_resolved'
                    WHERE room_id = $2 AND webcast_uid = $3 AND status = 'pending';
                    """,
                    str(real_uid), str(room_id), str(webcast_uid)
                )
        except Exception:
            pass

    async def close(self):
        self._shutting_down = True  
        logger.info("💾 正在等待写库任务收尾...")
        if self._flush_chat_task and not self._flush_chat_task.done(): await self._flush_chat_task
        if self._flush_gift_task and not self._flush_gift_task.done(): await self._flush_gift_task

        logger.info("🧹 开始彻底排空 Redis 遗留队列数据...")
        await self.flush_chat_buffer()
        await self.flush_gift_buffer()
        
        if self.pool: await self.pool.close()
        logger.info("👋 PostgreSQL 连接池已安全关闭")