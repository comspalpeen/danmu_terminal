# config.py — 项目根级极简配置（录制程序专用）
# 只包含录制程序需要的公共变量，API 私有配置在 backend_api/common/config.py
import os
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'))

PG_DSN    = os.environ.get("PG_DSN")
REDIS_URL = os.environ.get("REDIS_URL")
# 主专属主播 (陈泽主号: 粉丝团 cz_fans / high_level_fans / L4 16+级狙击 / 连麦雷达)
TARGET_ANCHOR_ID = os.environ.get("TARGET_ANCHOR_ID", "63871524957")

# 神秘人基础预热与还原 VIP 白名单 (逗号分隔，方便在 .env 中直接扩展其他主播)
_raw_mystery_vips = os.environ.get("MYSTERY_VIP_ANCHOR_IDS", f"{TARGET_ANCHOR_ID},1183503735327748")
MYSTERY_VIP_ANCHOR_IDS = {uid.strip() for uid in _raw_mystery_vips.split(",") if uid.strip()}
if TARGET_ANCHOR_ID:
    MYSTERY_VIP_ANCHOR_IDS.add(str(TARGET_ANCHOR_ID))

# 是否启用开播正向预热 / L4 profile 探测 (抖音已将正向 profile 响应中的 webcast_uid 脱敏为空，默认关闭，保留 watchlist 表)
ENABLE_VIP_PROFILE_PREWARM = os.environ.get("ENABLE_VIP_PROFILE_PREWARM", "0").strip().lower() in {"1", "true", "yes", "on"}
