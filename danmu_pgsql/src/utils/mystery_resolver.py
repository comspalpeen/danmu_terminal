import asyncio
import logging
import os
import random
import re
import time
from typing import Dict, List, Optional, Set, Tuple

import aiohttp
import orjson
from curl_cffi.requests import AsyncSession

from config import TARGET_ANCHOR_ID, MYSTERY_VIP_ANCHOR_IDS, ENABLE_VIP_PROFILE_PREWARM
from src.db.redis_client import get_redis
from src.utils.fetcher_utils import extract_filename, get_global_ttwid

logger = logging.getLogger("MysteryResolver")

CZ_SEC_ANCHOR_ID = "MS4wLjABAAAA58AFQVygQ3MfiCpOXp-RTUqdyHY-oVSJQHsyWhg4S78"
ROOM_WUID_TTL = 10800          # L1/L2 场次 webcast_uid 缓存 TTL: 3 小时
DOU_CACHE_TTL = 86400 * 5      # 全局 douXXXXXXX 别名 Redis 缓存 TTL: 5 天
SEATS_POLL_INTERVAL = 180      # paygrade_seats 轮询间隔: ~3 分钟
PREWARM_MIN_DELAY = 10.0       # 精兵池预热/狙击超保守间隔下限(秒，避免与查等级业务冲突)
PREWARM_MAX_DELAY = 15.0       # 精兵池预热/狙击超保守间隔上限(秒)
PREWARM_MAX_CANDIDATES = 150   # 精兵池开播预热上限(仅常开神秘人惯犯+手动置顶)
SNIPE_MAX_CANDIDATES = 25      # L4 16+级粉丝团剪枝狙击上限
VIP_HIGH_VALUE_DIAMONDS = 3000 # VIP 间高价值未还原神秘人门槛(钻)
SEATS_HEADERS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_BADGE_LEVEL_RE = re.compile(r"_(\d+)\.(?:png|webp|jpg|jpeg)", re.IGNORECASE)


def is_dou_nickname(name: str) -> bool:
    """零正则 O(1) 判断是否为 dou + 7 位数字匿名昵称"""
    return bool(name) and len(name) == 10 and name[:3].lower() == "dou" and name[3:].isdigit()


def is_mystery_nickname(name: str) -> bool:
    return bool(name) and name.startswith("神秘人")


def is_placeholder_avatar(avatar: str) -> bool:
    if not avatar:
        return True
    lower = avatar.lower()
    return ("mystery" in lower) or ("mosaic-legacy" in lower)


def parse_paygrade_from_badge(badge_obj) -> int:
    if not isinstance(badge_obj, dict):
        return 0
    uri = badge_obj.get("uri") or ""
    if not uri:
        urls = badge_obj.get("url_list") or []
        uri = urls[0] if urls else ""
    if not uri:
        return 0
    m = _BADGE_LEVEL_RE.search(uri)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return 0
    return 0


class MysteryManResolver:
    """
    VIP(陈泽) 四层神秘人还原 + 全局 douXXXXXXX 别名映射：
      L1: VIP 场内实名消息被动登记 webcast_uid (TTL 3h) + 脱衣事后回溯
      L2: VIP 开播保守正向预热 (sec_target_uid + current_room_id -> webcast_uid)
          + paygrade_seats (seats_type=1/2) 定时榜单采集与脱衣回溯
      L3: 全局 douXXXXXXX 别名缓存查表 (由 club_user_list / czlevel / 被动发现持续补充)
      L4: VIP 高价值未命中神秘人特征指纹剪枝按需狙击 (pay_grade + fans_club_level)
    热路径完全 0 HTTP、0 阻塞。
    """

    def __init__(self, db_handler):
        self.db = db_handler
        self.running = False
        self.target_anchor_id = str(TARGET_ANCHOR_ID)
        self.mystery_vip_ids: Set[str] = {str(x) for x in MYSTERY_VIP_ANCHOR_IDS}

        # 全局 dou_name(小写) -> List[dict] 本地热缓存
        self._dou_local_cache: Dict[str, List[dict]] = {}
        self._dou_sync_task: Optional[asyncio.Task] = None

        # VIP 场次级状态 (按 room_id 隔离，下播清理)
        self._room_wuid_cache: Dict[str, Dict[str, dict]] = {}       # room_id -> {wuid: resolved_info}
        self._room_known_uids: Dict[str, Set[str]] = {}              # room_id -> {real_uid}
        self._pending_wuids: Dict[str, Set[str]] = {}                # room_id -> {unresolved_wuid}
        self._wuid_cum_diamonds: Dict[str, Dict[str, int]] = {}      # room_id -> {wuid: cum_diamonds}
        self._sniped_wuids: Dict[str, Set[str]] = {}                 # room_id -> {already_sniped_wuid}
        self._tracker_reported_d: Dict[str, Dict[str, int]] = {}     # room_id -> {wuid: last_reported_diamonds}
        self._miss_log_throttle: Dict[str, float] = {}               # throttle_key -> last_log_ts

        # VIP 场次后台任务句柄
        self._room_workers: Dict[str, dict] = {}                     # room_id -> {tasks, queue, cookie, sec_anchor_id}
        self._bg_tasks: Set[asyncio.Task] = set()

    def is_mystery_vip(self, anchor_id: str) -> bool:
        return str(anchor_id or "") in self.mystery_vip_ids

    def is_main_cz(self, anchor_id: str) -> bool:
        return str(anchor_id or "") == self.target_anchor_id

    def _spawn_bg(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def start(self):
        self.running = True
        self._dou_sync_task = asyncio.create_task(self._dou_cache_sync_loop())
        logger.info(f"🕵️ [MysteryResolver] 新版还原引擎已启动 (热路径 0 阻塞 | VIP白名单={sorted(self.mystery_vip_ids)} | dou 全局协助)")

    async def stop(self):
        self.running = False
        if self._dou_sync_task and not self._dou_sync_task.done():
            self._dou_sync_task.cancel()
            try:
                await self._dou_sync_task
            except asyncio.CancelledError:
                pass

        for rid in list(self._room_workers.keys()):
            await self.on_vip_room_stop(rid)

        if self._bg_tasks:
            for t in list(self._bg_tasks):
                t.cancel()
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            self._bg_tasks.clear()

        logger.info("👋 [MysteryResolver] 还原引擎已安全停止")

    # =========================================================================
    # 全局 douXXXXXXX 别名缓存同步 (L3)
    # =========================================================================
    async def _dou_cache_sync_loop(self):
        while self.running:
            try:
                await self.sync_dou_cache_from_db()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[MysteryResolver] 同步 dou_alias_map 异常: {e}")
            try:
                await asyncio.sleep(1800)
            except asyncio.CancelledError:
                break

    async def sync_dou_cache_from_db(self):
        if not self.db or not getattr(self.db, "pool", None):
            return
        rows = await self.db.load_all_dou_aliases()
        grouped: Dict[str, List[dict]] = {}
        for r in rows:
            dname = (r.get("dou_name") or "").lower()
            if not dname:
                continue
            grouped.setdefault(dname, []).append({
                "id": str(r["user_id"]),
                "sec_uid": r.get("sec_uid") or "",
                "display_id": r.get("display_id") or "",
                "pay_grade": int(r.get("pay_grade") or 0),
                "cz_club_level": int(r.get("cz_club_level") or 0),
            })

        self._dou_local_cache = grouped
        try:
            redis_client = get_redis()
            if redis_client:
                stale_keys = []
                async for k in redis_client.scan_iter(match="mystery:dou:*", count=500):
                    k_str = k.decode("utf-8") if isinstance(k, bytes) else str(k)
                    if k_str[len("mystery:dou:"):] not in grouped:
                        stale_keys.append(k_str)
                pipe = redis_client.pipeline()
                if stale_keys:
                    pipe.delete(*stale_keys)
                for dname, cands in grouped.items():
                    pipe.setex(f"mystery:dou:{dname}", DOU_CACHE_TTL, orjson.dumps(cands))
                await pipe.execute()
        except Exception as e:
            logger.warning(f"[MysteryResolver] 回写 Redis dou 缓存失败: {e}")
        logger.info(f"📚 [MysteryResolver] 已加载全局 dou 别名映射: {len(grouped)} 个昵称 / {len(rows)} 条记录")

    def _match_dou_candidates(
        self,
        candidates: List[dict],
        live_pay_grade: int,
        live_cz_level: int,
        is_vip_room: bool,
    ) -> Optional[dict]:
        if not candidates:
            return None

        # 单候选：宽松防误杀校验
        if len(candidates) == 1:
            c = candidates[0]
            c_pg = int(c.get("pay_grade") or 0)
            c_cl = int(c.get("cz_club_level") or 0)
            if live_pay_grade > 0 and c_pg > 0:
                if not (c_pg - 1 <= live_pay_grade <= c_pg + 4):
                    return None
            if is_vip_room and live_cz_level > 0 and c_cl > 0:
                if not (c_cl - 1 <= live_cz_level <= c_cl + 2):
                    return None
            # 若双方都缺乏任何等级校验（极端罕见），在非 VIP 间单候选仍可命中（dou 7位空间 10^7）
            return c

        # 多候选撞车消歧：非 VIP 间严格忽略 cz_club_level，仅用 pay_grade；VIP 间结合两者
        matched = []
        for c in candidates:
            c_pg = int(c.get("pay_grade") or 0)
            c_cl = int(c.get("cz_club_level") or 0)
            pg_ok = (live_pay_grade > 0 and c_pg > 0 and (c_pg - 1 <= live_pay_grade <= c_pg + 3))
            pg_compatible = pg_ok or (c_pg == 0)
            cl_ok = (is_vip_room and live_cz_level > 0 and c_cl > 0 and (c_cl - 1 <= live_cz_level <= c_cl + 2))
            if is_vip_room and live_cz_level > 0:
                if cl_ok and pg_compatible:
                    matched.append(c)
            elif pg_ok:
                matched.append(c)
        if len(matched) == 1:
            return matched[0]
        return None

    async def _lookup_dou_alias(
        self,
        dou_name: str,
        live_pay_grade: int,
        live_cz_level: int,
        is_vip_room: bool,
    ) -> Optional[dict]:
        key = dou_name.lower()
        cands = self._dou_local_cache.get(key)
        if cands is None:
            try:
                redis_client = get_redis()
                if redis_client:
                    raw = await redis_client.get(f"mystery:dou:{key}")
                    if raw:
                        cands = orjson.loads(raw)
                        if isinstance(cands, list):
                            self._dou_local_cache[key] = cands
            except Exception:
                cands = None
        if not cands:
            return None
        return self._match_dou_candidates(cands, live_pay_grade, live_cz_level, is_vip_room)

    async def _upsert_dou_alias_async(
        self,
        dou_name: str,
        user_id: str,
        sec_uid: str = "",
        display_id: str = "",
        pay_grade: int = 0,
        cz_club_level: int = 0,
        source: str = "passive",
    ):
        dname = dou_name.lower()
        if not is_dou_nickname(dname) or not user_id or user_id == "111111":
            return
        try:
            old_dname = ""
            if self.db:
                old_dname = await self.db.upsert_dou_alias(
                    dname, user_id, sec_uid, display_id, pay_grade, cz_club_level, source
                )
            redis_client = get_redis()
            # 如果该 user_id 换了新 dou 名，主动从旧名缓存中剔除，防止僵尸旧名误杀
            if old_dname and old_dname != dname:
                old_cands = [c for c in self._dou_local_cache.get(old_dname, []) if str(c.get("id")) != str(user_id)]
                if old_cands:
                    self._dou_local_cache[old_dname] = old_cands
                    if redis_client:
                        await redis_client.setex(f"mystery:dou:{old_dname}", DOU_CACHE_TTL, orjson.dumps(old_cands))
                else:
                    self._dou_local_cache.pop(old_dname, None)
                    if redis_client:
                        await redis_client.delete(f"mystery:dou:{old_dname}")

            # 更新本地缓存 & Redis
            cands = list(self._dou_local_cache.get(dname, []))
            updated = False
            for c in cands:
                if str(c.get("id")) == str(user_id):
                    if sec_uid:
                        c["sec_uid"] = sec_uid
                    if display_id:
                        c["display_id"] = display_id
                    c["pay_grade"] = max(int(c.get("pay_grade") or 0), int(pay_grade or 0))
                    c["cz_club_level"] = max(int(c.get("cz_club_level") or 0), int(cz_club_level or 0))
                    updated = True
                    break
            if not updated:
                cands.append({
                    "id": str(user_id),
                    "sec_uid": sec_uid or "",
                    "display_id": display_id or "",
                    "pay_grade": int(pay_grade or 0),
                    "cz_club_level": int(cz_club_level or 0),
                })
            self._dou_local_cache[dname] = cands
            redis_client = get_redis()
            if redis_client:
                await redis_client.setex(f"mystery:dou:{dname}", DOU_CACHE_TTL, orjson.dumps(cands))
        except Exception as e:
            logger.debug(f"[MysteryResolver] 写入 dou 别名失败 {dname}: {e}")

    # =========================================================================
    # 实时热路径：0 HTTP、0 阻塞查表还原
    # =========================================================================
    async def resolve_from_cache(self, data: dict) -> bool:
        """
        尝试从缓存还原被脱敏的用户身份 (原样保留 data['user_name'])。
        返回 True 表示命中还原；返回 False 表示未命中，同时在 VIP 间登记 pending 供后续回溯。
        """
        msg_type = data.get("_msg_type", "gift")
        user_name = data.get("user_name", "") or ""
        room_id = str(data.get("room_id", "") or "")
        anchor_id = str(data.get("anchor_id", "") or "")
        webcast_uid = data.get("webcast_uid") or ""
        if webcast_uid == "111111":
            webcast_uid = ""
        pay_grade = int(data.get("pay_grade") or 0)
        fans_club_level = int(data.get("fans_club_level") or 0)
        fans_club_anchor_id = str(data.get("fans_club_anchor_id") or "")
        cz_club_level = int(data.get("cz_club_level") or 0)
        is_vip_room = self.is_mystery_vip(anchor_id)
        is_main_cz = self.is_main_cz(anchor_id)
        # cz_club_level 严格仅在陈泽主号直播间有效，小号或其他扩展 VIP 主播不混用陈泽主号粉丝团等级
        effective_cz_level = 0
        if is_main_cz:
            if cz_club_level > 0:
                effective_cz_level = cz_club_level
            elif fans_club_level > 0 and fans_club_anchor_id in ("", "0", self.target_anchor_id):
                effective_cz_level = fans_club_level
        is_dou = is_dou_nickname(user_name)

        # 1. 优先查本场 webcast_uid 缓存 (VIP 间为主，先内存后 Redis)
        if room_id and webcast_uid:
            resolved = self._room_wuid_cache.get(room_id, {}).get(webcast_uid)
            if not resolved:
                try:
                    redis_client = get_redis()
                    if redis_client:
                        raw = await redis_client.get(f"mystery:room:{room_id}:wuid:{webcast_uid}")
                        if raw:
                            parsed = orjson.loads(raw)
                            if parsed.get("id") and parsed.get("id") != "111111":
                                resolved = parsed
                                self._room_wuid_cache.setdefault(room_id, {})[webcast_uid] = resolved
                except Exception:
                    pass

            if resolved and resolved.get("id") not in ("", "0", "111111"):
                data.update({
                    "user_id": str(resolved["id"]),
                    "sec_uid": resolved.get("sec_uid", ""),
                    "display_id": resolved.get("display_id", ""),
                    "_is_restored_mystery": True,
                })
                # 如果是 dou 用户且通过 webcast_uid 还原，顺手反哺全局 dou_alias_map
                if is_dou:
                    self._spawn_bg(self._upsert_dou_alias_async(
                        user_name, str(resolved["id"]),
                        resolved.get("sec_uid", ""), resolved.get("display_id", ""),
                        pay_grade, effective_cz_level, source="wuid_hit"
                    ))
                return True

        # 2. 全局 douXXXXXXX 别名映射查表 (所有直播间均生效!)
        if is_dou:
            cand = await self._lookup_dou_alias(
                user_name, pay_grade, effective_cz_level, is_main_cz
            )
            if cand and cand.get("id") not in ("", "0", "111111"):
                resolved = {
                    "id": str(cand["id"]),
                    "sec_uid": cand.get("sec_uid", ""),
                    "display_id": cand.get("display_id", ""),
                }
                data.update({
                    "user_id": resolved["id"],
                    "sec_uid": resolved["sec_uid"],
                    "display_id": resolved["display_id"],
                    "_is_restored_mystery": True,
                })
                # 顺手写进本场 wuid 缓存，下次直接内存命中
                if is_vip_room and room_id and webcast_uid:
                    self._spawn_bg(self._cache_room_wuid(room_id, webcast_uid, resolved))
                # 如果发现实时消费等级更高，顺手回补 dou_alias_map
                if pay_grade > int(cand.get("pay_grade") or 0):
                    self._spawn_bg(self._upsert_dou_alias_async(
                        user_name, resolved["id"], resolved["sec_uid"], resolved["display_id"],
                        pay_grade, effective_cz_level, source="live_upgrade"
                    ))
                return True

        # 3. 未命中处理
        total_diamond = int(data.get("total_diamond_count") or 0) if msg_type == "gift" else 0
        self._log_unresolved(
            msg_type=msg_type,
            user_name=user_name,
            pay_grade=pay_grade,
            fans_club_level=effective_cz_level,
            webcast_uid=webcast_uid,
            room_id=room_id,
            total_diamond=total_diamond,
            is_vip_room=is_vip_room,
        )

        # 仅在 VIP 房间记录 pending 并按需触发 L4 特征剪枝狙击
        if is_vip_room and room_id and webcast_uid:
            pending_set = self._pending_wuids.setdefault(room_id, set())
            is_new_pending = webcast_uid not in pending_set
            pending_set.add(webcast_uid)
            if is_new_pending:
                self._spawn_bg(self._add_redis_pending(room_id, webcast_uid))

            cum_map = self._wuid_cum_diamonds.setdefault(room_id, {})
            if total_diamond > 0:
                cum_map[webcast_uid] = cum_map.get(webcast_uid, 0) + total_diamond
            cum_d = cum_map.get(webcast_uid, 0)

            # 仅对累计 >= 3000 钻的高价值未还原神秘人：
            # 1) 写入 mystery_pending_tracker 供独立宝塔定时脚本下播后 7 天慢速守株待兔
            # 2) 若戴有陈泽 16+ 级灯牌，顺手触发 L4 精简剪枝狙击(查 high_level_fans)
            if cum_d >= VIP_HIGH_VALUE_DIAMONDS:
                rep_map = self._tracker_reported_d.setdefault(room_id, {})
                prev_rep = rep_map.get(webcast_uid, 0)
                if prev_rep == 0 or (cum_d - prev_rep >= 3000):
                    rep_map[webcast_uid] = cum_d
                    if self.db:
                        self._spawn_bg(self.db.upsert_pending_mystery_tracker(
                            room_id=room_id,
                            webcast_uid=webcast_uid,
                            anchor_id=anchor_id,
                            user_name=user_name,
                            pay_grade=pay_grade,
                            fans_club_level=effective_cz_level,
                            total_diamonds=cum_d,
                        ))

                if ENABLE_VIP_PROFILE_PREWARM and is_main_cz and effective_cz_level >= 16 and webcast_uid not in self._sniped_wuids.get(room_id, set()):
                    self._sniped_wuids.setdefault(room_id, set()).add(webcast_uid)
                    self._spawn_bg(self._enqueue_l4_snipe(
                        room_id=room_id,
                        target_wuid=webcast_uid,
                        user_name=user_name,
                        pay_grade=pay_grade,
                        fans_club_level=effective_cz_level,
                    ))

        return False

    async def add_task(self, data: dict):
        """兼容入口：热路径同步查表后立即入库，绝不阻塞"""
        await self.resolve_from_cache(data)
        if data.get("_msg_type") == "chat":
            await self.db.insert_chat(data)
        else:
            await self.db.insert_gift(data)

    def _log_unresolved(
        self,
        msg_type: str,
        user_name: str,
        pay_grade: int,
        fans_club_level: int,
        webcast_uid: str,
        room_id: str,
        total_diamond: int,
        is_vip_room: bool,
    ):
        # 非 VIP 房间只对大额礼物或极低频打日志，避免刷屏
        now = time.time()
        throttle_key = f"{room_id}:{webcast_uid or user_name}"
        last_ts = self._miss_log_throttle.get(throttle_key, 0.0)
        is_big_gift = (msg_type == "gift" and total_diamond >= 100)
        if not is_big_gift and (now - last_ts < 300):
            return
        if not is_vip_room and not is_big_gift:
            return

        self._miss_log_throttle[throttle_key] = now
        if len(self._miss_log_throttle) > 10000:
            self._miss_log_throttle.clear()

        tag = "VIP" if is_vip_room else "普通"
        kind = "弹幕" if msg_type == "chat" else f"礼物({total_diamond}钻)"
        logger.warning(
            f"[MysteryResolver] 👻 [{tag}未命中-{kind}] name={user_name} | "
            f"pay_grade={pay_grade} | club_lv={fans_club_level} | "
            f"webcast_uid={webcast_uid or 'NONE'} | room_id={room_id}"
        )

    async def _add_redis_pending(self, room_id: str, webcast_uid: str):
        try:
            redis_client = get_redis()
            if redis_client:
                key = f"mystery:room:{room_id}:pending"
                pipe = redis_client.pipeline()
                pipe.sadd(key, webcast_uid)
                pipe.expire(key, ROOM_WUID_TTL)
                await pipe.execute()
        except Exception:
            pass

    async def _cache_room_wuid(self, room_id: str, webcast_uid: str, resolved_info: dict):
        if not room_id or not webcast_uid or not resolved_info.get("id"):
            return
        self._room_wuid_cache.setdefault(room_id, {})[webcast_uid] = resolved_info
        self._room_known_uids.setdefault(room_id, set()).add(str(resolved_info["id"]))
        try:
            redis_client = get_redis()
            if redis_client:
                await redis_client.setex(
                    f"mystery:room:{room_id}:wuid:{webcast_uid}",
                    ROOM_WUID_TTL,
                    orjson.dumps(resolved_info),
                )
        except Exception:
            pass

    # =========================================================================
    # L1 被动采集 (VIP 场次实名用户顺手记 webcast_uid + 脱衣回溯)
    # =========================================================================
    async def record_real_user_wuid(
        self,
        room_id: str,
        anchor_id: str,
        user_info: dict,
        total_diamond: int = 0,
    ):
        if not user_info:
            return
        uid = str(user_info.get("user_id") or "")
        if not uid or uid in ("0", "111111"):
            return
        if user_info.get("is_mystery") or user_info.get("_is_restored_mystery"):
            return

        user_name = user_info.get("user_name") or ""
        sec_uid = user_info.get("sec_uid") or ""
        display_id = user_info.get("display_id") or ""
        pay_grade = int(user_info.get("pay_grade") or 0)
        is_vip_room = self.is_mystery_vip(anchor_id)
        is_main_cz = self.is_main_cz(anchor_id)

        # 全局顺手收集：如果某个实名包里带了 douXXXXXXX 昵称，立刻沉淀到全局 dou 映射
        if is_dou_nickname(user_name):
            self._spawn_bg(self._upsert_dou_alias_async(
                user_name, uid, sec_uid, display_id, pay_grade,
                int(user_info.get("cz_club_level") or 0) if is_main_cz else 0,
                source="ws_real"
            ))

        # 以下仅限 VIP 直播间 (陈泽)
        if not is_vip_room or not room_id:
            return

        webcast_uid = user_info.get("webcast_uid") or ""
        if webcast_uid and webcast_uid != "111111":
            room_cache = self._room_wuid_cache.setdefault(room_id, {})
            if webcast_uid not in room_cache:
                resolved_info = {
                    "id": uid,
                    "sec_uid": sec_uid,
                    "display_id": display_id,
                }
                room_cache[webcast_uid] = resolved_info
                self._room_known_uids.setdefault(room_id, set()).add(uid)
                self._spawn_bg(self._cache_room_wuid(room_id, webcast_uid, resolved_info))

                # 检查是否命中“先穿衣后脱衣”的 pending 集合！
                if webcast_uid in self._pending_wuids.get(room_id, set()):
                    self._spawn_bg(self._on_wuid_resolved(
                        room_id, webcast_uid, resolved_info,
                        user_name=user_name, pay_grade=pay_grade, source="L1_passive_unmask"
                    ))

        # 精兵池原则：普通实名用户不再写入 vip_mystery_watchlist，仅实锤穿过神秘人才入池

    async def _touch_watchlist(
        self,
        user_id: str,
        sec_uid: str,
        display_id: str,
        user_name: str,
        pay_grade: int,
        priority: int = 60,
        source: str = "auto",
        inc_mystery_hit: bool = False,
    ):
        if not self.db or not user_id or user_id == "111111":
            return
        try:
            await self.db.upsert_vip_watchlist(
                user_id=user_id,
                sec_uid=sec_uid,
                display_id=display_id,
                user_name=user_name,
                pay_grade=pay_grade,
                priority=priority,
                source=source,
                inc_mystery_hit=inc_mystery_hit,
            )
        except Exception as e:
            logger.debug(f"[MysteryResolver] 更新 watchlist 失败 uid={user_id}: {e}")

    # =========================================================================
    # 命中回溯核心：更新本场 live_gifts & live_chats (含延迟二轮防缓冲竞态)
    # =========================================================================
    async def _on_wuid_resolved(
        self,
        room_id: str,
        webcast_uid: str,
        resolved_info: dict,
        user_name: str = "",
        pay_grade: int = 0,
        source: str = "unknown",
    ):
        real_uid = str(resolved_info.get("id") or "")
        if not real_uid or real_uid == "111111":
            return

        self._pending_wuids.get(room_id, set()).discard(webcast_uid)
        try:
            redis_client = get_redis()
            if redis_client:
                await redis_client.srem(f"mystery:room:{room_id}:pending", webcast_uid)
        except Exception:
            pass

        # 提升到 watchlist 最高优先级 (以后开播最先预热!)
        if resolved_info.get("sec_uid"):
            await self._touch_watchlist(
                real_uid,
                resolved_info.get("sec_uid", ""),
                resolved_info.get("display_id", ""),
                user_name,
                pay_grade,
                priority=100,
                source=source,
                inc_mystery_hit=True,
            )

        if not self.db:
            return

        await self.db.mark_pending_tracker_resolved(room_id, webcast_uid, real_uid)

        # 第一轮立即回溯
        g1, c1 = await self.db.backfill_mystery_by_wuid(room_id, webcast_uid, real_uid)
        # 第二轮 8 秒后再扫一次，覆盖刚好停留在 Redis 5 秒刷盘缓冲窗口内的记录
        await asyncio.sleep(8)
        g2, c2 = await self.db.backfill_mystery_by_wuid(room_id, webcast_uid, real_uid)
        total_g, total_c = g1 + g2, c1 + c2
        logger.info(
            f"🎯 [MysteryResolver] 回溯还原成功 [{source}] room={room_id} wuid={webcast_uid[:18]}... "
            f"-> UID={real_uid} (补全礼物 {total_g} 条, 弹幕 {total_c} 条)"
        )

    # =========================================================================
    # VIP 场次生命周期管理 (仅限陈泽开播启动，下播销毁)
    # =========================================================================
    async def on_vip_room_start(
        self,
        room_id: str,
        anchor_id: str,
        sec_anchor_id: str = "",
        assigned_cookie: str = "",
    ):
        if not self.is_mystery_vip(anchor_id) or not room_id:
            return
        room_id = str(room_id)
        if room_id in self._room_workers:
            if assigned_cookie:
                self._room_workers[room_id]["cookie"] = assigned_cookie
            return

        self._room_wuid_cache.setdefault(room_id, {})
        self._room_known_uids.setdefault(room_id, set())
        self._pending_wuids.setdefault(room_id, set())
        self._wuid_cum_diamonds.setdefault(room_id, {})
        self._sniped_wuids.setdefault(room_id, set())
        self._tracker_reported_d.setdefault(room_id, {})

        # 若重启时场次仍在直播，从 Redis 恢复 pending 集合
        try:
            redis_client = get_redis()
            if redis_client:
                members = await redis_client.smembers(f"mystery:room:{room_id}:pending")
                for m in members or []:
                    w = m.decode("utf-8") if isinstance(m, bytes) else str(m)
                    if w:
                        self._pending_wuids[room_id].add(w)
        except Exception:
            pass

        pq: asyncio.PriorityQueue = asyncio.PriorityQueue()
        worker_state = {
            "queue": pq,
            "seq": 0,
            "queued_uids": set(),
            "cookie": assigned_cookie or "",
            "sec_anchor_id": sec_anchor_id or CZ_SEC_ANCHOR_ID,
            "tasks": [],
        }
        self._room_workers[room_id] = worker_state

        seats_task = asyncio.create_task(self._paygrade_seats_poller(room_id))
        tasks = [seats_task]
        if ENABLE_VIP_PROFILE_PREWARM:
            tasks.append(asyncio.create_task(self._profile_worker(room_id)))
            tasks.append(asyncio.create_task(self._enqueue_tier1_prewarm(room_id)))
        worker_state["tasks"] = tasks

        prewarm_note = "精兵池慢速预热(已开启)" if ENABLE_VIP_PROFILE_PREWARM else "正向预热已关闭(保留watchlist)"
        logger.info(
            f"🛡️ [VIP守护启动] anchor={anchor_id} room={room_id} | "
            f"已挂载: paygrade_seats(3min) + L1脱衣回溯 + >=3000钻下播追踪 | {prewarm_note}"
        )

    async def on_vip_room_stop(self, room_id: str):
        room_id = str(room_id or "")
        state = self._room_workers.pop(room_id, None)
        if state:
            for t in state.get("tasks", []):
                if not t.done():
                    t.cancel()
            await asyncio.gather(*state.get("tasks", []), return_exceptions=True)
            logger.info(f"🏁 [VIP守护结束] room={room_id} 后台任务已清理")

        self._room_wuid_cache.pop(room_id, None)
        self._room_known_uids.pop(room_id, None)
        self._pending_wuids.pop(room_id, None)
        self._wuid_cum_diamonds.pop(room_id, None)
        self._sniped_wuids.pop(room_id, None)
        self._tracker_reported_d.pop(room_id, None)

    # =========================================================================
    # 榜单采集：paygrade_seats (seats_type=1 高消费等级名单 & seats_type=2 千共榜)
    # =========================================================================
    async def _pick_real_cookie(self, room_id: str) -> str:
        state = self._room_workers.get(room_id) or {}
        if state.get("cookie"):
            return state["cookie"]
        if self.db:
            cookies = await self.db.get_all_cookies()
            if cookies:
                return random.choice(cookies)
        return os.getenv("PRIVATE_RESERVE_COOKIE", "")

    async def _paygrade_seats_poller(self, room_id: str):
        # 开播 20 秒后首次拉取，之后每 ~3 分钟拉取一次
        try:
            await asyncio.sleep(20)
        except asyncio.CancelledError:
            return

        timeout = aiohttp.ClientTimeout(total=12)
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
            while self.running and room_id in self._room_workers:
                try:
                    cookie = await self._pick_real_cookie(room_id)
                    if not cookie:
                        logger.warning(f"[SeatsPoller] room={room_id} 无可用真实 Cookie，跳过本轮榜单采集")
                    else:
                        await self._poll_seats_once(session, room_id, cookie)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    logger.warning(f"[SeatsPoller] room={room_id} 轮询异常: {e}")

                try:
                    await asyncio.sleep(SEATS_POLL_INTERVAL + random.uniform(0, 20))
                except asyncio.CancelledError:
                    break

    async def _poll_seats_once(self, session: aiohttp.ClientSession, room_id: str, cookie: str):
        headers = {
            "Cookie": cookie,
            "User-Agent": SEATS_HEADERS_UA,
            "Referer": "https://live.douyin.com/",
        }
        room_cache = self._room_wuid_cache.setdefault(room_id, {})
        known_uids = self._room_known_uids.setdefault(room_id, set())
        pending_set = self._pending_wuids.setdefault(room_id, set())

        new_redis_mappings: Dict[str, dict] = {}
        unmasked_hits: List[Tuple[str, dict, str, int]] = []
        users_to_enrich: List[dict] = []
        total_seats = 0

        for seats_type in (1, 2):
            url = (
                "https://live.douyin.com/webcast/ranklist/paygrade_seats/"
                f"?aid=6383&app_name=douyin_web&live_id=1&room_id={room_id}&seats_type={seats_type}"
            )
            try:
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        continue
                    payload = await resp.json(content_type=None)
            except Exception as e:
                logger.debug(f"[SeatsPoller] room={room_id} type={seats_type} 请求失败: {e}")
                continue

            if not isinstance(payload, dict) or payload.get("status_code", -1) != 0:
                continue

            data_obj = payload.get("data") or {}
            stalls = data_obj.get("stalls") or []
            for stall in stalls:
                for seat in (stall.get("seats") or []):
                    total_seats += 1
                    if seat.get("is_hidden"):
                        continue
                    ui = seat.get("user_info") or {}
                    uid = str(ui.get("user_id") or "")
                    sec_id = ui.get("sec_id") or ""
                    nick = ui.get("nick_name") or ""
                    wuid = ui.get("webcast_uid") or ""

                    if not uid or uid in ("0", "111111") or sec_id == "111111" or is_mystery_nickname(nick):
                        continue

                    pg = int(ui.get("level") or 0) or parse_paygrade_from_badge(ui.get("Badge"))
                    avatar_obj = ui.get("Avatar") or {}
                    avatar_urls = avatar_obj.get("url_list") or []
                    avatar_raw = avatar_urls[0] if avatar_urls else (avatar_obj.get("uri") or "")
                    clean_avatar = extract_filename(avatar_raw)

                    # 1. 写入本场 webcast_uid 缓存
                    if wuid and wuid != "111111":
                        resolved_info = {"id": uid, "sec_uid": sec_id, "display_id": ""}
                        if wuid not in room_cache:
                            room_cache[wuid] = resolved_info
                            new_redis_mappings[wuid] = resolved_info
                        known_uids.add(uid)
                        if wuid in pending_set:
                            unmasked_hits.append((wuid, resolved_info, nick, pg))

                    # 2. 如果是 dou 昵称，沉淀到全局 dou_alias_map
                    if is_dou_nickname(nick):
                        self._spawn_bg(self._upsert_dou_alias_async(
                            nick, uid, sec_id, "", pg, 0, source=f"seats_t{seats_type}"
                        ))
                    else:
                        # 3. 实名高消费用户顺手丰富 users 表 (受硬核 SQL 保护，不覆盖真名/真头像)
                        if sec_id and pg >= 30:
                            users_to_enrich.append({
                                "user_id": uid,
                                "sec_uid": sec_id,
                                "display_id": "",
                                "user_name": nick,
                                "gender": 0,
                                "pay_grade": pg,
                                "avatar_url": clean_avatar,
                            })

                    # 精兵池原则：榜单普通实名用户只缓存本场 webcast_uid，不入 vip_mystery_watchlist

            await asyncio.sleep(1.5)

        # 批量写入 Redis (TTL 3h)
        if new_redis_mappings:
            try:
                redis_client = get_redis()
                if redis_client:
                    pipe = redis_client.pipeline()
                    for wuid, info in new_redis_mappings.items():
                        pipe.setex(f"mystery:room:{room_id}:wuid:{wuid}", ROOM_WUID_TTL, orjson.dumps(info))
                    await pipe.execute()
            except Exception as e:
                logger.warning(f"[SeatsPoller] 批量写 Redis 失败: {e}")

        # 补全 users 真名/真头像/消费等级资料
        if self.db and users_to_enrich:
            await self.db.batch_upsert_users_safe(users_to_enrich)

        # 触发脱衣回溯
        for wuid, info, nick, pg in unmasked_hits:
            self._spawn_bg(self._on_wuid_resolved(
                room_id, wuid, info, user_name=nick, pay_grade=pg, source="seats_unmask"
            ))

        logger.info(
            f"🪑 [SeatsPoller] room={room_id} 扫描完成: 席位={total_seats} | "
            f"新增 wuid 缓存={len(new_redis_mappings)} | 脱衣回溯={len(unmasked_hits)}"
        )

    # =========================================================================
    # L2 保守正向预热 + L4 特征剪枝狙击 (共享单个低频安全 Worker)
    # =========================================================================
    def _push_profile_job(self, room_id: str, priority: int, item: dict) -> bool:
        state = self._room_workers.get(room_id)
        if not state:
            return False
        uid = str(item.get("user_id") or "")
        if not uid or uid in state["queued_uids"] or uid in self._room_known_uids.get(room_id, set()):
            return False
        if not item.get("sec_uid") and not uid:
            return False
        state["queued_uids"].add(uid)
        state["seq"] += 1
        state["queue"].put_nowait((priority, state["seq"], item))
        return True

    async def _enqueue_tier1_prewarm(self, room_id: str):
        # 开播 15 秒后再开始保守预热 (让首轮 WS 进房和房间初始化稳定)
        try:
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            return

        if not self.db or room_id not in self._room_workers:
            return
        try:
            candidates = await self.db.get_vip_prewarm_candidates(limit=PREWARM_MAX_CANDIDATES)
            pushed = 0
            for c in candidates:
                if self._push_profile_job(room_id, 10, c):
                    pushed += 1
            logger.info(
                f"🔥 [精兵池预热] room={room_id} 已装载 {pushed} 位置顶/惯犯大哥 "
                f"(保守速率 {PREWARM_MIN_DELAY}~{PREWARM_MAX_DELAY}s/人)"
            )
        except Exception as e:
            logger.error(f"[Tier1预热] 加载候选池失败: {e}")

    async def _enqueue_l4_snipe(
        self,
        room_id: str,
        target_wuid: str,
        user_name: str,
        pay_grade: int,
        fans_club_level: int,
    ):
        if not self.db or room_id not in self._room_workers:
            return
        try:
            candidates = await self.db.find_snipe_candidates(
                pay_grade=pay_grade,
                fans_club_level=fans_club_level,
                limit=SNIPE_MAX_CANDIDATES,
            )
            pushed = 0
            for c in candidates:
                c["target_wuid"] = target_wuid
                c["is_snipe"] = True
                if self._push_profile_job(room_id, 0, c):
                    pushed += 1
            if pushed > 0:
                logger.info(
                    f"🎯 [L4剪枝狙击] room={room_id} 目标={user_name}(Lv.{pay_grade}/团{fans_club_level}) "
                    f"wuid={target_wuid[:16]}... -> 缩圈命中 {pushed} 位候选人，已插队验证"
                )
        except Exception as e:
            logger.warning(f"[L4剪枝狙击] 查询候选人失败: {e}")

    async def _profile_worker(self, room_id: str):
        state = self._room_workers.get(room_id)
        if not state:
            return
        pq: asyncio.PriorityQueue = state["queue"]
        sec_anchor_id = state["sec_anchor_id"]
        consecutive_failures = 0
        queried_count = 0
        masked_detected = 0

        async with AsyncSession(impersonate="chrome124") as session:
            while self.running and room_id in self._room_workers:
                try:
                    priority, _seq, item = await asyncio.wait_for(pq.get(), timeout=30)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    break

                try:
                    uid = str(item.get("user_id") or "")
                    sec_uid = item.get("sec_uid") or ""
                    display_id = item.get("display_id") or ""
                    known_name = item.get("user_name") or ""
                    target_wuid = item.get("target_wuid") or ""

                    # L4 狙击早停：如果目标 wuid 已经被前几个候选人或 L1/榜单解出来了，直接跳过后续狙击任务
                    if item.get("is_snipe") and target_wuid and target_wuid in self._room_wuid_cache.get(room_id, {}):
                        continue

                    # 如果该 uid 已经通过 L1 被动或 paygrade_seats 拿到了本场 wuid，免查跳过!
                    if uid in self._room_known_uids.get(room_id, set()):
                        continue

                    ttwid = await get_global_ttwid()
                    if not ttwid:
                        await asyncio.sleep(10)
                        continue

                    params = {
                        "aid": "6383",
                        "app_name": "douyin_web",
                        "live_id": "1",
                        "device_platform": "web",
                        "language": "zh-CN",
                        "enter_from": "link_share",
                        "sec_anchor_id": sec_anchor_id,
                        "current_room_id": room_id,
                    }
                    if sec_uid:
                        params["sec_target_uid"] = sec_uid
                    else:
                        params["target_uid"] = uid

                    resp = await session.get(
                        "https://live.douyin.com/webcast/user/profile/",
                        params=params,
                        cookies={"ttwid": ttwid},
                        timeout=6,
                    )
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")

                    res_json = resp.json()
                    if res_json.get("status_code") not in (0, None):
                        # 账号注销(20001)直接跳过不算风控
                        if res_json.get("status_code") == 20001:
                            continue
                        raise RuntimeError(f"status_code={res_json.get('status_code')}")

                    data_obj = res_json.get("data") or {}
                    user_data = data_obj.get("user_data") or {}
                    wuid = user_data.get("webcast_uid") or ""

                    if wuid and wuid != "111111":
                        consecutive_failures = 0
                        queried_count += 1
                        resolved_info = {
                            "id": uid,
                            "sec_uid": sec_uid,
                            "display_id": display_id,
                        }
                        await self._cache_room_wuid(room_id, wuid, resolved_info)

                        is_currently_mystery = (user_data.get("mystery_man") == 2) or (str(user_data.get("id")) == "111111")
                        live_pg = int((user_data.get("pay_grade") or {}).get("level") or item.get("pay_grade") or 0)
                        mask_nick = user_data.get("nickname") or ""

                        if is_currently_mystery:
                            masked_detected += 1
                            self._spawn_bg(self._touch_watchlist(
                                uid, sec_uid, display_id, known_name, live_pg,
                                priority=90, source="prewarm_masked", inc_mystery_hit=True
                            ))
                            logger.info(
                                f"🕵️ [VIP预热捕获马甲] room={room_id} uid={uid} ({known_name}) "
                                f"当前马甲={mask_nick} Lv.{live_pg} wuid={wuid[:18]}..."
                            )

                        # 检查是否命中本场 pending (先刷礼物后预热/狙击到)
                        if wuid in self._pending_wuids.get(room_id, set()):
                            src = "L4_snipe" if item.get("is_snipe") else "L2_prewarm"
                            self._spawn_bg(self._on_wuid_resolved(
                                room_id, wuid, resolved_info,
                                user_name=known_name, pay_grade=live_pg, source=src
                            ))
                    else:
                        consecutive_failures += 1
                        if consecutive_failures == 3:
                            logger.warning(
                                f"[VIP预热] 连续 {consecutive_failures} 次未获取到 webcast_uid，刷新 ttwid 并退避"
                            )
                            await get_global_ttwid(force_refresh=True)
                            await asyncio.sleep(30)
                        elif consecutive_failures >= 6:
                            logger.warning(
                                f"🛑 [VIP预热] room={room_id} 连续 {consecutive_failures} 次返回空 webcast_uid，自动中止本场预热"
                            )
                            break

                    if queried_count > 0 and queried_count % 100 == 0:
                        logger.info(
                            f"📊 [VIP预热进度] room={room_id} 已建索引={queried_count} | "
                            f"识别穿马甲大哥={masked_detected} | 队列剩余={pq.qsize()}"
                        )

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    consecutive_failures += 1
                    backoff = min(10 * (2 ** min(consecutive_failures - 1, 3)), 90)
                    logger.warning(f"[VIP预热] 请求异常(连续{consecutive_failures}次, 退避{backoff}s): {e}")
                    if consecutive_failures == 3:
                        await get_global_ttwid(force_refresh=True)
                    if consecutive_failures >= 10:
                        logger.error(f"🛑 [VIP预热] room={room_id} 连续失败过多，暂停本场主动预热")
                        break
                    try:
                        await asyncio.sleep(backoff)
                    except asyncio.CancelledError:
                        break
                    continue
                finally:
                    pq.task_done()

                # 保守低频节奏
                try:
                    await asyncio.sleep(random.uniform(PREWARM_MIN_DELAY, PREWARM_MAX_DELAY))
                except asyncio.CancelledError:
                    break
